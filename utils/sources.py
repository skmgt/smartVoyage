# -*- Coding:UTF-8 -*- #
"""
@filename:sources.py
@author:skmgt
@time:2026-12-15
@description: 四个 POI 数据源的统一读取适配

每个源的坐标系、字段名、粒度都不同，这一层只做「读明白并统一成 Candidate」，
不做任何合并决策（那属于 poi_align 的职责）。

源一览：
    seed    data/poi_seed.json          手工种子库，GCJ-02，人工核过
    a5      data/raw/china-5a-*.csv     5A 权威骨架，WGS-84
    hefeng  data/raw/hefeng-*.csv       和风景区表，WGS-84，2020 停更
    osm     data/raw/osm_pois.json      OSM 市内补盲，已转 GCJ-02

只有 5A 与和风需要做 WGS-84 → GCJ-02，种子库和 OSM 输出本身就是 GCJ-02。

输入 / 输出：
    输入：项目根目录 Path（默认由调用方传入 ROOT）。
    输出：统一的 Candidate 列表（坐标一律 GCJ-02），文件缺失时返回空列表而不是抛错。
    本层不做合并、不写文件，只做「读 → 字段映射 → 坐标统一」。

被谁调用：
    utils/poi_align.py::load_candidates 依次调用四个 load_* 汇总候选池；
    utils/poi_export.py / utils/poi_enrich.py 通过 load_candidates 间接使用。

外部数据源：
    data/poi_seed.json、data/raw/china-5a-scenic-areas.csv、
    data/raw/hefeng-poi-scenic.csv、data/raw/osm_pois.json
    均为本地已落盘文件，本模块不发起网络请求。
"""
from __future__ import annotations

import csv
import io
import json
from pathlib import Path

from .coord_transform import wgs84_to_gcj02
from .poi_align import Candidate, guess_category, infer_area, is_indoor

CITIES = ("北京", "上海", "成都")

# 优先级：数字越小越可信，决定合并后保留谁的名字与坐标
PRIORITY = {"seed": 0, "a5": 1, "hefeng": 2, "osm": 3}

# 5A 数据的 city_zh 是「北京市」，需要映射成项目内使用的短名
_CITY_ALIAS = {
    "北京市": "北京", "北京": "北京",
    "上海市": "上海", "上海": "上海",
    "成都市": "成都", "成都": "成都",
}


def _read_text(path: Path) -> str:
    """按「UTF-8 BOM → UTF-8 → GBK」的顺序解码文本，尽量不因编码失败中断整批导入。

    参数：
        path：待读取文件路径。
    返回：
        解码后的字符串。全部失败时用 UTF-8 + errors='replace' 兜底，
        宁可个别字符变成替换符，也不要让整个数据源读不进来。
    副作用：
        读取整个文件到内存；这些源文件都在 MB 级以内，可以接受。
    """
    raw = path.read_bytes()
    for encoding in ("utf-8-sig", "utf-8", "gbk"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def load_seed(root: Path) -> list[Candidate]:
    """读人工种子库 data/poi_seed.json，是全流程可信度最高的一层。

    参数：
        root：项目根目录（函数内部拼 data/poi_seed.json）。
    返回：
        Candidate 列表；文件不存在时返回空列表。
    说明：
        种子库坐标本身就是 GCJ-02 且经人工核对，因此 verified 直接沿用文件里的标记；
        文件里缺 area 时用 infer_area 按名称规则补，避免下游片区聚类丢维度。
    """
    path = root / "data" / "poi_seed.json"
    if not path.exists():
        return []
    payload = json.loads(_read_text(path))
    # 兼容两种结构：{"pois": [...]} 或直接一个数组
    records = payload.get("pois", []) if isinstance(payload, dict) else payload
    out: list[Candidate] = []
    for item in records:
        location = item.get("location") or {}
        name = item.get("name", "")
        city = item.get("city", "")
        category = item.get("category", "人文")
        out.append(Candidate(
            name=name,
            city=city,
            lat=float(location.get("lat", 0)),
            lng=float(location.get("lng", 0)),
            source="seed",
            priority=PRIORITY["seed"],
            category=category,
            area=item.get("area") or infer_area(city, name),
            tags=list(item.get("tags") or []),
            open_time=item.get("open_time", ""),
            close_time=item.get("close_time", ""),
            recommended_minutes=int(item.get("recommended_minutes") or 0),
            indoor=bool(item.get("indoor")),
            ticket_price=float(item.get("ticket_price") or 0),
            description=item.get("description", ""),
            source_ids={"seed": item.get("id", "")},
            coordinate_source="gcj02",
            verified=bool(item.get("verified")),
        ))
    return out


def load_5a(root: Path) -> list[Candidate]:
    """5A 权威骨架。列含 slug/name_zh/latitude/longitude/coordinate_source。

    参数：
        root：项目根目录。
    返回：
        Candidate 列表；文件缺失时为空。
    处理要点：
        城市名从「北京市」映射成「北京」，非三城直接丢弃；
        坐标 WGS-84 → GCJ-02 后保留 6 位小数（约 0.1m 精度，足够对齐）；
        5A 是官方评定，因此 verified 固定为 True。
    """
    path = root / "data" / "raw" / "china-5a-scenic-areas.csv"
    if not path.exists():
        return []
    out: list[Candidate] = []
    for row in csv.DictReader(io.StringIO(_read_text(path))):
        # 城市别名映射后仍不在目标三城内的，直接跳过，减少后续计算
        city = _CITY_ALIAS.get((row.get("city_zh") or "").strip())
        if city not in CITIES:
            continue
        # 坐标缺失或非法时跳过该行，而不是让整批解析失败
        try:
            lat_wgs = float(row["latitude"])
            lng_wgs = float(row["longitude"])
        except (KeyError, TypeError, ValueError):
            continue
        gcj = wgs84_to_gcj02(lat_wgs, lng_wgs)
        name = (row.get("name_zh") or "").strip()
        category = guess_category(name)
        out.append(Candidate(
            name=name,
            city=city,
            lat=round(gcj.lat, 6),
            lng=round(gcj.lng, 6),
            source="a5",
            priority=PRIORITY["a5"],
            category=category,
            area=infer_area(city, name),
            tags=["5A"],
            indoor=is_indoor(category, name),
            alias_en=(row.get("name_en") or "").strip(),
            source_ids={"a5": row.get("slug", "")},
            # OSM / wikipedia / wikidata 都是 WGS-84 体系，已统一转过
            coordinate_source=f"{(row.get('coordinate_source') or 'wgs84')}->gcj02",
            verified=True,
        ))
    return out


def load_hefeng(root: Path) -> list[Candidate]:
    """和风景区表：前两行是版权说明与表头，需要手动跳过。

    参数：
        root：项目根目录。
    返回：
        Candidate 列表；文件缺失或行数不足时返回空列表。
    说明：
        该表 2020 年后停更，时效性不如 5A，因此 priority 排在 5A 之后、verified=False。
        列名含中文与括号（如「二级行政区划(Adm2)」），必须按原样匹配。
    """
    path = root / "data" / "raw" / "hefeng-poi-scenic.csv"
    if not path.exists():
        return []
    rows = list(csv.reader(io.StringIO(_read_text(path))))
    # 第 0 行是版权说明、第 1 行才是表头，少于 3 行说明连一条数据都没有
    if len(rows) < 3:
        return []
    header = rows[1]
    out: list[Candidate] = []
    for raw_row in rows[2:]:
        # 列数不足的行是解析错位的脏数据，跳过而不是用空值补齐
        if len(raw_row) < len(header):
            continue
        row = dict(zip(header, raw_row))
        city = _CITY_ALIAS.get((row.get("二级行政区划(Adm2)") or "").strip())
        if city not in CITIES:
            continue
        # 只收中国境内记录，避免同名海外景区混入
        if (row.get("Country_code") or "").strip().upper() != "CN":
            continue
        try:
            lat_wgs = float(row["POI_Latitude"])
            lng_wgs = float(row["POI_Longitude"])
        except (KeyError, TypeError, ValueError):
            continue
        # 和风表里有 (0,0) 的空值行
        if lat_wgs == 0 or lng_wgs == 0:
            continue
        gcj = wgs84_to_gcj02(lat_wgs, lng_wgs)
        name = (row.get("景区名称") or "").strip()
        category = guess_category(name)
        out.append(Candidate(
            name=name,
            city=city,
            lat=round(gcj.lat, 6),
            lng=round(gcj.lng, 6),
            source="hefeng",
            priority=PRIORITY["hefeng"],
            category=category,
            area=infer_area(city, name),
            tags=["景区"],
            indoor=is_indoor(category, name),
            alias_en=(row.get("POI_Name_EN") or "").strip(),
            source_ids={"hefeng": row.get("POI_ID", "")},
            coordinate_source="wgs84->gcj02",
            verified=False,
        ))
    return out


def load_osm(root: Path) -> list[Candidate]:
    """OSM 市内补盲数据，已由 utils.osm_poi 转成 GCJ-02。

    参数：
        root：项目根目录。
    返回：
        Candidate 列表；文件缺失时为空。
    说明：
        上游只保证 lat_gcj/lng_gcj 存在，本函数不再做坐标换算；
        类别优先用 osm_poi 阶段判定的 category，缺失时按名称 + osm_kind 再猜一次。
    """
    path = root / "data" / "raw" / "osm_pois.json"
    if not path.exists():
        return []
    payload = json.loads(_read_text(path))
    # 与种子库同样兼容 {"pois": [...]} 与裸数组两种结构
    records = payload.get("pois", []) if isinstance(payload, dict) else payload
    out: list[Candidate] = []
    for item in records:
        city = item.get("city", "")
        if city not in CITIES:
            continue
        name = (item.get("name") or "").strip()
        category = item.get("category") or guess_category(name, item.get("osm_kind", ""))
        out.append(Candidate(
            name=name,
            city=city,
            lat=float(item.get("lat_gcj", 0)),
            lng=float(item.get("lng_gcj", 0)),
            source="osm",
            priority=PRIORITY["osm"],
            category=category,
            area=infer_area(city, name),
            tags=[t for t in (item.get("tags") or []) if t],
            indoor=is_indoor(category, name),
            alias_en=(item.get("name_en") or "").strip(),
            source_ids={"osm": item.get("osm_id", "")},
            coordinate_source="wgs84->gcj02",
            verified=False,
        ))
    return out
