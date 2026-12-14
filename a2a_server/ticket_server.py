# -*- Coding:UTF-8 -*- #
"""
@filename:ticket_server.py
@author:skmgt
@time:2026-12-13

票务 A2A 服务（端口 5006）。改造后不再生成 SQL、也不查本地 MySQL，
统一走 MCP：

    用户自然语言
        ↓  LLM 解析成结构化参数（出发地 / 目的地 / 日期 / 席别 / 预算…）
    调用 mcp_ticket_server 的 plan_trip 工具（http://127.0.0.1:8001/mcp）
        ↓  火车 = 12306 余票 + 票价（直达无票自动给中转换乘）
           航班 = 飞常准 Aviation MCP（航班列表 + 票价）
    整理成中文文本，作为 A2A 任务产物返回
"""
import asyncio
import json
import re
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

import pytz
from langchain_core.messages import HumanMessage, SystemMessage
from langchain_openai import ChatOpenAI
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from python_a2a import A2AServer, AgentCard, AgentSkill, TaskState, TaskStatus, run_server

# 直接运行本文件时，把项目根目录加入模块搜索路径，保证能导入 config、create_logger
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from config import Config
from create_logger import logger

conf = Config()

# ------------------------- 常量配置 -------------------------
# 票务 MCP 服务地址（mcp_ticket_server.py 默认监听 127.0.0.1:8001）
TICKET_MCP_URL = "http://127.0.0.1:8001/mcp"

# 单次查询超时（秒）。火车要对每个车次查一次票价（并发 4），航班要等飞常准，
# 车次多时耗时会长一些，所以留足余量。
MCP_TIMEOUT = 180

# 并发查询 MCP 时可能出现的异常组（anyio TaskGroup 会包一层 BaseExceptionGroup）
try:
    _EXCEPTION_GROUP_TYPES = (BaseExceptionGroup,)
except NameError:                           # Python < 3.11
    _EXCEPTION_GROUP_TYPES = ()

# 日期 / 时间格式校验（分钟允许一位，后续补零）
_RE_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_RE_HHMM = re.compile(r"^(\d{1,2}):(\d{1,2})$")

# 交通方式：模型可能输出中文，这里统一映射成 plan_trip 认识的取值
_TRANSPORT_MAP = {
    "train": "train", "火车": "train", "高铁": "train", "动车": "train", "车次": "train",
    "flight": "flight", "飞机": "flight", "航班": "flight", "机票": "flight", "机场": "flight",
    "both": "both", "all": "both", "全部": "both", "综合": "both", "都查": "both",
}

# 席别：把「二等」「一等」这类口语补全成标准席别名
_SEAT_MAP = {
    "商务": "商务座", "商务座": "商务座", "特等座": "特等座",
    "一等": "一等座", "一等座": "一等座",
    "二等": "二等座", "二等座": "二等座",
    "软卧": "软卧", "硬卧": "硬卧", "硬座": "硬座", "软座": "软座", "无座": "无座",
}
# plan_trip 只认这些席别，识别不了的一律按「不限」处理，避免误过滤掉全部车次
_VALID_SEATS = {"商务座", "特等座", "一等座", "二等座", "软卧", "硬卧", "动卧", "硬座", "软座", "无座"}

# 排序方式白名单
_VALID_SORTS = {"price", "depart_time", "duration"}

# ------------------------- 大模型 -------------------------
llm = ChatOpenAI(
    model=conf.model_name,
    base_url=conf.base_url,
    api_key=conf.api_key,
    temperature=0,
)

# ------------------------- 参数抽取提示词 -------------------------
# 说明：这里用 SystemMessage 直接传纯文本，不走 ChatPromptTemplate，
# 因为提示词里大量 JSON 示例，转义花括号容易出错，可读性也差。
_EXTRACT_SYSTEM_PROMPT = """你是「SmartVoyage」的出行票务助手，负责把用户的话整理成一次查询需要的参数。

服务范围只有两类：火车票（train）、机票（flight），也可以两者一起查（both）。
演唱会、电影票、景点门票、酒店等不在服务范围内。

只输出 JSON，不要解释、不要 Markdown 代码块。三种格式：

1) 参数齐全：
{"status": "ok", "from_place": "北京", "to_place": "上海", "travel_date": "2026-12-20",
 "transport": "both", "seat": null, "max_price": null,
 "depart_after": null, "depart_before": null, "sort_by": "depart_time", "limit": 6}

2) 信息不足，需要追问：
{"status": "input_required", "message": "请补充出发城市、目的地和出行日期，例如：北京 上海 2026-12-20"}

3) 超出服务范围：
{"status": "unsupported", "message": "目前只能查询火车票和机票，暂不支持演唱会等其他票务。"}

填写规则：
- from_place / to_place 必填，缺任意一项才输出 input_required 追问（并说明缺的是哪个）。
- travel_date 可以缺省：用户没说日期时不要追问，直接把 travel_date 填 null，
  由服务端按「明天」查询并在结果里注明；说了日期就统一成 YYYY-MM-DD，
  相对日期按「当前日期」换算，今天、明天、后天、这周五、下周一都要变成具体日期。
- 即使用户只说了出发地和目的地，也要输出第 1 种格式（status=ok、travel_date 为 null），
  不要输出 input_required。
- transport：提到火车/高铁/动车/车次就填 train；提到飞机/航班/机票/机场就填 flight；
  两者都提到、或用户没说明，填 both。
- seat：只有用户明确提到席别时才填，可选 商务座/一等座/二等座/软卧/硬卧/硬座/无座；否则 null。
- max_price：用户给了预算就填数字（单位：元），如「一千以内」→ 1000；否则 null。
- 出发时段换算：
  「上午」→ depart_after "06:00"、depart_before "11:59"；
  「中午」→ "11:00" / "13:59"；「下午」→ "12:00" / "17:59"；「晚上」→ "18:00" / "23:59"；
  「7点以后」→ depart_after "07:00"；「12点前」→ depart_before "12:00"；没说就都填 null。
- sort_by：要「最便宜/便宜点」填 price；要「最快/用时最短」填 duration；否则 depart_time。
- limit：用户明确要几条就填几（1~50），否则 6。方案通常很多，先给 6 条最优的。
- 地名保留用户说法即可（北京、上海虹桥、浦东机场），不要自己编三字码。
"""


# ------------------------- 通用小工具 -------------------------
def _root_cause(error):
    """剥掉异常组外壳，拿到最里层的真实异常，日志里才不会只看到一句 TaskGroup"""
    while _EXCEPTION_GROUP_TYPES and isinstance(error, _EXCEPTION_GROUP_TYPES) and error.exceptions:
        error = error.exceptions[0]
    return error


def _extract_json(text):
    """从模型输出里提取 JSON 对象；失败返回 None

    兼容三种情况：纯 JSON、被 ```json 代码块包住、JSON 前后夹着说明文字。
    """
    if not isinstance(text, str) or not text.strip():
        return None
    t = text.strip()
    if t.startswith("```"):                                   # 去掉代码块围栏
        t = re.sub(r"^```[a-zA-Z]*\s*", "", t)
        t = re.sub(r"\s*```$", "", t)
    start, end = t.find("{"), t.rfind("}")
    if start == -1 or end <= start:
        return None
    try:
        return json.loads(t[start:end + 1])
    except (ValueError, TypeError):
        return None


def _to_float(value):
    """从 "1000" / "¥1000" / "一千" 里尽力取数字；取不到返回 None"""
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        return float(value)
    m = re.search(r"\d+(?:\.\d+)?", str(value))
    if not m:
        return None
    try:
        return float(m.group())
    except ValueError:
        return None


def _norm_hhmm(value):
    """"7:30" / "07:30" / "7:5" -> "07:30" / "07:05"；不合法返回 None"""
    if not value:
        return None
    m = _RE_HHMM.match(str(value).strip())
    if not m:
        return None
    hour, minute = int(m.group(1)), int(m.group(2))
    if hour > 23 or minute > 59:
        return None
    return f"{hour:02d}:{minute:02d}"


def _norm_transport(value):
    """交通方式归一化，识别不了默认 both（什么都不限）"""
    key = str(value or "").strip().lower()
    return _TRANSPORT_MAP.get(key, "both")


def _norm_seat(value):
    """席别归一化；不认识的返回 None（等于不限席别）"""
    if not value:
        return None
    key = str(value).strip()
    seat = _SEAT_MAP.get(key, key)
    return seat if seat in _VALID_SEATS else None


def _norm_limit(value, default=10):
    """条数夹到 1~50，异常值用默认值"""
    try:
        return max(1, min(int(value), 50))
    except (TypeError, ValueError):
        return default


# ---------------- 快捷选项 ----------------
def _date_options(days=(0, 1, 2)):
    """今天 / 明天 / 后天的日期选项；点击后直接把这串文本当消息发出去"""
    base = datetime.now(pytz.timezone("Asia/Shanghai")).date()
    labels = ("今天", "明天", "后天")
    return [f"{labels[i]} {(base + timedelta(days=offset)).strftime('%Y-%m-%d')}"
            for i, offset in enumerate(days)]


def _with_options(message, options):
    """在文本末尾追加 [[options: ...]] 标记，供 Web 前端渲染成按钮"""
    seen, unique = set(), []
    for option in (options or []):
        option = (option or "").strip()
        if option and option not in seen:
            seen.add(option)
            unique.append(option)
    if not unique:
        return message
    return f"{message}\n\n[[options: {'|'.join(unique)}]]"


def _default_date():
    """用户没说日期时默认查明天，返回 (日期, 是否用了默认值)"""
    return (datetime.now(pytz.timezone("Asia/Shanghai")) + timedelta(days=1)).strftime("%Y-%m-%d")


def _normalize_params(data: dict) -> dict:
    """把模型给出的字段整理成 plan_trip 可直接使用的参数

    返回统一结构：
        {"status": "ok", ...查询参数}        参数齐全
        {"status": "input_required", ...}    需要追问
        {"status": "unsupported", ...}       超出服务范围

    日期策略：用户没说日期时不再反复追问，直接按「明天」查询并在结果里注明；
    出发地 / 目的地缺失才追问（没有城市无法查）。
    """
    if not isinstance(data, dict):
        return {"status": "input_required",
                "message": _with_options(
                    "没太理解您的行程信息，请按「出发地 目的地」再说一次，例如：北京 上海。",
                    _date_options())}

    status = str(data.get("status") or "").strip().lower()
    if status == "unsupported":
        return {"status": "unsupported",
                "message": data.get("message") or "目前只能查询火车票和机票，暂不支持其他票务。"}
    # 模型可能因为「缺日期」就返回 input_required，但按本服务的策略缺日期默认明天，
    # 所以这里不直接追问，继续往下校验字段；只有出发地/目的地缺失才真的追问。

    from_place = str(data.get("from_place") or "").strip()
    to_place = str(data.get("to_place") or "").strip()
    travel_date = str(data.get("travel_date") or "").strip()

    # 城市是必需项，缺了没法查
    missing = [label for label, value in
               (("出发地", from_place), ("目的地", to_place)) if not value]
    if missing:
        return {"status": "input_required",
                "message": _with_options(
                    f"请补充{'、'.join(missing)}，例如：北京 上海。",
                    _date_options() if not travel_date else [])}

    # 日期缺失 -> 默认明天；格式不对 -> 追问并给日期选项
    date_assumed = False
    if not travel_date:
        travel_date = _default_date()
        date_assumed = True
    elif not _RE_DATE.match(travel_date):
        return {"status": "input_required",
                "message": _with_options(
                    f"日期「{travel_date}」格式不对，请用 YYYY-MM-DD，例如 2026-12-20。",
                    _date_options())}

    params = {
        "status": "ok",
        "from_place": from_place,
        "to_place": to_place,
        "travel_date": travel_date,
        "transport": _norm_transport(data.get("transport")),
        # 默认只回 6 条：方案通常几十个，先看最优的几条，需要更多让用户明确说
        "limit": _norm_limit(data.get("limit"), 6),
        "date_assumed": date_assumed,      # 内部标记：是否用了默认日期
    }

    # 可选参数：只有拿到有效值才带上，避免把 null 传给 MCP
    seat = _norm_seat(data.get("seat"))
    if seat:
        params["seat"] = seat

    max_price = _to_float(data.get("max_price"))
    if max_price is not None and max_price > 0:
        params["max_price"] = max_price

    after = _norm_hhmm(data.get("depart_after"))
    if after:
        params["depart_after"] = after

    before = _norm_hhmm(data.get("depart_before"))
    if before:
        params["depart_before"] = before

    sort_by = str(data.get("sort_by") or "").strip().lower()
    if sort_by in _VALID_SORTS:
        params["sort_by"] = sort_by

    return params


# ------------------------- 偏好追问（前端弹框） -------------------------
# 一次出行方案往往有几十个，直接铺开用户没法选。这里按「出发时段 → 预算 → 席别」
# 逐个追问，每次只问一个问题，前端渲染成弹框：点选项即回答，也可以选「其他」自己填。
# 用户说「不限 / 都行 / 直接看」就把剩余问题全部跳过。
_ASK_QUESTIONS = [
    {
        "key": "time_window",
        "title": "希望大概几点出发？",
        "hint": "选一个时间段，能过滤掉一大半不合适的班次",
        "options": [
            {"label": "上午 06:00–12:00", "value": "上午出发"},
            {"label": "下午 12:00–18:00", "value": "下午出发"},
            {"label": "晚上 18:00 以后", "value": "晚上出发"},
            {"label": "不限时间，直接看方案", "value": "出发时间不限，直接看方案"},
        ],
    },
    {
        "key": "budget",
        "title": "预算大概多少？",
        "hint": "按含税总价筛选，超出预算的班次不再展示",
        "options": [
            {"label": "¥500 以内", "value": "预算 500 以内"},
            {"label": "¥1000 以内", "value": "预算 1000 以内"},
            {"label": "¥2000 以内", "value": "预算 2000 以内"},
            {"label": "不限预算，直接看方案", "value": "预算不限，直接看方案"},
        ],
    },
    {
        "key": "seat",
        "title": "座位/席别有偏好吗？",
        "hint": "火车按席别筛选，航班不受影响",
        "options": [
            {"label": "二等座 / 经济舱", "value": "二等座"},
            {"label": "一等座 / 公务舱", "value": "一等座"},
            {"label": "商务座 / 头等舱", "value": "商务座"},
            {"label": "不限席别，直接看方案", "value": "席别不限，直接看方案"},
        ],
    },
]

# 追问进度（进程内缓存）：行程 key -> (已问过的维度, 最后更新时间)
# A2A 每次调用互相独立，没有稳定会话 ID，所以用「出发地|目的地|日期」当 key，
# 同一趟行程追问期间 key 不变，换个日期自然会重新问一遍。
_ASK_TTL = 30 * 60
_ASK_STATE = {}
# 幂等缓存：行程 key -> (上一条用户消息, 上次返回的问题)，防止客户端重试把进度推快
_ASK_LAST = {}


def _trip_key(params):
    """追问进度用的行程标识：出发地|目的地|日期"""
    return "|".join(str(params.get(k) or "") for k in ("from_place", "to_place", "travel_date"))


def _asked_dims(key):
    """取该行程已问过的维度集合；超过 TTL 视为没问过"""
    now = time.time()
    for stale in [k for k, (_, ts) in _ASK_STATE.items() if now - ts > _ASK_TTL]:
        _ASK_STATE.pop(stale, None)
        _ASK_LAST.pop(stale, None)
    dims, _ = _ASK_STATE.get(key, (set(), now))
    return dims


def _mark_asked(key, dims):
    """把维度记为已问过（同一行程复用同一个集合对象）"""
    if not dims:
        return
    current = _asked_dims(key)
    current.update(dims)
    _ASK_STATE[key] = (current, time.time())


def _next_question(params, conversation):
    """判断还要不要追问，需要就返回问题字典，否则返回 None

    规则：
    - 用户已经说过的维度（时段 / 预算 / 席别）不再问；
    - 用户说「不限 / 都行 / 直接看」时，剩余问题全部跳过；
    - 纯航班不追问席别（航班没有火车席别可筛）。
    """
    key = _trip_key(params)

    lines = (conversation or "").strip().splitlines()
    last_user = lines[-1] if lines else ""

    # A2A 客户端超时后可能把同一条消息再发一次，这里按「行程 + 这条用户消息」
    # 做幂等：重复到达时直接返回上次的问题，不让追问进度被推快一格。
    cached = _ASK_LAST.get(key)
    if cached and cached[0] == last_user:
        return cached[1]

    question = _compute_question(key, params, last_user)
    _ASK_LAST[key] = (last_user, question)
    return question


def _compute_question(key, params, last_user):
    """实际计算下一个要问的问题（不含幂等逻辑）"""
    if re.search(r"不限|都行|都可以|直接看|看全部|全部方案", last_user):
        _mark_asked(key, [q["key"] for q in _ASK_QUESTIONS])
        return None

    given = set()
    if params.get("depart_after") or params.get("depart_before"):
        given.add("time_window")
    if params.get("max_price"):
        given.add("budget")
    if params.get("seat"):
        given.add("seat")
    _mark_asked(key, given)

    asked = _asked_dims(key)
    for question in _ASK_QUESTIONS:
        dim = question["key"]
        if dim in asked or dim in given:
            continue
        if dim == "seat" and params.get("transport") == "flight":
            continue
        _mark_asked(key, [dim])
        return question
    return None


def _with_ask(text, question):
    """把问题以 [[ask: {...}]] 标记附在文本末尾，前端据此弹框"""
    payload = json.dumps(question, ensure_ascii=False)
    return f"{text}\n\n[[ask: {payload}]]"


def extract_plan_params(conversation: str) -> dict:
    """调用大模型，把对话历史解析成 plan_trip 参数

    参数:
        conversation：A2A 客户端传来的文本，形如「User: 火车票 北京 上海 2026-12-20」
    返回:
        _normalize_params() 的结果（ok / input_required / unsupported）
    """
    current_date = datetime.now(pytz.timezone("Asia/Shanghai")).strftime("%Y-%m-%d")
    messages = [
        SystemMessage(content=_EXTRACT_SYSTEM_PROMPT),
        HumanMessage(content=f"当前日期：{current_date}（Asia/Shanghai）\n对话历史：\n{conversation}"),
    ]

    try:
        response = llm.invoke(messages)
    except Exception as e:
        logger.error(f"参数解析失败: {e}")
        return {"status": "input_required", "message": "票务助手暂时不可用，请稍后再试。"}

    # 兼容 content 为字符串或内容块列表的模型
    content = response.content
    if isinstance(content, list):
        content = "".join(
            str(part.get("text", "")) if isinstance(part, dict) else str(part) for part in content
        )
    output = str(content).strip()
    logger.info(f"LLM 原始输出: {output}")

    data = _extract_json(output)
    if data is None:
        return {"status": "input_required",
                "message": "没太理解您的行程信息，请按「出发地 目的地 日期」再说一次，例如：北京 上海 2026-12-20。"}
    return _normalize_params(data)


# ------------------------- 调用票务 MCP -------------------------
async def get_ticket_plan(params: dict) -> str:
    """通过 MCP 调用 mcp_ticket_server 的 plan_trip 工具，返回原始 JSON 文本

    参数:
        params：extract_plan_params() 产出的查询参数（from_place / to_place / travel_date 必需）
    返回:
        plan_trip 的 JSON 字符串；连接或调用失败时返回 {"status":"error","message":...}
    """
    # 过滤空值，避免把 None 传给 MCP 工具触发参数校验
    arguments = {k: v for k, v in (params or {}).items() if v not in (None, "")}

    try:
        # mcp 2.x：streamable_http_client 直接返回 (read, write) 二元组
        async with streamable_http_client(TICKET_MCP_URL) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                result = await session.call_tool("plan_trip", arguments)
    except Exception as e:
        cause = _root_cause(e)
        logger.error(f"票务 MCP 调用失败: {cause}")
        return json.dumps({"status": "error", "message": f"票务服务调用失败：{cause}"}, ensure_ascii=False)

    # mcp 2.x 返回 CallToolResult：content 是内容块列表，isError 表示工具内部报错
    texts = [c.text for c in (getattr(result, "content", None) or []) if getattr(c, "text", None)]
    text = "\n".join(texts).strip()

    if getattr(result, "isError", False):
        logger.error(f"票务 MCP 返回错误: {text}")
        return json.dumps({"status": "error", "message": text or "票务服务返回错误"}, ensure_ascii=False)

    if not text and getattr(result, "structuredContent", None):
        text = json.dumps(result.structuredContent, ensure_ascii=False)

    logger.info(f"票务 MCP 返回: {text[:800]}")
    return text or json.dumps({"status": "error", "message": "票务服务没有返回内容"}, ensure_ascii=False)


# ------------------------- 结果格式化 -------------------------
def _money(value):
    """金额展示：整数不带小数，其余保留两位；None 返回空串"""
    if value is None or value == "":
        return ""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return str(value)
    return f"{number:.0f}" if abs(number - round(number)) < 0.01 else f"{number:.2f}"


def _format_train(plan: dict) -> str:
    """火车方案 -> 一行中文描述（含余票与票价）"""
    parts = [
        f"【火车】{plan.get('no', '')}　"
        f"{plan.get('from', '')} {plan.get('depart_time', '')} → "
        f"{plan.get('to', '')} {plan.get('arrive_time', '')}"
    ]

    if plan.get("duration"):
        parts.append(f"历时 {plan['duration']}")

    seats = plan.get("seats") or {}
    if seats:
        parts.append(" ".join(f"{name}:{count}" for name, count in seats.items()))

    prices = plan.get("prices") or {}
    price = plan.get("price")
    price_seat = plan.get("price_seat")
    if price_seat and price is not None:
        detail = " ".join(f"{name}¥{_money(value)}" for name, value in prices.items()) if prices else ""
        parts.append(f"{price_seat}¥{_money(price)}" + (f"（{detail}）" if detail else ""))
    elif prices:
        parts.append(" ".join(f"{name}¥{_money(value)}" for name, value in prices.items()))
    elif price is not None:
        parts.append(f"最低¥{_money(price)}")
    else:
        parts.append("票价待定")

    return "　".join(parts)


def _format_flight(plan: dict) -> str:
    """航班方案 -> 一行中文描述（含票面价 / 税费明细）"""
    head = f"【航班】{plan.get('no', '')}"
    if plan.get("airline"):
        head += f" {plan['airline']}"
    parts = [
        head,
        f"{plan.get('from', '')} {plan.get('depart_time', '')} → "
        f"{plan.get('to', '')} {plan.get('arrive_time', '')}",
    ]

    if plan.get("duration"):
        parts.append(f"历时 {plan['duration']}")
    if plan.get("status"):
        parts.append(str(plan["status"]))

    detail = plan.get("price_detail") or {}
    if plan.get("price") is not None:
        text = f"¥{_money(plan['price'])}"
        if detail:
            text += f"（票面 ¥{_money(detail.get('ticket'))}"
            extra = (_to_float(detail.get("tax")) or 0) + (_to_float(detail.get("oilfee")) or 0)
            if extra:
                text += f" + 税费 ¥{_money(extra)}"
            text += "）"
        parts.append(text)
        if plan.get("price_note"):
            parts.append(f"备注：{plan['price_note']}")
    else:
        parts.append("票价待定")

    return "　".join(parts)


def _format_one(plan: dict) -> str:
    """单个方案分发到对应格式化函数"""
    plan_type = plan.get("type")
    if plan_type == "train":
        return _format_train(plan)
    if plan_type == "flight":
        return _format_flight(plan)
    if plan_type == "train_transfer":
        return "【中转换乘】\n" + str(plan.get("summary") or "").strip()
    # 未知类型：把能展示的字段拼出来，不丢信息
    return "　".join(
        f"{key}:{value}" for key, value in plan.items() if isinstance(value, (str, int, float))
    )


def format_plans(payload: dict) -> str:
    """plan_trip 的返回 JSON -> 便于阅读的中文文本

    参数:
        payload：plan_trip 解析后的字典（status / query / plans / warnings …）
    返回:
        多行文本，首行是查询概览，之后逐条列方案，末尾附提示
    """
    query = payload.get("query") or {}
    plans = payload.get("plans") or []
    total = payload.get("total_matched", len(plans))

    # 查询信息可能缺失（例如服务端提前返回空结果），用通用文案兜底，避免出现「? → ?」
    header = f"{query.get('from') or '出发地'} → {query.get('to') or '目的地'}"
    if query.get("date"):
        header += f"　{query['date']}"
    if query.get("transport"):
        header += f"　交通方式={query['transport']}"
    lines = [f"{header}　共 {total} 个符合条件的方案（返回 {len(plans)} 个）"]

    if not plans:
        lines.append("没有查到符合条件的方案，可以换个日期、放宽席别/预算，或选择「火车+航班」一起查。")

    for index, plan in enumerate(plans, 1):
        text = _format_one(plan).replace("\n", "\n   ")
        lines.append(f"{index}. {text}")

    warnings = payload.get("warnings") or []
    if warnings:
        lines.append("")
        lines.append("提示：" + "；".join(str(w) for w in warnings))

    return "\n".join(lines)


# ------------------------- Agent 卡片 -------------------------
# 名字必须保持 TicketQueryAssistant，main.py / app.py 按这个名字做路由
agent_card = AgentCard(
    name="TicketQueryAssistant",
    description="基于 12306 与飞常准查询火车票、机票余票及票价的出行助手",
    url="http://localhost:5006",
    version="1.1.0",
    capabilities={"streaming": True, "memory": True},
    skills=[
        AgentSkill(
            name="execute ticket query",
            description="用自然语言查询火车票、机票的余票与票价，直达无票时自动给出中转换乘方案",
            examples=[
                "火车票 北京 上海 2026-12-20 二等座",
                "机票 北京 上海 2026-12-21",
                "明天从北京到上海最便宜的高铁",
            ],
        )
    ],
)


# ------------------------- A2A 服务器 -------------------------
class TicketQueryServer(A2AServer):
    """票务查询服务器：LLM 抽参数 → MCP 查票 → 文本结果"""

    def __init__(self):
        super().__init__(agent_card=agent_card)

    def handle_task(self, task):
        """处理 A2A 任务：解析自然语言、调用票务 MCP、回填任务状态"""
        # 1) 取出客户端传来的对话文本
        content = (task.message or {}).get("content", {})
        conversation = content.get("text", "") if isinstance(content, dict) else ""
        logger.info(f"对话历史及用户问题: {conversation}")

        try:
            # 2) 自然语言 -> 查询参数
            params = extract_plan_params(conversation)
            status = params.get("status")

            if status == "unsupported":
                task.status = TaskStatus(
                    state=TaskState.FAILED,
                    message={"role": "agent", "content": {"text": params.get("message", "暂不支持该票务类型。")}},
                )
                return task

            if status != "ok":
                # 缺信息：让客户端继续追问
                task.status = TaskStatus(
                    state=TaskState.INPUT_REQUIRED,
                    message={"role": "agent", "content": {"text": params.get("message", "请补充行程信息。")}},
                )
                return task

            # status / date_assumed 只是内部标记，真正调用 MCP 时不需要
            date_assumed = bool(params.get("date_assumed"))
            query_params = {k: v for k, v in params.items()
                            if k not in ("status", "date_assumed")}
            logger.info(f"票务查询参数: {query_params}")

            # 3) 方案太多时先追问偏好：一次一个问题，前端弹框点选，答完再查
            question = _next_question(query_params, conversation)
            if question:
                text = question["title"]
                task.status = TaskStatus(
                    state=TaskState.INPUT_REQUIRED,
                    message={"role": "agent", "content": {"text": _with_ask(text, question)}},
                )
                return task

            # 4) 调用票务 MCP（同步 handle_task 里用 asyncio.run 驱动异步客户端）
            raw = asyncio.run(asyncio.wait_for(get_ticket_plan(query_params), timeout=MCP_TIMEOUT))

            payload = _extract_json(raw) if isinstance(raw, str) else raw
            if not isinstance(payload, dict):
                payload = {"status": "error", "message": "票务服务返回内容无法解析。"}

            # 4) 处理失败 / 空结果 / 正常结果
            if payload.get("status") != "success":
                task.status = TaskStatus(
                    state=TaskState.FAILED,
                    message={"role": "agent",
                             "content": {"text": payload.get("message") or "票务查询失败，请稍后再试。"}},
                )
                return task

            response_text = format_plans(payload)

            # 用了默认日期就明确告诉用户，并给出换日期的快捷选项
            if date_assumed:
                response_text = (f"您没有说明出行日期，已按明天 {query_params['travel_date']} 查询。\n"
                                 f"想换日期可以直接点下面的选项。\n\n" + response_text)

            # 成功结果也附快捷选项：换日期 / 只看某一类交通
            quick_options = _date_options()
            if query_params.get("transport") == "both":
                quick_options += ["只看高铁/火车", "只看航班"]
            response_text = _with_options(response_text, quick_options)

            if not payload.get("plans"):
                # 查询本身成功，但没有任何方案：提示用户调整条件
                task.status = TaskStatus(
                    state=TaskState.INPUT_REQUIRED,
                    message={"role": "agent", "content": {"text": response_text}},
                )
                return task

            task.artifacts = [{"parts": [{"type": "text", "text": response_text}]}]
            task.status = TaskStatus(state=TaskState.COMPLETED)
            return task

        except asyncio.TimeoutError:
            logger.error("票务 MCP 查询超时")
            task.status = TaskStatus(
                state=TaskState.FAILED,
                message={"role": "agent", "content": {"text": f"查询超时（超过 {MCP_TIMEOUT} 秒），请稍后重试或缩小查询范围。"}},
            )
            return task
        except Exception as e:
            cause = _root_cause(e)
            logger.error(f"查询失败: {cause}")
            task.status = TaskStatus(
                state=TaskState.FAILED,
                message={"role": "agent", "content": {"text": f"查询失败: {cause} 请重试或提供更明确的信息。"}},
            )
            return task


if __name__ == "__main__":
    # 创建并运行服务器
    ticket_server = TicketQueryServer()
    print("\n=== 服务器信息 ===")
    print(f"名称: {ticket_server.agent_card.name}")
    print(f"描述: {ticket_server.agent_card.description}")
    print(f"票务 MCP: {TICKET_MCP_URL}")
    print("\n技能:")
    for skill in ticket_server.agent_card.skills:
        print(f"- {skill.name}: {skill.description}")
    # 运行服务器
    run_server(ticket_server, host="127.0.0.1", port=5006)
