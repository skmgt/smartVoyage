# -*- coding: utf-8 -*-
"""
@filename: mcp_ticket_server.py
@author: skmgt
@time: 2026-12-13

票务 / 出行 MCP 服务，只做查询：
  - 火车：12306 余票 + 票价（train.py 的 search，票价自动补齐），
          直达无票时自动补查中转换乘
  - 航班：飞常准 Aviation MCP（远程 streamable HTTP），航班列表 + 票价
  - 统一入口：plan_trip（异步）/ plan_trip_sync（同步包装）
  - 城市/机场三字码：airport_code_dao（读取 airports_code.txt，不连数据库）

必选参数：from_place / to_place / travel_date
可选参数：max_price / depart_after / depart_before / transport / seat /
         high_speed_only / available_only / sort_by / limit

启动方式：
    python mcp_server/mcp_ticket_server.py
    以 streamable-http 传输监听 http://127.0.0.1:8001/mcp （端口 8001）。
    也可被 import，直接调用 plan_trip() / plan_trip_sync()。

对外提供的 MCP 工具：
    plan_trip          一站式出行方案（火车 + 航班，JSON）
    get_today_date     今天日期，供模型把“明天/下周五”换算成具体日期
    reload_city_codes  热重载 airports_code.txt

上下游与外部依赖：
    火车：mcp_server/train.py -> 12306 余票/票价/中转接口（同步 requests，
          在线程池里跑，避免阻塞事件循环）
    航班：飞常准 Aviation MCP（远程 streamable HTTP，需 Config.flight_api_key，
          可用 Config.flight_mcp_url 覆盖地址），通过 _call_variflight() 调用
    三字码：airport_code_dao + mcp_server/airports_code.txt
    上游：SmartVoyage 主对话流程通过 MCP 客户端调用，返回的 JSON 直接进模型上下文，
          因此所有错误都必须转成 {"status":"error"} JSON，而不是抛异常。

设计要点：
    查询侧只读不写（不下单、不占座）；火车与航班并发查询，任一失败只降级为
    warnings，不影响另一条渠道的结果。
"""
import asyncio
import ast
import json
import re
import sys
from datetime import date as _date, datetime
from pathlib import Path

import httpx2
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.server.mcpserver import MCPServer

# 直接运行本文件时（python mcp_server/mcp_ticket_server.py），把项目根目录加入模块搜索路径，
# 否则 from config / from create_logger 会找不到模块。
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import airport_code_dao
from config import Config
from create_logger import logger
from train import search, format_plan

conf = Config()   # 全局配置（数据库、飞常准 Key 等）

__all__ = ["plan_trip", "plan_trip_sync", "create_ticket_mcp_server"]

# 参数格式校验用
_RE_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")     # 2026-12-20
_RE_HHMM = re.compile(r"^\d{1,2}:\d{2}$")         # 06:30
_RE_TIME = re.compile(r"(\d{1,2}:\d{2})")         # 从任意文本里捞时间

# 兼容 Python 3.11+ 的异常组（anyio TaskGroup 会包一层）
try:
    _EG_TYPES = (BaseExceptionGroup,)
except NameError:
    _EG_TYPES = ()


# ---------------- 通用小工具 ----------------
def _json_error(msg: str, **extra) -> str:
    """统一错误返回：{"status":"error","message":...}

    参数：msg 给用户看的中文原因；extra 追加的附加字段（如 raw/route）
    返回：JSON 字符串（ensure_ascii=False，保证中文不被转义）
    """
    return json.dumps({"status": "error", "message": msg, **extra}, ensure_ascii=False)


def _root_cause(e):
    """剥掉 ExceptionGroup 外壳，拿到最里层的真实异常

    mcp 的 streamable HTTP 客户端内部用 anyio TaskGroup，超时/断连等异常
    会被包成 ExceptionGroup，直接 str() 只能看到 "unhandled errors in a TaskGroup"。
    返回：最内层异常对象（本身不是异常组时原样返回）。
    """
    while isinstance(e, _EG_TYPES) and e.exceptions:
        e = e.exceptions[0]
    return e


def _pick(d: dict, *keys):
    """按顺序取第一个非空字段（兼容不同数据源的不同字段名）

    参数：d 原始记录；keys 候选字段名（按优先级排列）
    返回：第一个非 None/非空串的值，全空时返回 None。
    用途：飞常准各接口版本字段命名不一致（FlightNo / fnum / flightNo），
          统一在这里做别名收敛，避免上层到处写 or 链。
    """
    for k in keys:
        v = d.get(k)
        if v not in (None, ""):
            return v
    return None


def _to_float(v):
    """把 "¥524.0" / "524" / 524 之类的值转成 float，无法转换返回 None

    参数：v 原始价格，可能是数字、带货币符号/单位的中文串
    返回：float 或 None（空值、"." 之类无意义内容）
    """
    if v is None or v == "":
        return None
    if isinstance(v, (int, float)):
        return float(v)
    s = re.sub(r"[^\d.]", "", str(v))       # 去掉货币符号、单位
    try:
        return float(s) if s not in ("", ".") else None
    except ValueError:
        return None


def _hhmm_from_text(v):
    """从文本/时间里提取 "HH:MM"，如 "2026-12-20 07:05:00" -> "07:05" 

    参数：v 任意值，通常为完整日期时间串
    返回："HH:MM" 字符串或 None（无时间串）。小时补零，分钟原样保留两位。
    """
    if v is None:
        return None
    m = _RE_TIME.search(str(v))
    if not m:
        return None
    h, mi = m.group(1).split(":")
    return f"{int(h):02d}:{mi}"


def _hhmm_to_min(hhmm):
    """"HH:MM" -> 当天第几分钟，用于比较时间先后

    参数：hhmm 形如 "06:30"（调用方需保证格式合法）
    返回：0~1439 的整数分钟数。
    """
    h, m = hhmm.split(":")
    return int(h) * 60 + int(m)


def _duration_minutes(v):
    """"04:40" / "4小时40分" / "280" -> 分钟数；无法解析返回 None

    参数：v 车次/航班历时字段，各渠道格式不统一
    返回：整数分钟数或 None，用于跨交通方式排序（sort_by=duration）。
    """
    if v is None:
        return None
    s = str(v).strip()
    m = re.fullmatch(r"(\d{1,2}):(\d{2})", s)
    if m:
        return int(m[1]) * 60 + int(m[2])
    h = re.search(r"(\d+)\s*(?:小时|时|h|H)", s)
    mi = re.search(r"(\d+)\s*(?:分钟|分|m|M)", s)
    if h or mi:
        # 两种单位可能只出现一个（"4小时" / "40分"），缺的按 0 计
        return (int(h[1]) * 60 if h else 0) + (int(mi[1]) if mi else 0)
    return int(s) if s.isdigit() else None


def _minutes_text(m):
    """分钟数 -> "4小时40分" 展示文本

    参数：m 分钟数或 None
    返回：中文历时文本；整点小时省略分钟部分，None 原样返回。
    """
    if m is None:
        return None
    return f"{m // 60}小时{m % 60}分" if m % 60 else f"{m // 60}小时"


def _parse_dt(s):
    """尝试多种日期时间格式解析，失败返回 None（用于计算跨天历时）

    参数：s 原始日期时间文本，可能是 "-" 或 "/" 分隔、带或不带秒
    返回：datetime 对象或 None；不做时区处理（飞常准/12306 都是本地时间）。
    """
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M",
                "%Y/%m/%d %H:%M:%S", "%Y/%m/%d %H:%M"):
        try:
            return datetime.strptime(str(s).strip(), fmt)
        except (ValueError, TypeError):
            pass
    return None


def _try_json(text):
    """把返回文本转成 Python 对象，失败返回 None

    飞常准的返回长这样：
        Flight search results: {'code': 200, 'data': [...]}
    有两个坑：前面带英文前缀；主体是 Python 字典 repr（单引号），不是标准 JSON。
    因此先按标准 JSON 解析，失败后截取 {...} / [...] 主体，再依次用
    json.loads 与 ast.literal_eval 兜底。

    参数：text 远端工具返回的原始文本（可能为空）
    返回：解析后的 dict/list，或 None（完全无法解析）
    """
    if not text:
        return None
    s = str(text).strip()

    # 1) 标准 JSON（本地自己构造的错误/成功结构）
    try:
        return json.loads(s)
    except (ValueError, TypeError):
        pass

    # 2) 去掉前缀，截取第一个 { 或 [ 到最后一个 } 或 ]（中间才是有效数据）
    starts = [i for i in (s.find("{"), s.find("[")) if i != -1]
    if not starts:
        return None
    chunk = s[min(starts):]
    end = max(chunk.rfind("}"), chunk.rfind("]"))
    if end != -1:
        chunk = chunk[:end + 1]

    # 3) 标准 JSON 或 Python 字面量（单引号、True/False/None）
    for loader in (json.loads, ast.literal_eval):
        try:
            return loader(chunk)
        except (ValueError, TypeError, SyntaxError, MemoryError, RecursionError):
            continue
    return None


def _as_items(obj):
    """从任意嵌套结构里捞出列表，兼容 {"data": {...}} / {"flights": [...]} 等

    参数：obj 已解析的 Python 对象
    返回：元素为 dict 的列表；传入单个 dict 时包成单元素列表，
          传入其他类型返回 []（保证调用方可以直接遍历）。
    """
    if isinstance(obj, list):
        return [x for x in obj if isinstance(x, dict)]
    if isinstance(obj, dict):
        for k in ("data", "flights", "flightList", "list",
                  "result", "itineraries", "items"):
            if k in obj:
                return _as_items(obj[k])
        return [obj]
    return []


# ---------------- 飞常准远端 MCP 调用 ----------------
async def _call_variflight(tool: str, arguments: dict) -> str:
    """调用飞常准 Aviation MCP 的某个工具，返回文本结果

    tool      ：远端工具名，如 searchFlightsByDepArr
    arguments ：该工具的参数对象，值为 None/空串的项会被过滤掉

    返回：远端返回的文本（多段内容用换行拼接）；
         失败时返回 {"status":"error","message":...} 的 JSON 字符串。
    副作用：读取 Config.flight_api_key、发起一次远程 MCP 会话（含 initialize）。

    这里不做重试：飞常准按 Key 计费/限流，重试收益低且容易放大配额消耗；
    30s 超时是经验值，航班查询偶发慢响应，太短会误判失败。
    """
    key = (getattr(conf, "flight_api_key", "") or "").strip()
    if not key:
        # 没配 Key 时直接给出可操作的提示，不要带着空 Key 去请求远端
        return _json_error("未配置 FLIGHT_API_KEY，请在 .env 中设置 API Key")

    url = getattr(conf, "flight_mcp_url", "https://ai.variflight.com/servers/aviation/mcp")
    # 远端工具对空值较敏感（可能被当成字符串 "None"），统一剔除
    args = {k: v for k, v in (arguments or {}).items() if v not in (None, "")}

    try:
        headers = {"X-API-Key": key}          # 飞常准用 Header 传 Key
        # mcp 2.x 要传 httpx2 的 AsyncClient，headers 挂在 client 上
        async with httpx2.AsyncClient(headers=headers, timeout=30) as http_client:
            async with streamable_http_client(url, http_client=http_client) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()      # MCP 握手，必须先调用
                    result = await session.call_tool(tool, args)
    except Exception as e:
        # 连接/鉴权/超时都在这里收敛成 JSON 错误，避免打断上层会话
        cause = _root_cause(e)
        logger.error(f"飞常准调用失败: {tool} {cause}")
        return _json_error(f"飞常准调用失败: {cause}")

    # 远端结果可能是一段或多段文本，拼起来交给调用方
    texts = [c.text for c in result.content if getattr(c, "text", None)]
    if getattr(result, "isError", False):
        return _json_error("".join(texts) or "飞常准返回错误")
    if texts:
        return "\n".join(texts)
    # 有些工具只回结构化内容，没有 text 块
    if getattr(result, "structuredContent", None):
        return json.dumps(result.structuredContent, ensure_ascii=False)
    return json.dumps({"status": "success", "tool": tool}, ensure_ascii=False)


# ---------------- 火车：查询 + 票价 + 归一化 ----------------
def _norm_train_ticket(t: dict, seat: str | None = None) -> dict:
    """把 train.search() 的单条车次转成统一方案结构

    t    ：train.parse() 产出的车次 dict（含 seats / price）
    seat ：指定席别；有值时优先取该席别票价，否则取查到的最低价

    返回：与航班方案字段对齐的 dict（type=no/from/to/时间/历时/余票/票价），
          None 值的键会被剔除，避免返回一堆 null 干扰模型阅读。
    """
    price_map = t.get("price") or {}          # {席别名: 价格}，未查票价时为空
    seats = {k: v for k, v in (t.get("seats") or {}).items() if v}   # 去掉无此席别

    plan = {
        "type": "train",
        "no": t.get("train"),                 # 车次号
        "from": t.get("from"),                # 出发站中文名
        "to": t.get("to"),                    # 到达站中文名
        "depart_time": t.get("depart"),
        "arrive_time": t.get("arrive"),
        "duration": t.get("duration"),        # 历时文本，如 04:40
        "duration_min": _duration_minutes(t.get("duration")),
        "can_buy": t.get("can_buy"),          # Y=可预订 / N=不可
        "seats": seats or None,               # 各席别余票文案
    }

    if price_map:
        plan["prices"] = price_map            # 全部席别票价
        # 指定席别且查到该席别价时用它；否则退回全车次最低价，至少给个参考
        chosen = price_map.get(seat) if seat else None
        plan["price"] = chosen if chosen is not None else min(price_map.values())
        if seat and chosen is not None:
            plan["price_seat"] = seat         # 标明价格对应的席别
    return {k: v for k, v in plan.items() if v is not None}


def _collect_trains(travel_date, from_station, to_station, depart_after, depart_before,
                    seat, high_speed_only, available_only):
    """火车查询：直达 + （无票时）自动中转，返回 (方案列表, 警告列表)

    票价由 train.search() 自动补齐，不再单独请求接口。

    参数与 plan_trip 同名参数一致，时间已是 "HH:MM" 或 None。
    返回：plans 为归一化后的方案列表（直达为结构化字段，中转为文本摘要）；
          warnings 收集非致命问题，由调用方放进返回体提示模型。
    副作用：同步阻塞地请求 12306，故调用方必须用 asyncio.to_thread 包起来。
    """
    # mode="direct" 时 train.search() 内部会在直达无票时自动补查中转
    result = search(travel_date, from_station, to_station,
                    depart_after=depart_after, depart_before=depart_before,
                    seat=seat, high_speed_only=high_speed_only,
                    available_only=available_only, mode="direct")

    warnings = []                                       # 非致命问题，随结果返回
    plans = [_norm_train_ticket(t, seat) for t in result.get("direct", [])]

    # 中转方案是文本块（train.format_plan 的输出），直接作为摘要挂上
    for p in result.get("transfer", []) or []:
        plans.append({"type": "train_transfer", "summary": format_plan(p)})

    if result.get("transfer_error"):
        warnings.append(f"中转查询异常: {result['transfer_error']}")
    return plans, warnings


# ---------------- 航班：查询 + 票价 + 归一化 ----------------
def _price_info(item: dict):
    """从票价条目里取 {票面价, 机建费, 燃油费, 总价}；没有票面价返回 None

    飞常准 getFlightPriceByCities 把各舱位价格放在 cabins 列表里，
    每个舱位一个 price；这里取最低价作为该航班的可售报价。

    参数：item 为票价接口返回的单条记录（按航班或按航线聚合）
    返回：{"ticket","tax","oilfee","total"[,"cabin"]}；完全没价格时返回 None，
          让调用方跳过该条而不是塞一个 0 元假报价。
    """
    # 税费在顶层：机建 tax、燃油 oilfee（字符串 "50" / "150"）
    tax = _to_float(_pick(item, "tax", "airportFee", "airportTax")) or 0.0
    oil = _to_float(_pick(item, "oilfee", "fuelFee", "fuelTax")) or 0.0

    # 顶层直接给价（部分接口版本）
    base = _to_float(_pick(item, "price", "cabinPrice", "ticketPrice", "lowPrice", "minPrice"))
    cabin_name = None

    if base is None:
        # 遍历 cabins，取最低价舱位：同一航班不同舱位差价可达数倍，
        # 用户问「这条航线大概多少钱」，最低价才是可比口径
        candidates = []
        for cabin in (item.get("cabins") or []):
            if not isinstance(cabin, dict):
                continue
            price = _to_float(_pick(cabin, "price", "cabinPrice", "discountPrice"))
            if price:
                candidates.append((price, _pick(cabin, "classname", "cabinclass")))
        if not candidates:
            return None
        base, cabin_name = min(candidates, key=lambda pair: pair[0])

    # total 统一为「票面价 + 机建 + 燃油」，让火车/航班预算过滤口径一致
    info = {"ticket": base, "tax": tax, "oilfee": oil,
            "total": round(base + tax + oil, 2)}
    if cabin_name:
        info["cabin"] = cabin_name          # 最低价对应的舱位，如「经济舱」
    return info


def _extract_prices(text: str):
    """解析票价接口返回 -> (航班号->价格, 航线最低价, 警告文本)

    参数：text 为 _call_variflight("getFlightPriceByCities", ...) 的原始文本
    返回：by_fnum  按航班号（大写）索引的最低价信息（_price_info 结构）
          route_min 全航线最低价，用于给匹配不到精确票价的航班兜底
          warning  非空表示有解析/查询问题，调用方并入 warnings
    说明：同一航班有多个舱位价时保留 total 最低的；同一航班多次出现也按此规则去重。
    """
    parsed = _try_json(text)
    if parsed is None:
        return {}, None, ("航班票价返回无法解析，已忽略价格" if text else None)
    if isinstance(parsed, dict) and parsed.get("status") == "error":
        # 远端明确报错（Key 无效/参数不支持），把原因透传给用户
        return {}, None, f"票价查询失败: {parsed.get('message')}"

    by_fnum, route_min = {}, None       # 按航班号索引 / 全航线最低
    for it in _as_items(parsed):
        info = _price_info(it)
        if not info:
            continue
        # 飞常准票价接口用 flightno（小写），其他数据源可能用 FlightNo
        fn = _pick(it, "flightno", "fnum", "FlightNo", "flightNo", "flight_no")
        if fn:
            fn = str(fn).upper()
            # 同一航班多个舱位时保留最低总价
            if fn not in by_fnum or info["total"] < by_fnum[fn]["total"]:
                by_fnum[fn] = info
        if route_min is None or info["total"] < route_min["total"]:
            route_min = info
    return by_fnum, route_min, None


def _short_airline(name):
    """航空公司全称 -> 简称，如「海南航空股份有限公司」->「海南航空」

    参数：name 接口给的航司名，可能为 None
    返回：去掉公司后缀的名称，或 None（无名称时保持 None 便于上层剔除字段）
    只删一个后缀就返回，避免「XX有限责任公司」被反复裁剪。
    """
    if not name:
        return None
    text = str(name).strip()
    for suffix in ("股份有限公司", "有限责任公司", "有限公司"):
        if text.endswith(suffix):
            return text[:-len(suffix)] or text
    return text


def _norm_flight(f: dict, by_fnum: dict, route_min) -> dict:
    """把一条航班原始数据转成统一方案结构

    精确匹配到航班票价就用它；匹配不到时用航线最低价兜底并加备注，
    避免所有航班都缺价格。

    参数：
        f         ：航班列表接口的单条原始记录
        by_fnum   ：_extract_prices() 得到的「航班号 -> 票价信息」
        route_min ：该航线最低价，作为匹配不到时的参考
    返回：与火车方案字段对齐的 dict（type/no/航司/机场/时间/历时/状态/价格），
          None 值的键已剔除；用了兜底价时会带 price_note 说明不是本航班精确价。
    """
    # 时间字段各版本命名不一，按常见候选顺序取第一个非空值
    dep_raw = _pick(f, "FlightDeptimePlanDate", "planDepTime", "depTime",
                    "dep_time", "scheduledDepTime")
    arr_raw = _pick(f, "FlightArrtimePlanDate", "planArrTime", "arrTime",
                    "arr_time", "scheduledArrTime")
    dep_hm, arr_hm = _hhmm_from_text(dep_raw), _hhmm_from_text(arr_raw)

    # 优先用完整日期时间算历时（跨天更准），退而用 HH:MM 相减
    d1, d2 = _parse_dt(dep_raw), _parse_dt(arr_raw)
    if d1 and d2 and d2 > d1:
        dur = int((d2 - d1).total_seconds() // 60)
    elif dep_hm and arr_hm:
        # 只有 HH:MM 时相减，负数说明跨天（如 23:50 -> 01:30）加回一天
        dur = _hhmm_to_min(arr_hm) - _hhmm_to_min(dep_hm)
        if dur < 0:
            dur += 24 * 60
    else:
        dur = None

    no = _pick(f, "FlightNo", "fnum", "flightNo", "flight_no")
    info = by_fnum.get(str(no).upper()) if no else None
    estimated = False
    if info is None and route_min:
        info, estimated = route_min, True     # 用航线最低价兜底，并标记为估算值

    plan = {
        "type": "flight",
        "no": no,
        "airline": _short_airline(_pick(f, "FlightCompany", "airline", "airlineName")),
        # 展示用中文机场名（上海浦东/广州白云），没有就退回三字码
        "from": _pick(f, "FlightDepAirport", "depAirport", "FlightDepcode", "dep", "depcode"),
        "to": _pick(f, "FlightArrAirport", "arrAirport", "FlightArrcode", "arr", "arrcode"),
        "from_code": _pick(f, "FlightDepcode", "dep", "depcode", "dep_code"),
        "to_code": _pick(f, "FlightArrcode", "arr", "arrcode", "arr_code"),
        "depart_terminal": _pick(f, "FlightHTerminal", "depTerminal"),
        "arrive_terminal": _pick(f, "FlightTerminal", "arrTerminal"),
        "depart_time": dep_hm,
        "arrive_time": arr_hm,
        "actual_depart_time": _hhmm_from_text(_pick(f, "FlightDeptimeDate", "actualDepTime")),
        "duration": _minutes_text(dur),
        "duration_min": dur,
        "status": _pick(f, "FlightState", "FlightStatus", "status", "flightStatus"),
        "ontime_rate": _pick(f, "OntimeRate", "ontimeRate"),
    }
    if info:
        plan["price"] = info["total"]
        plan["price_detail"] = info           # 票面价 / 机建 / 燃油（+最低价舱位）
        if estimated:
            # 明确的备注：让模型在回答里说明这是参考价，避免误导用户以为能买到
            plan["price_note"] = "当日该航线最低参考价，非本航班精确票价"
    return {k: v for k, v in plan.items() if v is not None}


async def _collect_flights(dep_code, arr_code, travel_date):
    """航班查询：航班列表 + 票价并发拉取，返回 (方案列表, 警告列表, 原始文本)

    参数：dep_code/arr_code 为 IATA 城市码（如 BJS/SHA），travel_date 为 YYYY-MM-DD
    返回：plans 归一化后的航班方案；warnings 非致命问题；
          raw 仅在航班结果无法解析时回传原文，便于排查（否则为 None）
    """
    warnings, raw = [], None

    # 两个接口互不依赖，并发请求缩短耗时
    # limit=50 覆盖一天内的常见班次；detail=summary 只取要用的字段，降低响应体积
    flights_txt, price_txt = await asyncio.gather(
        _call_variflight("searchFlightsByDepArr", {
            "date": travel_date, "depcity": dep_code, "arrcity": arr_code,
            "limit": 50, "detail": "summary"}),
        _call_variflight("getFlightPriceByCities", {
            "dep_city": dep_code, "arr_city": arr_code, "dep_date": travel_date}),
    )

    parsed = _try_json(flights_txt)
    if isinstance(parsed, dict) and parsed.get("status") == "error":
        return [], [f"航班查询失败: {parsed.get('message')}"], None

    items = _as_items(parsed) if parsed is not None else []
    by_fnum, route_min, pw = _extract_prices(price_txt)
    if pw:
        warnings.append(pw)

    plans = [_norm_flight(f, by_fnum, route_min) for f in items]
    plans = [p for p in plans if p.get("no") or p.get("depart_time")]   # 丢掉无意义条目

    # 已取消的航班不能作为出行方案，直接剔除并说明数量
    cancelled = [p for p in plans if "取消" in str(p.get("status") or "")]
    if cancelled:
        plans = [p for p in plans if "取消" not in str(p.get("status") or "")]
        warnings.append(f"已过滤 {len(cancelled)} 个取消状态的航班")

    if not plans:
        if flights_txt:
            raw = flights_txt                 # 解析失败时把原文回传，便于排查
            warnings.append("航班结果无法解析为结构化方案，原文见 flight_raw")
        return [], warnings, raw
    if not by_fnum and route_min is None and not pw:
        warnings.append("未查到该航线票价信息，航班方案缺少价格")
    return plans, warnings, raw


# ---------------- 对外统一入口 ----------------
async def plan_trip(
    from_place: str,
    to_place: str,
    travel_date: str,
    *,
    max_price: float | None = None,
    depart_after: str | None = None,
    depart_before: str | None = None,
    transport: str = "both",
    seat: str | None = None,
    high_speed_only: bool = False,
    available_only: bool = False,
    sort_by: str = "depart_time",
    limit: int = 10,
) -> str:
    """一站式出行方案：火车 + 航班并发查询、合并、过滤、排序，返回 JSON 字符串

    必选：
        from_place / to_place ：出发地 / 目的地，中文城市名、车站名或 IATA 三字码
        travel_date           ：出行日期，YYYY-MM-DD

    可选：
        max_price       ：预算上限（元），缺价的方案不参与过滤但会提示
        depart_after    ：最早出发时间 HH:MM
        depart_before   ：最晚出发时间 HH:MM
        transport       ：train / flight / both，默认 both
        seat            ：火车席别，指定后票价按该席别取
        high_speed_only ：只看 G/D 高铁动车（仅火车）
        available_only  ：只看有票车次（仅火车，需配合 seat）
        sort_by         ：price / depart_time / duration，默认 depart_time
        limit           ：返回方案数上限，1~50，默认 10

    返回：JSON 字符串。成功为 {"status":"success", query, total_matched,
          plan_count, train_count, flight_count, plans[,
          warnings][, flight_raw]}；参数非法或整体失败为
          {"status":"error","message":...}。
    副作用：写 info/error 日志；发起 12306 与飞常准的网络请求
          （火车走线程池，航班走异步，两者并发）。
    容错：任何一路查询失败都只记 warnings，另一路结果照常返回，
          保证模型总能拿到可用的部分结果。
    """
    # ---- 参数校验 ----
    # 全部在入口处一次性校验完：错误直接以 JSON 返回给模型，避免带着坏参数去打外部接口
    if not (from_place or "").strip() or not (to_place or "").strip():
        return _json_error("from_place / to_place 不能为空")
    if not _RE_DATE.match(travel_date or ""):
        return _json_error("travel_date 格式应为 YYYY-MM-DD，如 2026-12-20")
    for label, v in (("depart_after", depart_after), ("depart_before", depart_before)):
        if v:
            if not _RE_HHMM.match(v):
                return _json_error(f"{label} 格式应为 HH:MM，如 06:30")
            h, mi = v.split(":")
            if int(h) > 23 or int(mi) > 59:
                return _json_error(f"{label} 不是合法时间")
    if transport not in ("train", "flight", "both"):
        return _json_error('transport 只能是 "train" / "flight" / "both"')
    if sort_by not in ("price", "depart_time", "duration"):
        return _json_error('sort_by 只能是 "price" / "depart_time" / "duration"')
    try:
        limit = max(1, min(int(limit), 50))       # 夹到 1~50，防止异常值
    except (TypeError, ValueError):
        return _json_error("limit 应为整数")
    if max_price is not None:
        max_price = _to_float(max_price)
        if max_price is None or max_price <= 0:
            return _json_error("max_price 应为正数（单位：元）")

    after = _hhmm_from_text(depart_after) if depart_after else None
    before = _hhmm_from_text(depart_before) if depart_before else None
    logger.info(f"出行方案: {travel_date} {from_place}->{to_place} transport={transport} "
                f"max_price={max_price} {after}~{before} sort={sort_by}")

    # ---- 并发发起查询任务 ----
    warnings, plans, flight_raw = [], [], None
    jobs = []                                     # [(类型, 协程或线程任务)]
    if transport in ("train", "both"):
        # requests 是同步库，丢到线程池里跑，避免阻塞事件循环
        jobs.append(("train", asyncio.to_thread(
            _collect_trains, travel_date, from_place.strip(), to_place.strip(),
            after, before, seat, high_speed_only, available_only)))

    dep_code = arr_code = None                    # 航班用的 IATA 城市码
    if transport in ("flight", "both"):
        # 三字码解析是本地字典查找，但放进线程池，避免以后改成读文件时阻塞事件循环
        dep_code, arr_code = await asyncio.to_thread(
            lambda: (airport_code_dao.resolve_city_code(from_place),
                     airport_code_dao.resolve_city_code(to_place)))
        if not dep_code or not arr_code:
            # 解析失败只跳过航班，火车照常查；提示里给出可操作的两条出路
            unknown = "、".join(p for p, c in ((from_place, dep_code), (to_place, arr_code)) if not c)
            warnings.append(f"无法识别城市「{unknown}」的 IATA 三字码，已跳过航班查询"
                            "（可直接传三字码 BJS/SHA，或在 airports_code.txt 补充）")
        else:
            jobs.append(("flight", _collect_flights(dep_code, arr_code, travel_date)))

    # return_exceptions=True：任一任务抛异常也不取消其他任务，异常在下面统一转 warnings
    results = await asyncio.gather(*(c for _, c in jobs), return_exceptions=True)
    for (kind, _), res in zip(jobs, results):
        if isinstance(res, BaseException):
            cause = _root_cause(res)
            logger.error(f"{kind} 查询失败: {cause}")
            warnings.append(f"{'火车' if kind == 'train' else '航班'}查询失败: {cause}")
            continue
        if kind == "train":
            tp, tw = res
            plans.extend(tp)
            warnings.extend(tw)
        else:
            fp, fw, flight_raw = res
            plans.extend(fp)
            warnings.extend(fw)

    # ---- 按时间 / 预算二次过滤 ----
    # 火车侧已按时间段筛过，航班侧没有筛（飞常准不支持按时间段过滤），
    # 所以统一在这里对两种方案做一次时间过滤，口径一致
    filtered, unknown_price = [], 0
    for p in plans:
        dt = p.get("depart_time")
        if dt and ((after and dt < after) or (before and dt > before)):
            continue
        pr = p.get("price")
        if max_price is not None:
            if pr is not None and pr > max_price:
                continue                          # 明确超预算，剔除
            if pr is None:
                unknown_price += 1                # 缺价的保留，只记账
        filtered.append(p)
    if max_price is not None and unknown_price:
        warnings.append(f"{unknown_price} 个方案缺少价格信息，未按 max_price 过滤")

    # ---- 排序 ----
    def key(p):
        """排序键：缺值统一排后面，再按出发时间兜底，保证顺序稳定"""
        ptime = p.get("depart_time") or "99:99"
        pr, dur = p.get("price"), p.get("duration_min")
        if sort_by == "price":
            return (pr is None, pr or 0, ptime)
        if sort_by == "duration":
            return (dur is None, dur or 0, ptime)
        return (ptime, pr is None, pr or 0)

    filtered.sort(key=key)
    total = len(filtered)                     # 过滤后的总数（截断前）
    plans = filtered[:limit]                  # 实际返回的方案

    # ---- 组装返回 ----
    # query 里只回显用户实际传了的过滤条件（用 ** 条件展开），
    # 避免把一堆 null 塞给模型造成误解；flight_route 便于用户核对城市码解析结果。
    payload = {
        "status": "success",
        "query": {
            "from": from_place, "to": to_place, "date": travel_date,
            "transport": transport, "sort_by": sort_by,
            **({"max_price": max_price} if max_price is not None else {}),
            **({"depart_after": after} if after else {}),
            **({"depart_before": before} if before else {}),
            **({"seat": seat} if seat else {}),
            **({"flight_route": f"{dep_code}-{arr_code}"} if dep_code and arr_code else {}),
        },
        "total_matched": total,
        "plan_count": len(plans),
        "train_count": sum(1 for p in plans if p["type"].startswith("train")),
        "flight_count": sum(1 for p in plans if p["type"] == "flight"),
        "plans": plans,
    }
    if flight_raw:
        payload["flight_raw"] = flight_raw     # 航班解析失败时的原文
    if warnings:
        payload["warnings"] = warnings
    return json.dumps(payload, ensure_ascii=False)


def plan_trip_sync(from_place: str, to_place: str, travel_date: str, **kwargs) -> str:
    """plan_trip 的同步包装。注意：已在事件循环内时请直接 await plan_trip(...)

    参数：与 plan_trip 相同，额外参数通过 kwargs 透传
    返回：plan_trip 的 JSON 字符串
    限制：内部用 asyncio.run() 新建事件循环，在已有事件循环的线程里调用会报错。
    """
    return asyncio.run(plan_trip(from_place, to_place, travel_date, **kwargs))


# ---------------- MCP 服务器 ----------------
def create_ticket_mcp_server():
    """创建并启动票务 MCP 服务器（streamable HTTP，端口 8001）

    依次完成：实例化 MCPServer、注册 plan_trip / get_today_date /
    reload_city_codes 三个工具、打印信息并用 run() 阻塞启动。

    副作用：写日志、向 stdout 打印访问地址、占用 127.0.0.1:8001；正常运行时不会返回。
    """
    # instructions 会作为服务级说明下发给模型，帮助它判断什么时候该连这个服务
    ticket_mcp = MCPServer(
        name="TicketTools",
        instructions="出行方案查询：传入出发地、目的地、日期即可返回火车+航班综合方案（含票价），"
                     "可选预算、出发时间段、排序方式等。只支持查询。",
        log_level="ERROR",
    )

    @ticket_mcp.tool(
        name="plan_trip",
        description=(
            # description 是模型选工具的唯一依据，把必选/可选参数与数据来源都写清楚，
            # 否则模型容易漏传 travel_date 或误以为能下单
            "一站式出行方案查询：必选 from_place（出发地）、to_place（目的地）、travel_date（YYYY-MM-DD）。"
            "地点支持中文城市/车站名（如 北京、上海虹桥），也接受 IATA 三字码（BJS/SHA/PEK/PVG）。"
            "可选：max_price 预算上限（元，火车票价来自12306，航班价含税费，缺价方案不会被过滤但会提示）；"
            "depart_after / depart_before 出发时间段（HH:MM）；"
            "transport=train/flight/both（默认 both）；"
            "seat 火车席别（商务座/一等座/二等座/软卧/硬卧/硬座，指定后票价按该席别取）；"
            "high_speed_only 只看高铁动车、available_only 只看有票（仅对火车生效）；"
            "sort_by=price/depart_time/duration（默认 depart_time）；limit 返回条数（默认10）。"
            "火车票价自动查询，直达无票时自动包含中转换乘方案。"
        )
    )
    async def plan_trip_tool(
        from_place: str,
        to_place: str,
        travel_date: str,
        max_price: float | None = None,
        depart_after: str | None = None,
        depart_before: str | None = None,
        transport: str = "both",
        seat: str | None = None,
        high_speed_only: bool = False,
        available_only: bool = False,
        sort_by: str = "depart_time",
        limit: int = 10,
    ) -> str:
        """MCP 工具入口：参数透传给 plan_trip

        参数与 plan_trip 完全一致（MCP 会把 JSON 参数按类型映射到这里）；
        返回 plan_trip 的 JSON 字符串，异常已在 plan_trip 内部转成错误 JSON。
        """
        return await plan_trip(from_place, to_place, travel_date,
                               max_price=max_price, depart_after=depart_after,
                               depart_before=depart_before, transport=transport,
                               seat=seat, high_speed_only=high_speed_only,
                               available_only=available_only, sort_by=sort_by,
                               limit=limit)

    @ticket_mcp.tool(
        name="get_today_date",
        description="返回今天的日期（YYYY-MM-DD），用于把“明天 / 下周五”换算成具体日期。"
    )
    def get_today_date() -> str:
        """今天日期，本地计算不消耗任何接口额度

        返回：当前本地日期 "YYYY-MM-DD"（服务器时区）。
        存在的意义：模型没有实时时钟，把“明天/下周五”换算成具体日期必须靠这个工具。
        """
        return _date.today().strftime("%Y-%m-%d")

    @ticket_mcp.tool(
        name="reload_city_codes",
        description="重新读取 airports_code.txt 城市/机场三字码。改完文件后调用，立即生效，无需重启。"
    )
    def reload_city_codes() -> str:
        """强制刷新三字码缓存，返回数据来源与条数

        返回：{"status":"success", source, count, city_count, file} 的 JSON；
              重载失败时返回 {"status":"error","message":...}（不抛异常）。
        副作用：重新读取 airports_code.txt 并覆盖进程内的三张映射表。
        """
        try:
            info = airport_code_dao.reload()
            return json.dumps({"status": "success", **info}, ensure_ascii=False)
        except Exception as e:
            return _json_error(f"重载失败: {e}")

    # 启动日志 + 运行服务器
    logger.info("=== 票务MCP服务器信息 ===")
    logger.info(f"名称: {ticket_mcp.name}")
    logger.info(f"描述: {ticket_mcp.instructions}")
    try:
        print("服务器已启动，请访问 http://127.0.0.1:8001/mcp")
        ticket_mcp.run(transport="streamable-http", host="127.0.0.1", port=8001)
    except Exception as e:
        print(f"服务器启动失败: {e}")


if __name__ == "__main__":
    create_ticket_mcp_server()
