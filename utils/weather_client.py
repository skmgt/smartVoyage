# -*- Coding:UTF-8 -*- #
"""
@filename:weather_client.py
@author:skmgt
@time:2026-12-14
@description: 实时天气客户端（数据源：UApiPro 查询天气接口）

设计原则：
    天气查询不再依赖 MySQL / 本地 weather_data 表，每次查询都直连远端接口。
    MCP 工具、A2A 天气代理和命令行工具统一走这里，避免三处各写一套解析。

接口：
    GET https://uapis.cn/api/v1/misc/weather
    文档：https://uapis.cn/docs/api-reference/get-misc-weather

鉴权：
    接口公开可用，无需 API Key。若设置了环境变量 UAPI_KEY，会以
    Authorization: Bearer <key> 方式调用，把用量归属到对应账号。

输入 / 输出：
    输入：城市名 + 可选起始日期 + 天数（1~7）。
    输出：结构固定的 dict（status / city / current / data / available_dates / source），
         可直接 json.dumps 回传给前端；文本渲染另由 format_weather_text 提供。

被谁调用：
    utils/spider_weather.py 的命令行工具；
    以及 MCP 工具、A2A 天气代理等上层入口——它们都只调用 query_weather，
    不各自解析接口返回，避免多处口径不一致。

外部依赖：
    requests（HTTP）、pytz（Asia/Shanghai 时区）。
    接口返回字段名可能变化，所有字段读取都用 .get() 并允许缺失。
"""

from __future__ import annotations

import json
import os
import time
from datetime import date, datetime, timedelta
from typing import Any

import pytz
import requests

BASE_URL = "https://uapis.cn/api/v1/misc/weather"
DOC_URL = "https://uapis.cn/docs/api-reference/get-misc-weather"
API_KEY = os.getenv("UAPI_KEY", "")
# Windows 自带时区库缺少 IANA 数据，项目已依赖 pytz，这里保持同一套时区实现
TZ = pytz.timezone("Asia/Shanghai")
MAX_FORECAST_DAYS = 7
REQUEST_TIMEOUT = 15
MAX_RETRIES = 3

# 天气描述里只要出现这些字，就按降水天气处理；规划引擎据此优先安排室内景点
RAIN_KEYWORDS = ("雨", "雪", "雷", "冰雹", "冻雨", "阵雨", "暴雨", "大雨", "中雨", "小雨")


class WeatherError(Exception):
    """天气查询失败，message 可直接展示给用户。

    之所以自定义异常而不是直接抛 ValueError/HTTPError：
    上层（MCP 工具、CLI）需要把失败信息原样回给用户，
    异常文本必须已经是人话，不需要再翻译一遍。
    """


def today() -> date:
    """按 Asia/Shanghai 返回今天，避免服务器时区不同导致日期错位。

    返回：
        上海时区的当天 date。服务器可能部署在 UTC，直接用 date.today()
        会在北京时间 00:00~08:00 之间少算一天。
    """
    return datetime.now(TZ).date()


def parse_date(value: date | datetime | str | None) -> date:
    """把 YYYY-MM-DD / YYYY/MM/DD / YYYY年MM月DD日 解析为 date；空值返回今天。

    参数：
        value：date / datetime / 字符串 / None。
    返回：
        解析出的 date；None 或空串返回 today()。
    异常：
        WeatherError：三种格式都匹配不上时抛出（提示用户用 YYYY-MM-DD）。
    """
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value

    text = str(value or "").strip()
    if not text:
        return today()

    for fmt in ("%Y-%m-%d", "%Y/%m/%d", "%Y年%m月%d日"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    raise WeatherError(f"无法识别的日期「{value}」，请使用 YYYY-MM-DD 格式。")


def _headers() -> dict[str, str]:
    """构造请求头：固定 JSON 与自报 UA，配置了 UAPI_KEY 时追加 Bearer 鉴权。

    返回：
        可直接传给 requests 的 headers 字典。
    """
    headers = {
        "Accept": "application/json",
        "User-Agent": "SmartVoyage-WeatherClient/1.0",
    }
    # 接口本身公开，带 key 只是为了把用量归属到账号，不影响可用性
    if API_KEY:
        headers["Authorization"] = f"Bearer {API_KEY}"
    return headers


def fetch_weather(
    city: str,
    *,
    extended: bool = True,
    forecast: bool = True,
    timeout: int = REQUEST_TIMEOUT,
    retries: int = MAX_RETRIES,
) -> dict[str, Any]:
    """调用实时天气接口，返回原始 JSON。

    400 / 404 属于业务错误（参数无效、城市不存在），立即失败不重试；
    网络抖动、429 限流、5xx 才退避重试。

    参数：
        city：城市名（接口按中文城市名匹配）。
        extended：是否要扩展字段（含 AQI、日出日落等）。
        forecast：是否要逐日预报。
        timeout：单次请求超时秒数。
        retries：最大尝试次数（含首次）。
    返回：
        接口原始 JSON dict（字段名未改写，由 normalize_* 负责映射）。
    异常：
        WeatherError：城市为空、数据无法解析、业务错误或重试耗尽。
    """
    city = (city or "").strip()
    if not city:
        raise WeatherError("请提供要查询的城市。")

    # hourly/minutely/indices 关掉：规划只需要实况 + 逐日，多要字段会拖慢响应
    params = {
        "city": city,
        "extended": "true" if extended else "false",
        "forecast": "true" if forecast else "false",
        "hourly": "false",
        "minutely": "false",
        "indices": "false",
        "lang": "zh",
    }

    last_error = ""
    for attempt in range(1, max(1, retries) + 1):
        try:
            response = requests.get(
                BASE_URL, params=params, headers=_headers(), timeout=timeout
            )
        except requests.RequestException as exc:
            # 连接失败/超时：可重试，先记下原因继续下一轮
            last_error = f"网络请求失败：{exc}"
        else:
            if response.status_code == 200:
                try:
                    payload = response.json()
                except ValueError as exc:
                    # 200 却不是 JSON，说明服务端异常，重试也不会好，直接失败
                    raise WeatherError("天气服务返回了无法解析的数据。") from exc
                if not isinstance(payload, dict):
                    raise WeatherError("天气服务返回的数据格式不正确。")
                return payload

            # 非 200：尽量从响应体里取出可读的 message，取不到才退回响应原文
            try:
                body = response.json()
            except ValueError:
                body = {}
            message = (
                body.get("message")
                or body.get("error")
                or (response.text or "")[:200]
                or "未知错误"
            )
            if response.status_code in (400, 404):
                raise WeatherError(f"城市「{city}」查询失败：{message}")
            last_error = f"HTTP {response.status_code}：{message}"

        # 退避：第 n 次失败后等 n 秒，避免 429 时继续加压
        if attempt < retries:
            time.sleep(attempt)

    raise WeatherError(f"天气服务暂时不可用，请稍后重试。{last_error}".strip())


def _num(value: Any) -> Any:
    """接口数值可能是字符串或小数，统一成 JSON 友好的 int / float。

    参数：
        value：接口原值。
    返回：
        整数值返回 int（"25"→25，25.0→25），带小数的返回 1 位小数的 float；
        None / 空串返回 None；无法转数字时原样返回（保留原始文本便于排查）。
    """
    if value is None or value == "":
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return value
    return int(number) if number.is_integer() else round(number, 1)


def _is_rainy(day: dict[str, Any]) -> bool:
    """判定某天是否算作雨天，供规划引擎优先安排室内景点。

    参数：
        day：normalize_day 产出的逐日 dict（读 text_day/text_night/precip/pop）。
    返回：
        True 表示按降水天气处理。三条判据任一命中即可：
            1. 白天或夜间天气描述里出现雨/雪/雷等关键字
            2. 降水量 > 0
            3. 降水概率 ≥ 50%（即使没下，也值得按雨天预案准备）
    """
    text = f"{day.get('text_day') or ''}{day.get('text_night') or ''}"
    if any(keyword in text for keyword in RAIN_KEYWORDS):
        return True

    precip = _num(day.get("precip"))
    if isinstance(precip, (int, float)) and precip > 0:
        return True

    # 降水概率达到 50% 也提醒规划器按雨天准备，避免整天都在室外
    pop = _num(day.get("pop"))
    return isinstance(pop, (int, float)) and pop >= 50


def normalize_day(raw: dict[str, Any], city: str) -> dict[str, Any]:
    """把接口的 forecast 项映射成稳定的内部字段。

    参数：
        raw：接口 forecast 数组中的一项。
        city：城市名，写进结果便于多城市结果直接拼在一张表里。
    返回：
        字段固定的 dict，含 fx_date / text_day / temp_max / precip / is_rain 等。
    说明：
        接口字段名（weather_day/weather_night）与内部命名不同，映射在这里一次性完成；
        日期解析失败时退回原始字符串，宁可格式不统一也不要丢掉这一天。
    """
    try:
        fx_date = parse_date(raw.get("date"))
    except WeatherError:
        fx_date = None

    day = {
        "city": city,
        "fx_date": fx_date.isoformat() if fx_date else raw.get("date"),
        "week": raw.get("week"),
        "text_day": raw.get("weather_day"),
        "text_night": raw.get("weather_night"),
        "temp_max": _num(raw.get("temp_max")),
        "temp_min": _num(raw.get("temp_min")),
        "humidity": _num(raw.get("humidity")),
        "wind_dir_day": raw.get("wind_dir_day"),
        "wind_scale_day": raw.get("wind_scale_day"),
        "wind_dir_night": raw.get("wind_dir_night"),
        "wind_scale_night": raw.get("wind_scale_night"),
        "precip": _num(raw.get("precip")),
        "pop": _num(raw.get("pop")),
        "cloud": _num(raw.get("cloud")),
        "uv_index": _num(raw.get("uv_index")),
        "sunrise": raw.get("sunrise"),
        "sunset": raw.get("sunset"),
    }
    # is_rain 由已归一化的字段算出，放在最后，保证用的是 _num 处理后的数值
    day["is_rain"] = _is_rainy(day)
    return day


def normalize_current(raw: dict[str, Any]) -> dict[str, Any]:
    """把接口顶层实况字段整理成统一结构。

    参数：
        raw：fetch_weather 返回的完整 JSON（实况字段在顶层）。
    返回：
        含温度/体感/风/能见度/AQI/污染物/上报时间的 dict。
    说明：
        缺失字段保留 None 而不是删键：前端按固定键取值，删键会改变结构。
    """
    return {
        "city": raw.get("city"),
        "province": raw.get("province"),
        "adcode": raw.get("adcode"),
        "weather": raw.get("weather"),
        "weather_icon": raw.get("weather_icon"),
        "temperature": _num(raw.get("temperature")),
        "feels_like": _num(raw.get("feels_like")),
        "temp_max": _num(raw.get("temp_max")),
        "temp_min": _num(raw.get("temp_min")),
        "humidity": _num(raw.get("humidity")),
        "wind_direction": raw.get("wind_direction"),
        "wind_power": raw.get("wind_power"),
        "visibility": _num(raw.get("visibility")),
        "pressure": _num(raw.get("pressure")),
        "uv": _num(raw.get("uv")),
        "precipitation": _num(raw.get("precipitation")),
        "cloud": _num(raw.get("cloud")),
        "aqi": _num(raw.get("aqi")),
        "aqi_level": raw.get("aqi_level"),
        "aqi_category": raw.get("aqi_category"),
        "aqi_primary": raw.get("aqi_primary"),
        "air_pollutants": raw.get("air_pollutants") or {},
        "report_time": raw.get("report_time"),
    }


def query_weather(
    city: str,
    target_date: date | datetime | str | None = None,
    days: int = 1,
) -> dict[str, Any]:
    """查询指定城市、指定起始日期的实时天气预报（最多 7 天）。

    返回结构固定：
        {
            "status": "success" | "no_data",
            "city": "北京",
            "current": {...},          # 当前实况
            "data": [...],             # 命中日期范围的逐日预报
            "available_dates": [...],  # 接口实际覆盖的日期
            "message": "...",          # no_data / 部分缺失时的说明
            "source": {...},
        }

    参数：
        city：城市名。
        target_date：起始日期，空值表示今天。
        days：连续查询天数，会被截到 1~7（接口只提供 7 天预报）。
    返回：
        上述结构的 dict。部分日期超出预报范围时仍返回 success，
        并在 message 里列出被跳过的日期。
    异常：
        WeatherError：城市为空、日期或 days 非法、接口调用失败。
    """
    city = (city or "").strip()
    if not city:
        raise WeatherError("请提供要查询的城市。")

    start = parse_date(target_date)
    try:
        days = int(days)
    except (TypeError, ValueError) as exc:
        raise WeatherError("days 必须是 1-7 的整数。") from exc
    if days < 1:
        raise WeatherError("days 必须大于 0。")
    # 接口最多给 7 天，多的部分无法满足，静默截断比报错更友好
    days = min(days, MAX_FORECAST_DAYS)

    raw = fetch_weather(city)
    # 用接口返回的规范城市名（可能是「北京市」），保证结果里的 city 与数据一致
    city_name = raw.get("city") or city
    forecast_days = [
        normalize_day(item, city_name)
        for item in (raw.get("forecast") or [])
        if isinstance(item, dict)
    ]
    # 按日期建索引，后面按用户请求的日期区间取用
    by_date = {item["fx_date"]: item for item in forecast_days if item["fx_date"]}

    wanted = [(start + timedelta(days=offset)).isoformat() for offset in range(days)]
    selected = [by_date[key] for key in wanted if key in by_date]

    result: dict[str, Any] = {
        "status": "success" if selected else "no_data",
        "city": city_name,
        "province": raw.get("province"),
        "current": normalize_current(raw),
        "data": selected,
        "available_dates": sorted(by_date),
        "source": {
            "name": "UApiPro",
            "url": BASE_URL,
            "doc": DOC_URL,
            "realtime": True,
            "report_time": raw.get("report_time"),
        },
    }

    # 没命中任何日期时给出可操作的原因说明，而不是只返回空数组
    if not selected:
        if by_date:
            result["message"] = (
                f"实时预报只覆盖 {min(by_date)} ~ {max(by_date)}，"
                f"暂无法提供 {start.isoformat()} 的天气。"
            )
        else:
            result["message"] = "天气服务没有返回逐日预报，请稍后重试。"
    else:
        missing = [key for key in wanted if key not in by_date]
        if missing:
            result["message"] = f"以下日期不在实时预报范围内，已跳过：{', '.join(missing)}"

    return result


def _pretty(value: Any, suffix: str = "") -> str:
    """把值拼成「值+单位」，空值返回空串，便于后续用 join 过滤。

    参数：
        value：要展示的值。
        suffix：单位后缀（如 "°C"）。
    返回：
        拼接后的字符串；value 为 None/空串/空 dict 时返回空串。
    """
    return f"{value}{suffix}" if value not in (None, "", {}) else ""


def _day_line(day: dict[str, Any]) -> str:
    """把一天预报渲染成一行中文，缺失字段自动省略。

    参数：
        day：normalize_day 产出的逐日 dict。
    返回：
        形如「2026-12-20 周日：晴（夜间 多云），-2~8°C，湿度 40%」的单行文本。
    说明：
        温度有三种展示分支（有高有低/只有高/只有低），
        其余明细项先转成「可能为空串」再统一 join，避免出现 "， ，" 这种空档。
    """
    head = f"{day.get('fx_date') or ''} {day.get('week') or ''}".strip()
    weather = f"{day.get('text_day') or '未知'}（夜间 {day.get('text_night') or '未知'}）"

    low, high = day.get("temp_min"), day.get("temp_max")
    if low is not None and high is not None:
        temperature = f"{low}~{high}°C"
    elif high is not None:
        temperature = f"最高 {high}°C"
    elif low is not None:
        temperature = f"最低 {low}°C"
    else:
        temperature = ""

    details = [
        temperature,
        (f"湿度 {day.get('humidity')}%" if day.get("humidity") is not None else ""),
        (f"{day.get('wind_dir_day')} {day.get('wind_scale_day')} 级"
         if day.get("wind_dir_day") else ""),
        _pretty(day.get("precip"), "mm 降水"),
        _pretty(day.get("pop"), "% 降水概率"),
        ("雨天" if day.get("is_rain") else ""),
    ]
    body = "，".join([part for part in details if part])
    return f"{head}：{weather}，{body}" if body else f"{head}：{weather}"


def format_weather_text(result: dict[str, Any]) -> str:
    """把 query_weather 的结果渲染成可直接展示的中文文本。

    参数：
        result：query_weather 的返回值。
    返回：
        多行文本：实况一行 + 每天一行 + 数据来源与提示信息。
        status 非 success 时只返回 message（no_data 的说明）。
    """
    if result.get("status") != "success":
        return result.get("message") or "未获取到天气数据。"

    lines: list[str] = []
    current = result.get("current") or {}
    # 只有拿到实况天气描述才渲染实况行，否则整段都是空的单位符
    if current.get("weather") is not None:
        current_parts = [
            _pretty(current.get("weather")),
            _pretty(current.get("temperature"), "°C"),
            (f"体感 {current.get('feels_like')}°C"
             if current.get("feels_like") is not None else ""),
            _pretty(current.get("humidity"), "% 湿度"),
            (f"{current.get('wind_direction')} {current.get('wind_power')} 级"
             if current.get("wind_direction") else ""),
            (f"AQI {current.get('aqi')}"
             f"（{current.get('aqi_category') or ''}）"
             if current.get("aqi") is not None else ""),
        ]
        current_text = "，".join([part for part in current_parts if part])
        if current_text:
            lines.append(f"当前实况：{current_text}")

    lines.extend(_day_line(day) for day in result.get("data") or [])

    report_time = (result.get("source") or {}).get("report_time")
    if report_time:
        lines.append(f"数据来源：UApiPro 实时天气（{report_time}）")
    # 部分日期被跳过时，message 里有说明，必须附在最后，避免用户误以为数据缺失
    if result.get("message"):
        lines.append(result["message"])
    return "\n".join(lines)


def dumps(result: dict[str, Any]) -> str:
    """统一的 JSON 序列化，避免中文被转义成 \\uXXXX。

    参数：
        result：任意可序列化对象（通常是 query_weather 的返回值）。
    返回：
        UTF-8 友好的 JSON 字符串，便于命令行与日志直接阅读。
    """
    return json.dumps(result, ensure_ascii=False)
