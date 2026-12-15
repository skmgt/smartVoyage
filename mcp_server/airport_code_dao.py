# -*- coding: utf-8 -*-
"""
@filename:airport_code_dao.py
@author:skmgt
@time:2026-12-14

城市/机场三字码解析，数据来自同目录的 airports_code.txt（不连数据库）。

文件是 CSV，表头固定：
    city_name,city_code,airport_name,airport_code
    北京,BJS,北京首都国际机场,PEK

解析后得到三张表：
    城市名   -> 城市码（北京 -> BJS）
    机场名   -> 城市码（北京首都国际机场 -> BJS，供 depcity 用）
    机场码   -> 城市码（PEK -> BJS，用户直接传 PEK 时也能用）

在系统里的位置（上下游关系）：
    上游：mcp_ticket_server.plan_trip() 在查航班前，用它把用户口语化的地点
          （北京 / 上海虹桥 / 浦东 / PEK）统一换算成飞常准接口要求的 IATA 城市码；
          MCP 工具 reload_city_codes 则调用本模块的 reload() 热更新数据。
    下游：唯一的数据来源是同目录的 airports_code.txt（静态文件，纯本地解析）。

运行方式：
    本模块是库，不单独起服务、不监听端口、不发起网络请求。
    导入时不做任何 IO，第一次调用 resolve_city_code() 时才懒加载数据。
"""
import csv
import re
import threading
from pathlib import Path

from create_logger import logger

# 数据文件与模块放在同一目录，跟着代码走，不受工作目录影响
DATA_FILE = Path(__file__).with_name("airports_code.txt")

# CSV 必需表头
_REQUIRED_COLS = {"city_name", "city_code", "airport_name", "airport_code"}

# 仅当 txt 缺失/为空时的最小兜底，完整数据以 airports_code.txt 为准
_BUILTIN = {
    "北京": "BJS", "上海": "SHA", "广州": "CAN", "深圳": "SZX",
    "成都": "CTU", "重庆": "CKG", "杭州": "HGH", "西安": "SIA",
    "香港": "HKG", "台北": "TPE",
}

_CODES = {}           # 城市名/机场名 -> 城市码
_AIRPORT2CITY = {}    # 机场码（PEK/PVG...）-> 城市码（BJS/SHA...）
_CITY_SET = set()     # 全部城市码，用来判断入参是不是城市码
_LOCK = threading.Lock()
_LOADED = False       # 是否已加载（成功或回退都算加载过，只执行一次）
_SOURCE = "未加载"    # 数据来源，info()/reload() 会返回：txt(xx 条) / builtin


def _load_from_txt():
    """读 airports_code.txt，返回 (城市名->城市码, 机场名->城市码, 机场码->城市码)

    文件不存在、表头不符或没有有效数据时抛异常，由调用方回退内置表。
    三个返回值都只保留合法的三字母 IATA 码，脏数据整行/整字段丢弃，
    保证下游 resolve_city_code() 拿到的不会是半截文本。
    """
    if not DATA_FILE.exists():
        raise FileNotFoundError(f"找不到三字码文件: {DATA_FILE}")

    city, airport, airport2city = {}, {}, {}
    with DATA_FILE.open("r", encoding="utf-8-sig", newline="") as f:   # utf-8-sig 兼容 BOM
        reader = csv.DictReader(f)
        fields = {str(c).strip().lower() for c in (reader.fieldnames or [])}
        if not _REQUIRED_COLS <= fields:
            raise ValueError(f"表头不符合预期: {reader.fieldnames}")

        for row in reader:
            cname = (row.get("city_name") or "").strip()
            ccode = (row.get("city_code") or "").strip().upper()
            aname = (row.get("airport_name") or "").strip()
            acode = (row.get("airport_code") or "").strip().upper()
            if len(ccode) != 3 or not ccode.isalpha():
                continue                       # 城市码不合法，整行丢弃
            if cname:
                city[cname] = ccode
            if aname:
                airport[aname] = ccode
            if len(acode) == 3 and acode.isalpha():
                airport2city[acode] = ccode

    if not city:
        raise ValueError("airports_code.txt 没有可用数据")
    return city, airport, airport2city


def _strip_suffix(name: str) -> str:
    """去掉“市 / 站 / 机场”等后缀，便于“上海虹桥站”匹配到“上海虹桥”

    参数：name 为用户输入或文件里的地点名
    返回：去掉一层后缀的名称；无后缀或去完会变空串时原样返回
    注意：后缀列表按“由长到短”排列，必须先剥“国际机场”再剥“机场”，
         否则“XX国际机场”会被削成“XX国际”而匹配不上。
    """
    for suffix in ("国际机场", "机场", "火车站", "高铁站", "东站", "西站",
                   "南站", "北站", "站", "市"):
        if name.endswith(suffix) and len(name) > len(suffix):
            return name[:-len(suffix)]
    return name


def _ensure_loaded():
    """懒加载映射表：先放内置兜底，再用 txt 数据覆盖，多线程安全

    副作用：改写模块级 _CODES / _AIRPORT2CITY / _CITY_SET / _SOURCE / _LOADED。
    先用内置表打底，txt 读取失败时至少还能识别常见大城市，
    服务不会因为缺数据文件直接不可用；txt 成功则覆盖同名键，以文件为准。
    """
    global _LOADED, _SOURCE
    if _LOADED:
        return
    with _LOCK:
        if _LOADED:                    # 双重检查：并发时只有一个线程真正执行加载
            return
        # 先清空再重建，保证 reload() 之后不会残留已被删除的旧条目
        _CODES.clear()
        _CODES.update(_BUILTIN)
        _AIRPORT2CITY.clear()
        _CITY_SET.clear()
        _CITY_SET.update(_BUILTIN.values())
        try:
            city, airport, airport2city = _load_from_txt()
            _CODES.update(city)
            _CODES.update(airport)          # 机场名也能查到所属城市码
            _AIRPORT2CITY.update(airport2city)
            _CITY_SET.update(city.values())
            _SOURCE = f"txt({len(_CODES)} 条)"
        except Exception as e:
            _SOURCE = "builtin"
            logger.warning(f"读取 airports_code.txt 失败，已改用内置城市码: {e}")
        _LOADED = True


def resolve_city_code(place: str):
    """地点名 -> IATA 城市三字码；无法识别返回 None

    支持：中文城市名（北京）、机场名（北京首都国际机场）、
    机场码（PEK -> BJS）、以及城市码（BJS 原样返回）。

    参数：place 用户输入的出发地/目的地文本，允许带空白
    返回：三字母城市码字符串，或 None（调用方据此提示补充 airports_code.txt）

    匹配由严到宽分四级，越往后越容易误判，因此前面的命中就直接返回：
        1) 本身就是三字母码：城市码原样返回，机场码映射到所属城市
        2) 精确匹配城市名/机场名，再去掉“市/站/机场”后缀匹配
        3) 按名称前缀匹配（"上海虹桥" -> "上海"），长名优先
        4) 按子串匹配（"浦东" -> "上海浦东国际机场"），取最短名减少误伤
    """
    p = (place or "").strip()
    if not p:
        return None

    _ensure_loaded()

    if len(p) == 3 and p.isascii() and p.isalpha():   # 已经是三字母码（中文不算）
        code = p.upper()
        if code in _CITY_SET:              # 城市码原样返回
            return code
        return _AIRPORT2CITY.get(code, code)   # 机场码转所属城市码

    for key in (p, _strip_suffix(p)):      # 先精确匹配，再去后缀匹配
        if key in _CODES:
            return _CODES[key]

    # 仍不中时按名称前缀兜底："上海虹桥" -> "上海"，按长度倒序保证优先匹配长名
    for name in sorted(_CODES, key=len, reverse=True):
        if len(name) >= 2 and p.startswith(name):
            return _CODES[name]

    # 最后按子串兜底："浦东" -> "上海浦东国际机场"，取最短的匹配项减少误伤
    key = _strip_suffix(p)
    if len(key) >= 2:
        candidates = [name for name in _CODES if key in name]
        if candidates:
            return _CODES[min(candidates, key=len)]
    return None


def reload() -> dict:
    """重新读取 txt 文件（改完数据不用重启服务），返回加载统计

    把 _LOADED 置回 False 后重新走一遍 _ensure_loaded()，
    内部会先清空旧表再重建，因此增删改 airports_code.txt 都能立即生效。
    返回结构与 info() 相同：source / count / city_count / file。
    """
    global _LOADED
    _LOADED = False
    _ensure_loaded()
    return info()


def info() -> dict:
    """查看当前数据来源、条数与文件位置

    返回：source（txt(N 条)/builtin/未加载）、count（名称->码 的总条数）、
         city_count（去重后的城市码数量）、file（数据文件绝对路径）。
    只读，不会触发重新加载文件之外的任何动作。
    """
    _ensure_loaded()
    return {"source": _SOURCE, "count": len(_CODES),
            "city_count": len(_CITY_SET), "file": str(DATA_FILE)}
