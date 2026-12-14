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
    """统一错误返回：{"status":"error","message":...}"""
    return json.dumps({"status": "error", "message": msg, **extra}, ensure_ascii=False)


def _root_cause(e):
    """剥掉 ExceptionGroup 外壳，拿到最里层的真实异常"""
    while isinstance(e, _EG_TYPES) and e.exceptions:
        e = e.exceptions[0]
    return e


def _pick(d: dict, *keys):
    """按顺序取第一个非空字段（兼容不同数据源的不同字段名）"""
    for k in keys:
        v = d.get(k)
        if v not in (None, ""):
            return v
    return None


def _to_float(v):
    """把 "¥524.0" / "524" / 524 之类的值转成 float，无法转换返回 None"""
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
    """从文本/时间里提取 "HH:MM"，如 "2026-12-20 07:05:00" -> "07:05" """
    if v is None:
        return None
    m = _RE_TIME.search(str(v))
    if not m:
        return None
    h, mi = m.group(1).split(":")
    return f"{int(h):02d}:{mi}"


def _hhmm_to_min(hhmm):
    """"HH:MM" -> 当天第几分钟，用于比较时间先后"""
    h, m = hhmm.split(":")
    return int(h) * 60 + int(m)


def _duration_minutes(v):
    """"04:40" / "4小时40分" / "280" -> 分钟数；无法解析返回 None"""
    if v is None:
        return None
    s = str(v).strip()
    m = re.fullmatch(r"(\d{1,2}):(\d{2})", s)
    if m:
        return int(m[1]) * 60 + int(m[2])
    h = re.search(r"(\d+)\s*(?:小时|时|h|H)", s)
    mi = re.search(r"(\d+)\s*(?:分钟|分|m|M)", s)
    if h or mi:
        return (int(h[1]) * 60 if h else 0) + (int(mi[1]) if mi else 0)
    return int(s) if s.isdigit() else None


def _minutes_text(m):
    """分钟数 -> "4小时40分" 展示文本"""
    if m is None:
        return None
    return f"{m // 60}小时{m % 60}分" if m % 60 else f"{m // 60}小时"


def _parse_dt(s):
    """尝试多种日期时间格式解析，失败返回 None（用于计算跨天历时）"""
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
    """
    if not text:
        return None
    s = str(text).strip()

    # 1) 标准 JSON（本地自己构造的错误/成功结构）
    try:
        return json.loads(s)
    except (ValueError, TypeError):
        pass

    # 2) 去掉前缀，截取第一个 { 或 [ 到最后一个 } 或 ]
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
    """从任意嵌套结构里捞出列表，兼容 {"data": {...}} / {"flights": [...]} 等"""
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
    """
    key = (getattr(conf, "flight_api_key", "") or "").strip()
    if not key:
        return _json_error("未配置 FLIGHT_API_KEY，请在 .env 中设置 API Key")

    url = getattr(conf, "flight_mcp_url", "https://ai.variflight.com/servers/aviation/mcp")
    args = {k: v for k, v in (arguments or {}).items() if v not in (None, "")}

    try:
        headers = {"X-API-Key": key}          # 飞常准用 Header 传 Key
        # mcp 2.x 要传 httpx2 的 AsyncClient，headers 挂在 client 上
        async with httpx2.AsyncClient(headers=headers, timeout=30) as http_client:
            async with streamable_http_client(url, http_client=http_client) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    result = await session.call_tool(tool, args)
    except Exception as e:
        cause = _root_cause(e)
        logger.error(f"飞常准调用失败: {tool} {cause}")
        return _json_error(f"飞常准调用失败: {cause}")

    # 远端结果可能是一段或多段文本，拼起来交给调用方
    texts = [c.text for c in result.content if getattr(c, "text", None)]
    if getattr(result, "isError", False):
        return _json_error("".join(texts) or "飞常准返回错误")
    if texts:
        return "\n".join(texts)
    if getattr(result, "structuredContent", None):
        return json.dumps(result.structuredContent, ensure_ascii=False)
    return json.dumps({"status": "success", "tool": tool}, ensure_ascii=False)


# ---------------- 火车：查询 + 票价 + 归一化 ----------------
def _norm_train_ticket(t: dict, seat: str | None = None) -> dict:
    """把 train.search() 的单条车次转成统一方案结构

    t    ：train.parse() 产出的车次 dict（含 seats / price）
    seat ：指定席别；有值时优先取该席别票价，否则取查到的最低价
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
        chosen = price_map.get(seat) if seat else None
        plan["price"] = chosen if chosen is not None else min(price_map.values())
        if seat and chosen is not None:
            plan["price_seat"] = seat         # 标明价格对应的席别
    return {k: v for k, v in plan.items() if v is not None}


def _collect_trains(travel_date, from_station, to_station, depart_after, depart_before,
                    seat, high_speed_only, available_only):
    """火车查询：直达 + （无票时）自动中转，返回 (方案列表, 警告列表)

    票价由 train.search() 自动补齐，不再单独请求接口。
    """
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
    """
    # 税费在顶层：机建 tax、燃油 oilfee（字符串 "50" / "150"）
    tax = _to_float(_pick(item, "tax", "airportFee", "airportTax")) or 0.0
    oil = _to_float(_pick(item, "oilfee", "fuelFee", "fuelTax")) or 0.0

    # 顶层直接给价（部分接口版本）
    base = _to_float(_pick(item, "price", "cabinPrice", "ticketPrice", "lowPrice", "minPrice"))
    cabin_name = None

    if base is None:
        # 遍历 cabins，取最低价舱位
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

    info = {"ticket": base, "tax": tax, "oilfee": oil,
            "total": round(base + tax + oil, 2)}
    if cabin_name:
        info["cabin"] = cabin_name          # 最低价对应的舱位，如「经济舱」
    return info


def _extract_prices(text: str):
    """解析票价接口返回 -> (航班号->价格, 航线最低价, 警告文本)"""
    parsed = _try_json(text)
    if parsed is None:
        return {}, None, ("航班票价返回无法解析，已忽略价格" if text else None)
    if isinstance(parsed, dict) and parsed.get("status") == "error":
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
    """航空公司全称 -> 简称，如「海南航空股份有限公司」->「海南航空」"""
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
    """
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
        dur = _hhmm_to_min(arr_hm) - _hhmm_to_min(dep_hm)
        if dur < 0:
            dur += 24 * 60
    else:
        dur = None

    no = _pick(f, "FlightNo", "fnum", "flightNo", "flight_no")
    info = by_fnum.get(str(no).upper()) if no else None
    estimated = False
    if info is None and route_min:
        info, estimated = route_min, True     # 用航线最低价兜底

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
            plan["price_note"] = "当日该航线最低参考价，非本航班精确票价"
    return {k: v for k, v in plan.items() if v is not None}


async def _collect_flights(dep_code, arr_code, travel_date):
    """航班查询：航班列表 + 票价并发拉取，返回 (方案列表, 警告列表, 原始文本)"""
    warnings, raw = [], None

    # 两个接口互不依赖，并发请求缩短耗时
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
    """
    # ---- 参数校验 ----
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
        dep_code, arr_code = await asyncio.to_thread(
            lambda: (airport_code_dao.resolve_city_code(from_place),
                     airport_code_dao.resolve_city_code(to_place)))
        if not dep_code or not arr_code:
            unknown = "、".join(p for p, c in ((from_place, dep_code), (to_place, arr_code)) if not c)
            warnings.append(f"无法识别城市「{unknown}」的 IATA 三字码，已跳过航班查询"
                            "（可直接传三字码 BJS/SHA，或在 airports_code.txt 补充）")
        else:
            jobs.append(("flight", _collect_flights(dep_code, arr_code, travel_date)))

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
    filtered, unknown_price = [], 0
    for p in plans:
        dt = p.get("depart_time")
        if dt and ((after and dt < after) or (before and dt > before)):
            continue
        pr = p.get("price")
        if max_price is not None:
            if pr is not None and pr > max_price:
                continue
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
    """plan_trip 的同步包装。注意：已在事件循环内时请直接 await plan_trip(...)"""
    return asyncio.run(plan_trip(from_place, to_place, travel_date, **kwargs))


# ---------------- MCP 服务器 ----------------
def create_ticket_mcp_server():
    """创建并启动票务 MCP 服务器（streamable HTTP，端口 8001）"""
    ticket_mcp = MCPServer(
        name="TicketTools",
        instructions="出行方案查询：传入出发地、目的地、日期即可返回火车+航班综合方案（含票价），"
                     "可选预算、出发时间段、排序方式等。只支持查询。",
        log_level="ERROR",
    )

    @ticket_mcp.tool(
        name="plan_trip",
        description=(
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
        """MCP 工具入口：参数透传给 plan_trip"""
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
        """今天日期，本地计算不消耗任何接口额度"""
        return _date.today().strftime("%Y-%m-%d")

    @ticket_mcp.tool(
        name="reload_city_codes",
        description="重新读取 airports_code.txt 城市/机场三字码。改完文件后调用，立即生效，无需重启。"
    )
    def reload_city_codes() -> str:
        """强制刷新三字码缓存，返回数据来源与条数"""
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
