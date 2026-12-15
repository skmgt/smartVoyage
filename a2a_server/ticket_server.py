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

@description:
    票务查询 A2A 服务（端口 5006，监听 127.0.0.1），负责把用户的自然语言出行需求
    整理为结构化查询参数，再通过票务 MCP 查询火车票 / 机票并格式化中文结果。

启动方式：
    在项目根目录执行 `.venv/Scripts/python.exe a2a_server/ticket_server.py`
    （或由上层 main.py / app.py 按 AgentCard 名称 TicketQueryAssistant 路由调用）。

上下游依赖：
    - 上游：A2A 客户端（Web 前端 / 主控 Agent），传入包含对话历史的文本消息；
    - 大模型：config.Config 中的 OpenAI 兼容接口，用于抽取查询参数；
    - 下游：mcp_ticket_server（http://127.0.0.1:8001/mcp）的 plan_trip 工具，
      由它对接 12306（火车余票 / 票价 / 中转换乘）与飞常准 Aviation MCP（航班）。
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
    """剥掉异常组外壳，拿到最里层的真实异常，日志里才不会只看到一句 TaskGroup

    参数:
        error：捕获到的异常对象，可能是 anyio / asyncio 抛出的异常组
    返回:
        最里层的真实异常对象；若不是异常组则原样返回
    """
    while _EXCEPTION_GROUP_TYPES and isinstance(error, _EXCEPTION_GROUP_TYPES) and error.exceptions:
        # 并发调用时 TaskGroup 会把子任务异常包进 BaseExceptionGroup，逐层取第一个子异常
        error = error.exceptions[0]
    return error


def _extract_json(text):
    """从模型输出里提取 JSON 对象；失败返回 None

    参数:
        text：大模型返回的原始文本，或 MCP 工具返回的文本
    返回:
        解析成功时返回 dict / list 等 JSON 值（这里主要期望 dict），
        文本为空、找不到花括号或不是合法 JSON 时返回 None
    兼容三种情况：纯 JSON、被 ```json 代码块包住、JSON 前后夹着说明文字。
    """
    if not isinstance(text, str) or not text.strip():
        return None
    t = text.strip()
    # 模型有时会套上 Markdown 代码块围栏，先剥掉围栏再截取 JSON
    if t.startswith("```"):                                   # 去掉代码块围栏
        t = re.sub(r"^```[a-zA-Z]*\s*", "", t)
        t = re.sub(r"\s*```$", "", t)
    # 取第一个 { 到最后一个 }，兼容 JSON 前后夹带解释文字的情况
    start, end = t.find("{"), t.rfind("}")
    if start == -1 or end <= start:
        return None
    try:
        return json.loads(t[start:end + 1])
    except (ValueError, TypeError):
        return None


def _to_float(value):
    """从 "1000" / "¥1000" / "一千" 里尽力取数字；取不到返回 None

    参数:
        value：模型抽取出的预算等字段，可能是数字或带货币符号的字符串
    返回:
        解析出的浮点数；空值、纯中文数字（如“一千”）或无法解析时返回 None
    """
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        return float(value)
    # 只抓取 ASCII 数字部分，纯中文数字无法识别时由上层按“未提供预算”处理
    m = re.search(r"\d+(?:\.\d+)?", str(value))
    if not m:
        return None
    try:
        return float(m.group())
    except ValueError:
        return None


def _norm_hhmm(value):
    """"7:30" / "07:30" / "7:5" -> "07:30" / "07:05"；不合法返回 None

    参数:
        value：模型给出的出发时段边界，如 "7:30"、"07:00"
    返回:
        补零后的 HH:MM 字符串；格式不匹配或时 / 分越界时返回 None
    """
    if not value:
        return None
    m = _RE_HHMM.match(str(value).strip())
    if not m:
        return None
    hour, minute = int(m.group(1)), int(m.group(2))
    # 过滤 25:00、08:90 之类的非法时间，避免传给 MCP 后引发异常
    if hour > 23 or minute > 59:
        return None
    return f"{hour:02d}:{minute:02d}"


def _norm_transport(value):
    """交通方式归一化，识别不了默认 both（什么都不限）

    参数:
        value：模型输出的交通方式，可能是 train / 火车 / 高铁 / flight / 飞机 等
    返回:
        映射到 _TRANSPORT_MAP 后的标准取值（train / flight / both）
    """
    key = str(value or "").strip().lower()
    return _TRANSPORT_MAP.get(key, "both")


def _norm_seat(value):
    """席别归一化；不认识的返回 None（等于不限席别）

    参数:
        value：模型输出的席别，可能是“二等”“软卧”等口语说法
    返回:
        标准席别字符串（必须属于 _VALID_SEATS）；空值或无法识别时返回 None
    """
    if not value:
        return None
    key = str(value).strip()
    # 先用映射表补齐“二等”->“二等座”，再用白名单兜底，防止把非法值传给 MCP
    seat = _SEAT_MAP.get(key, key)
    return seat if seat in _VALID_SEATS else None


def _norm_limit(value, default=10):
    """条数夹到 1~50，异常值用默认值

    参数:
        value：模型输出的返回条数限制
        default：value 缺失或不是整数时使用的默认条数
    返回:
        1~50 之间的整数
    """
    try:
        return max(1, min(int(value), 50))
    except (TypeError, ValueError):
        return default


# ---------------- 快捷选项 ----------------
def _date_options(days=(0, 1, 2)):
    """今天 / 明天 / 后天的日期选项；点击后直接把这串文本当消息发出去

    参数:
        days：相对今天的天数偏移序列，默认取今天(0)、明天(1)、后天(2)
    返回:
        形如 ["今天 2026-12-15", "明天 2026-12-16", ...] 的快捷选项列表
    """
    # 统一按 Asia/Shanghai 时区计算，避免服务器时区与用户预期不一致
    base = datetime.now(pytz.timezone("Asia/Shanghai")).date()
    labels = ("今天", "明天", "后天")
    return [f"{labels[i]} {(base + timedelta(days=offset)).strftime('%Y-%m-%d')}"
            for i, offset in enumerate(days)]


def _with_options(message, options):
    """在文本末尾追加 [[options: ...]] 标记，供 Web 前端渲染成按钮

    参数:
        message：已生成的回复正文
        options：可点击的快捷选项文本列表，允许包含空值或重复项
    返回:
        去掉空项和重复项后拼接好标记的文本；没有有效选项时原样返回 message
    """
    # 去重并保持原顺序，避免前端出现重复按钮
    seen, unique = set(), []
    for option in (options or []):
        option = (option or "").strip()
        if option and option not in seen:
            seen.add(option)
            unique.append(option)
    if not unique:
        return message
    # 协议约定：[[options: A|B|C]]，前端解析后把每个选项渲染成按钮
    return f"{message}\n\n[[options: {'|'.join(unique)}]]"


def _default_date():
    """用户没说日期时默认查明天

    返回:
        Asia/Shanghai 时区下明天的日期字符串（YYYY-MM-DD）
    """
    return (datetime.now(pytz.timezone("Asia/Shanghai")) + timedelta(days=1)).strftime("%Y-%m-%d")


def _normalize_params(data: dict) -> dict:
    """把模型给出的字段整理成 plan_trip 可直接使用的参数

    参数:
        data：_extract_json() 从大模型输出解析出的原始字典，字段可能缺失或为 null
    返回:
        统一结构：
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

    # 统一转小写后判断，容忍模型输出 OK / Unsupported 等大小写差异
    status = str(data.get("status") or "").strip().lower()
    if status == "unsupported":
        return {"status": "unsupported",
                "message": data.get("message") or "目前只能查询火车票和机票，暂不支持其他票务。"}
    # 模型可能因为「缺日期」就返回 input_required，但按本服务的策略缺日期默认明天，
    # 所以这里不直接追问，继续往下校验字段；只有出发地/目的地缺失才真的追问。

    from_place = str(data.get("from_place") or "").strip()
    to_place = str(data.get("to_place") or "").strip()
    travel_date = str(data.get("travel_date") or "").strip()

    # 城市是必需项，缺了没法查；把缺失项拼成“出发地、目的地”提示用户补齐
    missing = [label for label, value in
               (("出发地", from_place), ("目的地", to_place)) if not value]
    if missing:
        # 已经带了日期就只追问城市，不再重复给日期按钮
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
        # 只校验 YYYY-MM-DD 外形，具体日期是否合法交给 MCP / 上游判断
        return {"status": "input_required",
                "message": _with_options(
                    f"日期「{travel_date}」格式不对，请用 YYYY-MM-DD，例如 2026-12-20。",
                    _date_options())}

    # 组装最终传给 MCP 必需的基础字段；status / date_assumed 仅在本服务内部流转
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

    # 预算必须为正数，0 或负数视为未提供，避免误筛掉全部结果
    max_price = _to_float(data.get("max_price"))
    if max_price is not None and max_price > 0:
        params["max_price"] = max_price

    # 出发时段上下界统一补零成 HH:MM；无效时间直接丢弃（等于不限）
    after = _norm_hhmm(data.get("depart_after"))
    if after:
        params["depart_after"] = after

    before = _norm_hhmm(data.get("depart_before"))
    if before:
        params["depart_before"] = before

    # 排序方式只放行白名单值，其他值不传，由 MCP 使用默认排序
    sort_by = str(data.get("sort_by") or "").strip().lower()
    if sort_by in _VALID_SORTS:
        params["sort_by"] = sort_by

    return params


# ------------------------- 偏好追问（前端弹框） -------------------------
# 一次出行方案往往有几十个，直接铺开用户没法选。这里按「出发时段 → 预算 → 席别」
# 逐个追问，每次只问一个问题，前端渲染成弹框：点选项即回答，也可以选「其他」自己填。
# 用户说「不限 / 都行 / 直接看」就把剩余问题全部跳过。
# 列表顺序即追问顺序；每个字典包含 key（维度标识）、title（弹框标题）、
# hint（辅助说明）和 options（label 展示文案 / value 选中后回传的文本）。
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
    """追问进度用的行程标识：出发地|目的地|日期

    参数:
        params：归一化后的查询参数字典
    返回:
        由出发地、目的地、日期拼接出的缓存 key；字段缺失时对应位置为空串
    """
    return "|".join(str(params.get(k) or "") for k in ("from_place", "to_place", "travel_date"))


def _asked_dims(key):
    """取该行程已问过的维度集合；超过 TTL 视为没问过

    参数:
        key：_trip_key() 生成的行程标识
    返回:
        该行程已问过的维度集合（可能为新空集合）
    副作用:
        顺手清理 _ASK_STATE / _ASK_LAST 中超过 _ASK_TTL 的过期行程缓存
    """
    now = time.time()
    # 每次读取时惰性清理过期项，避免进程内缓存随行程数量无限增长
    for stale in [k for k, (_, ts) in _ASK_STATE.items() if now - ts > _ASK_TTL]:
        _ASK_STATE.pop(stale, None)
        _ASK_LAST.pop(stale, None)
    dims, _ = _ASK_STATE.get(key, (set(), now))
    return dims


def _mark_asked(key, dims):
    """把维度记为已问过（同一行程复用同一个集合对象）

    参数:
        key：_trip_key() 生成的行程标识
        dims：本次要追加标记的维度 key 列表；为空时直接返回
    副作用:
        更新 _ASK_STATE[key] 的维度集合并刷新最后更新时间
    """
    if not dims:
        return
    current = _asked_dims(key)
    current.update(dims)
    _ASK_STATE[key] = (current, time.time())


def _next_question(params, conversation):
    """判断还要不要追问，需要就返回问题字典，否则返回 None

    参数:
        params：已归一化的查询参数，用于判断用户是否已给出时段 / 预算 / 席别
        conversation：客户端传来的完整对话文本，取最后一行作为当前用户输入
    返回:
        下一个要追问的问题字典，或 None 表示无需追问、可以开始查询

    规则：
    - 用户已经说过的维度（时段 / 预算 / 席别）不再问；
    - 用户说「不限 / 都行 / 直接看」时，剩余问题全部跳过；
    - 纯航班不追问席别（航班没有火车席别可筛）。
    """
    key = _trip_key(params)

    # 对话文本通常以最后一行为本轮用户输入（前文是历史记录）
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
    """实际计算下一个要问的问题（不含幂等逻辑）

    参数:
        key：行程标识，用于读写追问进度缓存
        params：归一化后的查询参数，用来识别用户已经给出的偏好
        last_user：本轮用户消息，用来识别“不限 / 都行 / 直接看”这类跳过指令
    返回:
        下一个待追问的问题字典；所有维度都已问过或已给出时返回 None
    """
    # 用户明确表示不想被追问：一次性把全部维度记为已问过，后续直接查询
    if re.search(r"不限|都行|都可以|直接看|看全部|全部方案", last_user):
        _mark_asked(key, [q["key"] for q in _ASK_QUESTIONS])
        return None

    # 从模型已抽取的参数反推用户已经表达过的偏好维度，这些维度无需再问
    given = set()
    if params.get("depart_after") or params.get("depart_before"):
        given.add("time_window")
    if params.get("max_price"):
        given.add("budget")
    if params.get("seat"):
        given.add("seat")
    _mark_asked(key, given)

    # 按 _ASK_QUESTIONS 的固定顺序找第一个尚未覆盖的维度
    asked = _asked_dims(key)
    for question in _ASK_QUESTIONS:
        dim = question["key"]
        if dim in asked or dim in given:
            continue
        # 纯航班没有火车席别可选，跳过席别追问
        if dim == "seat" and params.get("transport") == "flight":
            continue
        _mark_asked(key, [dim])
        return question
    return None


def _with_ask(text, question):
    """把问题以 [[ask: {...}]] 标记附在文本末尾，前端据此弹框

    参数:
        text：展示给用户的引导正文（通常是问题标题）
        question：_ASK_QUESTIONS 中的问题字典
    返回:
        末尾附带 [[ask: <JSON>]] 协议标记的完整回复文本
    """
    # 保持中文不转义，保证前端弹框文案可读
    payload = json.dumps(question, ensure_ascii=False)
    # 协议约定：[[ask: {...}]]，前端解析 JSON 后渲染单选弹框
    return f"{text}\n\n[[ask: {payload}]]"


def extract_plan_params(conversation: str) -> dict:
    """调用大模型，把对话历史解析成 plan_trip 参数

    参数:
        conversation：A2A 客户端传来的文本，形如「User: 火车票 北京 上海 2026-12-20」
    返回:
        _normalize_params() 的结果（ok / input_required / unsupported）
    副作用:
        调用外部大模型接口并写入日志；模型调用失败或输出无法解析时降级为追问文案
    """
    # 把当前日期注入提示词，方便模型把“明天 / 这周五”等相对日期换算成具体日期
    current_date = datetime.now(pytz.timezone("Asia/Shanghai")).strftime("%Y-%m-%d")
    messages = [
        SystemMessage(content=_EXTRACT_SYSTEM_PROMPT),
        HumanMessage(content=f"当前日期：{current_date}（Asia/Shanghai）\n对话历史：\n{conversation}"),
    ]

    try:
        response = llm.invoke(messages)
    except Exception as e:
        # 大模型不可用时不让整个 A2A 任务抛异常，返回可继续对话的追问状态
        logger.error(f"参数解析失败: {e}")
        return {"status": "input_required", "message": "票务助手暂时不可用，请稍后再试。"}

    # 兼容 content 为字符串或内容块列表的模型
    content = response.content
    if isinstance(content, list):
        # 部分模型返回 [{"type": "text", "text": "..."}] 形式，这里拼回纯文本
        content = "".join(
            str(part.get("text", "")) if isinstance(part, dict) else str(part) for part in content
        )
    output = str(content).strip()
    logger.info(f"LLM 原始输出: {output}")

    data = _extract_json(output)
    if data is None:
        # 模型没按 JSON 格式输出时，引导用户按“出发地 目的地 日期”重述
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
    副作用:
        与 TICKET_MCP_URL 建立短连接网络请求，并把调用结果或失败原因写入日志
    """
    # 过滤空值，避免把 None 传给 MCP 工具触发参数校验
    arguments = {k: v for k, v in (params or {}).items() if v not in (None, "")}

    try:
        # 每次查询新建一次 Streamable HTTP 连接，避免长连接状态在并发 / 重启后失效
        # mcp 2.x：streamable_http_client 直接返回 (read, write) 二元组
        async with streamable_http_client(TICKET_MCP_URL) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                # 工具名与 mcp_ticket_server 暴露的 plan_trip 对齐
                result = await session.call_tool("plan_trip", arguments)
    except Exception as e:
        # 并发异常可能被包在 ExceptionGroup 里，先剥壳再记录和回传给用户
        cause = _root_cause(e)
        logger.error(f"票务 MCP 调用失败: {cause}")
        return json.dumps({"status": "error", "message": f"票务服务调用失败：{cause}"}, ensure_ascii=False)

    # mcp 2.x 返回 CallToolResult：content 是内容块列表，isError 表示工具内部报错
    # 只收集带 text 的文本块，plan_trip 的 JSON 结果就在这些文本块中
    texts = [c.text for c in (getattr(result, "content", None) or []) if getattr(c, "text", None)]
    text = "\n".join(texts).strip()

    if getattr(result, "isError", False):
        # MCP 协议层报错（工具内部异常），把工具错误文案原样透出给上层格式化
        logger.error(f"票务 MCP 返回错误: {text}")
        return json.dumps({"status": "error", "message": text or "票务服务返回错误"}, ensure_ascii=False)

    # 有些工具只填 structuredContent 不填 content，这里做兜底序列化
    if not text and getattr(result, "structuredContent", None):
        text = json.dumps(result.structuredContent, ensure_ascii=False)

    # 日志只截取前 800 字符，避免几十条方案把日志刷爆
    logger.info(f"票务 MCP 返回: {text[:800]}")
    return text or json.dumps({"status": "error", "message": "票务服务没有返回内容"}, ensure_ascii=False)


# ------------------------- 结果格式化 -------------------------
def _money(value):
    """金额展示：整数不带小数，其余保留两位；None 返回空串

    参数:
        value：价格数字或带单位的字符串（来自票务 MCP 的结果字段）
    返回:
        格式化后的金额字符串；空值返回空串，非数字字符串原样返回
    """
    if value is None or value == "":
        return ""
    try:
        number = float(value)
    except (TypeError, ValueError):
        # 无法转数字时保留原始文本，避免静默丢失价格信息
        return str(value)
    # 接近整数（误差 < 0.01）时省掉 .00，否则保留两位小数展示角分
    return f"{number:.0f}" if abs(number - round(number)) < 0.01 else f"{number:.2f}"


def _format_train(plan: dict) -> str:
    """火车方案 -> 一行中文描述（含余票与票价）

    参数:
        plan：plan_trip 返回的单个火车方案字典（type=train）
    返回:
        用全角空格分隔的单行中文文本
    """
    parts = [
        f"【火车】{plan.get('no', '')}　"
        f"{plan.get('from', '')} {plan.get('depart_time', '')} → "
        f"{plan.get('to', '')} {plan.get('arrive_time', '')}"
    ]

    if plan.get("duration"):
        parts.append(f"历时 {plan['duration']}")

    # 余票字段形如 {"二等座": "有", "一等座": 12}，直接按 key:value 拼接
    seats = plan.get("seats") or {}
    if seats:
        parts.append(" ".join(f"{name}:{count}" for name, count in seats.items()))

    # 票价有三种可能形态：指定席别报价 + 各席别明细 / 仅各席别明细 / 仅最低价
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
    """航班方案 -> 一行中文描述（含票面价 / 税费明细）

    参数:
        plan：plan_trip 返回的单个航班方案字典（type=flight）
    返回:
        用全角空格分隔的单行中文文本
    """
    # 航班号必显示，航空公司有值才追加，避免出现多余空格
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
        # 航班状态（如“准点 / 延误”）直接转字符串展示
        parts.append(str(plan["status"]))

    detail = plan.get("price_detail") or {}
    if plan.get("price") is not None:
        text = f"¥{_money(plan['price'])}"
        if detail:
            # 展示总价时附带票面价与税费（机建+燃油），让用户知道价格构成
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
    """单个方案分发到对应格式化函数

    参数:
        plan：plan_trip 返回的单个方案字典，按 type 字段区分火车 / 航班 / 中转换乘
    返回:
        对应的中文描述文本；未知类型时退化为基础字段拼接
    """
    plan_type = plan.get("type")
    if plan_type == "train":
        return _format_train(plan)
    if plan_type == "flight":
        return _format_flight(plan)
    if plan_type == "train_transfer":
        # 中转换乘方案由 MCP 直接给出整段 summary 文本，此处只加标题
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
    # 未返回 total_matched 时退化为本次返回条数，避免概览显示空值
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

    # 多行方案（如中转换乘）后续行缩进三个空格，保证编号层级清晰
    for index, plan in enumerate(plans, 1):
        text = _format_one(plan).replace("\n", "\n   ")
        lines.append(f"{index}. {text}")

    # warnings 来自 MCP（如部分车次票价查询失败），统一放到末尾提示区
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
    """票务查询服务器：LLM 抽参数 → 偏好追问 → MCP 查票 → 文本结果

    继承 python_a2a.A2AServer，使用模块级 agent_card 向 A2A 网络注册自身能力；
    每个请求由 handle_task() 同步处理，内部通过 asyncio.run 驱动异步 MCP 客户端。
    """

    def __init__(self):
        """初始化服务器并绑定模块级 AgentCard（含名称、地址与技能声明）"""
        super().__init__(agent_card=agent_card)

    def handle_task(self, task):
        """处理 A2A 任务：解析自然语言、调用票务 MCP、回填任务状态

        参数:
            task：python_a2a 的任务对象，task.message 中带有客户端传入的文本内容
        返回:
            回填了 task.status（必要时含 task.artifacts / 追问消息）的同一个 task 对象
        副作用:
            调用大模型与票务 MCP，写日志；根据结果设置 INPUT_REQUIRED / COMPLETED / FAILED
        """
        # 1) 取出客户端传来的对话文本；message.content 不是 dict 时按空文本兜底
        content = (task.message or {}).get("content", {})
        conversation = content.get("text", "") if isinstance(content, dict) else ""
        logger.info(f"对话历史及用户问题: {conversation}")

        try:
            # 2) 自然语言 -> 查询参数
            params = extract_plan_params(conversation)
            status = params.get("status")

            if status == "unsupported":
                # 超出票务范围（如演唱会 / 酒店）：以 FAILED 结束并说明原因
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
                # 问题标题做正文，[[ask: ...]] 标记携带完整问题结构供前端弹框
                text = question["title"]
                task.status = TaskStatus(
                    state=TaskState.INPUT_REQUIRED,
                    message={"role": "agent", "content": {"text": _with_ask(text, question)}},
                )
                return task

            # 4) 调用票务 MCP（同步 handle_task 里用 asyncio.run 驱动异步客户端）
            #    整体等待上限 MCP_TIMEOUT 秒，超时由外层 except asyncio.TimeoutError 兜底
            raw = asyncio.run(asyncio.wait_for(get_ticket_plan(query_params), timeout=MCP_TIMEOUT))

            # MCP 正常返回 JSON 文本；解析失败统一降级为 error 结构，避免后续取字段报错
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
            # [[options: ...]] 标记由前端解析成按钮，点击后把选项文本作为新一轮用户消息发送
            quick_options = _date_options()
            if query_params.get("transport") == "both":
                quick_options += ["只看高铁/火车", "只看航班"]
            response_text = _with_options(response_text, quick_options)

            if not payload.get("plans"):
                # 查询本身成功，但没有任何方案：用 INPUT_REQUIRED 状态引导用户调整条件
                task.status = TaskStatus(
                    state=TaskState.INPUT_REQUIRED,
                    message={"role": "agent", "content": {"text": response_text}},
                )
                return task

            # 正常有方案：文本放进 artifact 作为任务产物，任务状态置为 COMPLETED
            task.artifacts = [{"parts": [{"type": "text", "text": response_text}]}]
            task.status = TaskStatus(state=TaskState.COMPLETED)
            return task

        except asyncio.TimeoutError:
            # asyncio.wait_for 超时：返回明确的超时提示，避免 A2A 客户端无限等待
            logger.error("票务 MCP 查询超时")
            task.status = TaskStatus(
                state=TaskState.FAILED,
                message={"role": "agent", "content": {"text": f"查询超时（超过 {MCP_TIMEOUT} 秒），请稍后重试或缩小查询范围。"}},
            )
            return task
        except Exception as e:
            # 任意未预期异常都在这里收敛为 FAILED 任务，保证 handle_task 不向外抛错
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
    # 启动前在控制台打印服务信息，方便确认 AgentCard 与票务 MCP 地址
    print("\n=== 服务器信息 ===")
    print(f"名称: {ticket_server.agent_card.name}")
    print(f"描述: {ticket_server.agent_card.description}")
    print(f"票务 MCP: {TICKET_MCP_URL}")
    print("\n技能:")
    for skill in ticket_server.agent_card.skills:
        print(f"- {skill.name}: {skill.description}")
    # 运行服务器
    run_server(ticket_server, host="127.0.0.1", port=5006)
