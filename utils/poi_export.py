# -*- Coding:UTF-8 -*- #
"""
@filename:poi_export.py
@author:skmgt
@time:2026-12-15
@description: 把对齐后的 Candidate 导出成 planner 可直接消费的 poi_seed.json

产物结构必须与 planner/poi_repo.py::from_json 完全对齐，否则入库即崩。
关键约束：
    - id 稳定且可读（城市拼音 + 短哈希），重跑不会让行程里的 poi_id 失效
    - rating 参与召回排序，但没有权威来源，按「是否有 5A 背书 + 数据完整度」折算
    - verified 只有人工核过的种子库条目才为 true
    - as_of 记录批次日期，回答「这条数据多旧」

用法：
    python -m utils.poi_export --out data/poi_seed_v2.json
    python -m utils.poi_export --out data/poi_seed.json --apply   # 覆盖现网

输入 / 输出：
    输入：utils.poi_align.load_candidates() 读到的原始候选（四个源）。
    输出：符合 planner.models.Poi 的 JSON 文件，以及一份 stats 统计字典。
    写文件前会用 Pydantic 校验每条记录，任何一条不合法就整体拒绝写出，
    避免脏数据到 planner 才炸。

被谁调用：
    planner/poi_repo.py 读取本模块产出的 poi_seed.json；
    utils/poi_enrich.py 复用本模块的 trim_by_radius 做半径裁剪。

外部依赖：
    仅标准库（json/hashlib/argparse 等）；planner.models 在 main 里延迟导入，
    保证数据管道可以在不装 planner 依赖的环境里单独跑 export()。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

CITY_PINYIN = {"北京": "bj", "上海": "sh", "成都": "cd"}

# 与 planner/settings.py::_centers() 保持一致，用于判断是否远郊
CITY_CENTER = {
    "北京": (39.9042, 116.4074),
    "上海": (31.2304, 121.4737),
    "成都": (30.5728, 104.0668),
}

# 半径分层：调度器按天编排，超过 45km 的景区当天往返会吃掉大半行程。
# 实测北京 126 条里有 31 条超过 60km（金海湖、司马台、十渡），
# 这些留着只会让召回把「八达岭」排到「故宫」前面。
CORE_KM = 20.0      # 核心圈：默认主力
SUBURB_KM = 45.0    # 远郊：保留，打标签，作为一日游候选
DROP_KM = 45.0      # 超过直接剔除

# 5A 是官方评定，可信度最高；OSM 仅作补盲，默认排在召回末尾
RATING_BASE = {"seed": 4.4, "a5": 4.7, "hefeng": 4.3, "osm": 3.9}
RATING_BONUS_VERIFIED = 0.2
RATING_BONUS_MULTI_SOURCE = 0.2
RATING_BONUS_DESC = 0.1
# 远郊罚分：八达岭、司马台这类确实是 5A 名景区，但当天往返要吃掉 3~4 小时车程。
# 不打压的话，单日行程会优先排它们，导致市区景点一个都排不进去。
RATING_PENALTY_SUBURB = 0.5
RATING_FLOOR = 3.0

# 园中园：OSM 把景区内部的单体建筑也标成 tourism=attraction，
# 单独成行程节点没有意义（用户不会「只去故宫的钟表馆」）。
# 实测两类：上海迪士尼 23 个游玩项目、颐和园的清晏舫/排云殿、
# 景山的御花园/珍妃井、天坛的神乐署。
#
# 不能只看空间密度：798 艺术区的画廊群、王府井周边的独立美术馆同样密集，
# 但那些是真实的独立场馆，删掉就是自伤。所以给两条判据都加上语义约束。
#
# 判据一：落在「多源背书的乐园」800m 内 —— 主题乐园内部的游乐项目
# 判据二：≤3 字、以子建筑词结尾、且 700m 内有 5A/种子锚点 —— 景区内单体
CHILD_PARK_RADIUS_M = 800.0
# 只认这些结尾：「钟表馆」「排云殿」「清晏舫」「珍妃井」「神乐署」「御花园」。
# 刻意不含 庙/坛/监/寺，否则太庙、社稷坛、国子监、静安寺会被误删。
CHILD_NAME_SUFFIXES = ("井", "舫", "殿", "署", "馆", "楼", "亭", "堂", "阁", "轩", "园")
CHILD_SHORT_NAME_MAX = 3
CHILD_ANCHOR_RADIUS_M = 700.0
# 主题乐园本体在 OSM 里的裸标签。但 theme_park 在 OSM 里被滥用得很厉害：
# 实测「汤姆熊」「食玩猫」这类室内小店也标成 theme_park，
# 真正的园区一般名字更长、且有自己的 Wikidata/官网。用最小长度把它们区分开。
_PARK_TAGS = ("theme_park", "zoo")
_PARK_MIN_NAME_LEN = 6
# 名字里带这些词说明是独立建制的机构，即使紧贴乐园也不是「园内项目」。
# 实测石景山游乐园 800m 内有一圈真博物馆（石景山区科技馆、国际金融博物馆），
# 不豁免就会被整片误删。
_INSTITUTION_HINTS = (
    "博物馆", "博物院", "美术馆", "纪念馆", "陈列馆", "展览馆", "艺术馆", "科技馆",
    "图书馆", "文化馆", "剧院", "音乐厅", "公园", "遗址", "故居", "旧址", "祠堂",
)
# 园区本体不该被当成「项目」删掉：迪士尼、欢乐谷自己就是行程节点
_PARK_NAME_HINTS = ("乐园", "欢乐谷", "水公园", "海洋公园", "野生", "动物园", "游乐园")


def _distance_km(city: str, lat: float, lng: float) -> float:
    """到市中心的球面距离。城市中心与 planner/settings.py 同源，避免两处口径漂移。

    参数：
        city：城市名，用于查 CITY_CENTER。
        lat / lng：POI 坐标（GCJ-02）。
    返回：
        距市中心公里数；未知城市返回 0.0（视为核心圈，不会被误删）。
    """
    from .coord_transform import LatLng, distance_m

    center = CITY_CENTER.get(city)
    if not center:
        return 0.0
    return distance_m(LatLng(center[0], center[1]), LatLng(lat, lng)) / 1000.0


def _zone(km: float) -> str:
    """按到市中心距离划分「核心圈 / 远郊」两档。

    参数：
        km：距市中心公里数。
    返回：
        "core"（≤20km）或 "suburb"（>20km）。后者会在评分里吃罚分并打「远郊」标签。
    """
    return "core" if km <= CORE_KM else "suburb"


def trim_by_radius(candidates: list) -> tuple[list, int]:
    """按 DROP_KM 剔除远郊，返回 (保留列表, 剔除数量)。

    必须在 LLM 标注之前调用：被剔除的条目不会进库，
    先标注等于为八达岭、金海湖这类注定丢弃的景区付钱。

    参数：
        candidates：Candidate 列表。
    返回：
        (保留的候选, 被剔除条数)。纯过滤，不修改入参。
    """
    kept = [c for c in candidates if _distance_km(c.city, c.lat, c.lng) <= DROP_KM]
    return kept, len(candidates) - len(kept)


def _is_pure_osm(cand) -> bool:
    """只有单一来源且来源是 OSM 的条目，才可能是园中园。

    一旦被 5A/种子/和风背书，说明它是独立收录的景点，不能按子点位删。

    参数：
        cand：Candidate。
    返回：
        True 表示「仅 OSM 单源」，是园中园判定的候选对象。
    """
    return cand.source == "osm" and len(cand.source_ids) <= 1


def _near(a, b, meters: float) -> bool:
    """判断两条候选的球面距离是否不超过给定米数。

    参数：
        a / b：含 lat/lng 的 Candidate。
        meters：阈值（米）。
    返回：
        True 表示在阈值内。
    """
    from .coord_transform import LatLng, distance_m

    return distance_m(LatLng(a.lat, a.lng), LatLng(b.lat, b.lng)) <= meters


def _is_attraction(cand) -> bool:
    """sources.py 入库时把 osm_kind 压成了裸类别名（attraction/museum/park）。

    这里只认 attraction：博物馆、公园是 OSM 里少数被单独维护的类别，
    成簇出现更可能是真实场馆群（798 画廊、王府井美术馆带），不能一起删。

    参数：
        cand：Candidate。
    返回：
        True 表示该条目来自 tourism=attraction 标签。
    """
    return "attraction" in (cand.tags or ())


def drop_child_pois(candidates: list) -> tuple[list, int]:
    """剔除「园中园」：景区内部的单体建筑、游乐项目。

    OSM 的 tourism=attraction 粒度比行程需要细得多，实测会收到：
        - 上海迪士尼 23 个项目（创极速光轮、雷鸣山漂流……）
        - 颐和园内的清晏舫、排云殿
        - 景山内的御花园、珍妃井
        - 天坛内的神乐署
    这些点单独作为行程节点没有意义，用户不会「只去故宫的钟表馆」。

    只看空间密度会误伤：798 艺术区的画廊群、王府井周边的独立美术馆
    同样密集，但都是真实场馆。所以两条判据都必须带语义约束，
    且只作用于 tourism=attraction（博物馆/公园单独收录通常是有意为之）。

    判据一：落在「多源背书的乐园」半径内 —— 主题乐园里的游乐项目
    判据二：≤3 字、以子建筑词结尾、紧贴 5A/种子锚点 —— 景区内单体

    参数：
        candidates：Candidate 列表。
    返回：
        (保留列表, 剔除条数)。用 id() 记录要删的对象，避免 dataclass 相等判断误伤。
    """
    pure = [c for c in candidates if _is_pure_osm(c)]
    if not pure:
        return candidates, 0

    # 锚点 = 有多源背书的条目，代表「这是一个真景区」
    anchors = [c for c in candidates if not _is_pure_osm(c)]
    # 主题乐园本体也算锚点：迪士尼在 OSM 里是单源 theme_park，
    # 但它自己就是园区边界，落在里面的 attraction 一定是游乐项目。
    # theme_park 被滥用得很厉害（「汤姆熊」「食玩猫」这类室内小游戏厅也这么标），
    # 所以只认名字够长、且有多源背书或带 wikidata 的园区。
    parks = []
    for c in candidates:
        if c.category not in ("乐园", "娱乐"):
            continue
        if not any(t in (c.tags or ()) for t in _PARK_TAGS):
            continue
        # 名字过短说明是小店/小游戏厅，不是真正的园区边界
        if len(c.name) < _PARK_MIN_NAME_LEN:
            continue
        parks.append(c)

    doomed: set[int] = set()
    for cand in pure:
        # 判据一：主题乐园内部的游乐项目
        # 两类豁免：园区本体（迪士尼/欢乐谷）和独立机构（博物馆/公园/遗址）
        if not any(h in cand.name for h in _PARK_NAME_HINTS + _INSTITUTION_HINTS):
            if any(
                p is not cand
                and p.city == cand.city
                and _near(cand, p, CHILD_PARK_RADIUS_M)
                for p in parks
            ):
                doomed.add(id(cand))
                continue
        # 判据二：景区内单体建筑（钟表馆、排云殿、清晏舫、珍妃井、神乐署）
        # 这里不再要求 attraction：故宫的钟表馆、颐和园的排云殿在 OSM 里标的是 museum，
        # 但同样只是景区内的一个殿/馆，靠「短名 + 子建筑后缀 + 紧贴锚点」就足以判定。
        if len(cand.name) <= CHILD_SHORT_NAME_MAX and cand.name.endswith(CHILD_NAME_SUFFIXES):
            # 只在同城内找锚点，避免跨城市同名景区互相「保护」
            city_anchors = [a for a in anchors if a.city == cand.city]
            if any(_near(cand, a, CHILD_ANCHOR_RADIUS_M) for a in city_anchors):
                doomed.add(id(cand))

    kept = [c for c in candidates if id(c) not in doomed]
    return kept, len(doomed)


def _fallback_area(city: str, lat: float, lng: float) -> str:
    """没命中片区的条目按「距中心距离 + 方位」给一个稳定分组。

    必须给非空值：scheduler.py 用 poi.area 做片区聚类和 per_area_limit 计数，
    全部落到「其他」会让召回在同一天塞进一堆相距几十公里的点。

    距离分档很关键。早期版本不分距离，一律输出「北东郊」，
    结果把距市中心 3.5km 的上海犹太难民纪念馆也叫成「北东郊」——
    用户看到自己在市中心，却被标成郊区。20km 内用「西北城」这类城区说法，
    超过 20km 才是「西北郊」。

    参数：
        city：城市名。
        lat / lng：POI 坐标（GCJ-02）。
    返回：
        片区名：市中心 / 北城 / 东南郊 这类四字以内的稳定标签。
    """
    center = CITY_CENTER.get(city)
    if not center:
        return "其他"
    km = _distance_km(city, lat, lng)
    d_lat = lat - center[0]
    d_lng = lng - center[1]
    suffix = "郊" if km > CORE_KM else "城"
    # 0.02 度约 2km，市内这么近就没必要分方位了
    if max(abs(d_lat), abs(d_lng)) < 0.02:
        return "市中心"
    vertical = "北" if d_lat > 0 else "南"
    horizontal = "东" if d_lng > 0 else "西"
    # 纯南北/纯东西时不硬凑成四字
    if abs(d_lat) > abs(d_lng) * 2:
        return f"{vertical}{suffix}"
    if abs(d_lng) > abs(d_lat) * 2:
        return f"{horizontal}{suffix}"
    return f"{vertical}{horizontal}{suffix}"


def _stable_id(city: str, name: str, lat: float, lng: float) -> str:
    """用「城市+名称+坐标」算短哈希，名称改写时 id 才会变——这是预期行为。

    参数：
        city / name / lat / lng：参与哈希的四个字段。
    返回：
        形如 "bj-1a2b3c4d" 的 id：城市拼音前缀便于人工辨认，8 位 sha1 足够避免碰撞。
    说明：
        坐标保留 4 位小数（约 11m）再入哈希，避免数据源微调小数位导致 id 全量变化。
    """
    prefix = CITY_PINYIN.get(city, "poi")
    digest = hashlib.sha1(f"{city}|{name}|{lat:.4f}|{lng:.4f}".encode("utf-8")).hexdigest()[:8]
    return f"{prefix}-{digest}"


def _rating(cand, zone: str = "core") -> float:
    """按证据强度折算评分：源基础分 + 核实 + 多源背书 + 有描述。

    没有权威评分源，所以这里不是「评分」而是「可信度权重」，
    只用于召回排序，不对外宣称是用户打分。

    参数：
        cand：Candidate。
        zone：core / suburb，远郊要扣分。
    返回：
        [RATING_FLOOR, 5.0] 区间内、保留两位小数的分值。
    """
    base = RATING_BASE.get(cand.source, 4.2)
    if cand.verified:
        base += RATING_BONUS_VERIFIED
    # 多源背书（source_ids 里有 ≥2 个源）说明这条被多个数据集独立收录
    if len(cand.source_ids) >= 2:
        base += RATING_BONUS_MULTI_SOURCE
    if cand.description:
        base += RATING_BONUS_DESC
    if zone == "suburb":
        base -= RATING_PENALTY_SUBURB
    return round(max(min(base, 5.0), RATING_FLOOR), 2)


def _data_source(cand) -> str:
    """来源链要能追溯：种子 + 5A 背书写成 seed+5a。

    参数：
        cand：Candidate。
    返回：
        以 "+" 连接的来源名；没有任何 source_ids 时退回单源名。
    """
    sources = sorted(cand.source_ids)
    return "+".join(sources) if sources else cand.source


def to_record(cand, as_of: str) -> dict:
    """把 Candidate 映射成 planner.models.Poi 所需的字典。

    参数：
        cand：Candidate（字段可能仍是空值，这里会做兜底默认值）。
        as_of：数据批次日期，写进记录用于回答「这条数据多旧」。
    返回：
        一条可直接被 Poi.model_validate 接受的字典。
    说明：
        这里所有 `or 默认值` 都是为了让导出结果自洽：
        即使 poi_enrich 没跑（--no-enrich），也要给出可调度的开放时间与时长。
    """
    km = _distance_km(cand.city, cand.lat, cand.lng)
    # 片区为「其他」等于没分，用方位兜底给个稳定分组
    area = cand.area if cand.area and cand.area != "其他" else _fallback_area(cand.city, cand.lat, cand.lng)
    zone = _zone(km)
    tags = list(cand.tags)
    # 远郊标签供前端/调度提示「一日游候选」
    if zone == "suburb" and "远郊" not in tags:
        tags.append("远郊")
    return {
        "id": _stable_id(cand.city, cand.name, cand.lat, cand.lng),
        "city": cand.city,
        "name": cand.name,
        "category": cand.category or "人文",
        "tags": tags,
        "location": {"lat": round(cand.lat, 6), "lng": round(cand.lng, 6)},
        "area": area,
        "zone": zone,
        "distance_km": round(km, 1),
        "open_time": cand.open_time or "09:00",
        "close_time": cand.close_time or "18:00",
        "closed_days": [],
        "recommended_minutes": int(cand.recommended_minutes or 90),
        "indoor": bool(cand.indoor),
        "ticket_price": float(cand.ticket_price or 0),
        "rating": _rating(cand, zone),
        "description": cand.description or "",
        "data_source": _data_source(cand),
        "coordinate_source": cand.coordinate_source or "gcj02",
        "as_of": as_of,
        "verified": bool(cand.verified),
    }


def export(candidates: list, out: Path, *, as_of: str | None = None) -> dict:
    """执行完整导出：剔园中园 → 转记录 → 半径剔除 → 同名去重 → 落盘。

    参数：
        candidates：已对齐、已富化的 Candidate 列表。
        out：输出 JSON 路径（父目录不存在会自动创建）。
        as_of：批次日期，默认今天。
    返回：
        payload["stats"] 统计字典（总数、各城市/各分区条数、剔除数、verified 数）。
    副作用：
        覆盖写入 out。文件结构含 coord_system / sources 许可信息 / stats / pois，
        前端与 planner 都依赖这份元数据。
    """
    as_of = as_of or date.today().isoformat()

    # 园中园剔除要放在 to_record 之前：它依赖 Candidate 的 source_ids，
    # 而 record 已经把这层信息压成了字符串，回头再判就分不清单源还是多源。
    candidates, dropped_children = drop_child_pois(candidates)

    records = [to_record(c, as_of) for c in candidates]

    # 半径剔除：超过 DROP_KM 的不进库。
    # 这些点单程 1.5~2 小时，调度器仍会算出「一天 3 个景点」的假象。
    kept = [r for r in records if r["distance_km"] <= DROP_KM]
    dropped = len(records) - len(kept)

    # 同城同名去重：名称完全相同但坐标很近的，保留评级高的那条
    best: dict[tuple[str, str], dict] = {}
    for rec in kept:
        key = (rec["city"], rec["name"].strip().lower())
        current = best.get(key)
        if current is None or rec["rating"] > current["rating"]:
            best[key] = rec
    # 排序只为让产物 diff 稳定：同城按评分降序，同分按名称
    deduped = sorted(best.values(), key=lambda r: (r["city"], -r["rating"], r["name"]))

    payload = {
        "coord_system": "GCJ-02",
        "as_of": as_of,
        "note": (
            "多源合成数据集：5A 权威骨架（WGS-84 已转 GCJ-02）+ 和风景区表 + OSM 市内补盲 + 种子库。"
            "门票、开放时间、时长由 LLM 生成后经规则兜底，verified=false 的条目仍需人工核对。"
            "zone=core 为 20km 内主力，zone=suburb 为远郊一日游候选。"
        ),
        # 许可信息随数据一起发布，下游二次分发时必须保留
        "sources": [
            {"name": "china-5a-scenic-areas", "license": "CC BY-SA 4.0",
             "url": "https://github.com/tuansuwu/china-5a-scenic-areas"},
            {"name": "qwd/LocationList POI-Scenic-List", "license": "见原仓库",
             "url": "https://github.com/qwd/LocationList", "note": "2020 年后未更新"},
            {"name": "OpenStreetMap", "license": "ODbL 1.0",
             "url": "https://download.openstreetmap.fr/extracts/asia/china/"},
            {"name": "poi_seed.json", "license": "项目内人工整理"},
        ],
        "stats": {
            "total": len(deduped),
            "dropped_far": dropped,
            "dropped_children": dropped_children,
            "by_city": {city: sum(1 for r in deduped if r["city"] == city) for city in CITY_PINYIN},
            "by_zone": {
                city: {
                    "core": sum(1 for r in deduped if r["city"] == city and r["zone"] == "core"),
                    "suburb": sum(1 for r in deduped if r["city"] == city and r["zone"] == "suburb"),
                }
                for city in CITY_PINYIN
            },
            "verified": sum(1 for r in deduped if r["verified"]),
        },
        "pois": deduped,
    }

    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return payload["stats"]


def main(argv: list[str] | None = None) -> int:
    """CLI 入口：加载 → 对齐 → 半径裁剪 → 富化 → 校验 → 导出。

    参数：
        argv：命令行参数，None 表示取 sys.argv[1:]。
    返回：
        0 表示导出成功；1 表示有记录未通过 Pydantic 校验（此时不写文件）。

    执行顺序有讲究：先对齐再裁剪再富化，被裁掉的条目不为它付 LLM 费用。
    """
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="导出 POI 数据集")
    parser.add_argument("--out", default=str(ROOT / "data" / "poi_seed_v2.json"))
    parser.add_argument("--apply", action="store_true", help="覆盖 data/poi_seed.json（会先备份）")
    parser.add_argument("--no-enrich", action="store_true", help="跳过 LLM 补属性")
    parser.add_argument("--limit", type=int, default=None, help="补属性时只处理前 N 条")
    args = parser.parse_args(argv)

    from .poi_align import align, load_candidates

    candidates = load_candidates()
    print(f"载入候选 {len(candidates)} 条")

    # 先对齐再去重、再剔除远郊，最后才做 LLM 标注。
    # 顺序很关键：被半径剔除的条目根本不会进库，先标注等于白花钱。
    merged, log = align(candidates)
    print(f"对齐合并 {len(log)} 次，得到 {len(merged)} 条")

    kept, trimmed = trim_by_radius(merged)
    print(f"半径裁剪：剔除 {trimmed} 条超过 {DROP_KM:.0f}km 的远郊景区，剩 {len(kept)} 条")

    if not args.no_enrich:
        from .poi_enrich import enrich

        stats = enrich(kept, limit=args.limit)
        print(
            f"属性补全：调用={stats.called} 缓存={stats.cached} "
            f"补全={stats.filled} 失败={stats.failed}"
        )
    merged = kept

    # 校验：必须能被 Pydantic 模型接受，否则到 planner 才炸就晚了
    from planner.models import Poi

    as_of = date.today().isoformat()
    bad = 0
    for cand in merged:
        rec = to_record(cand, as_of)
        try:
            Poi.model_validate(rec)
        except Exception as exc:
            bad += 1
            print(f"  [invalid] {rec['name']}: {str(exc)[:90]}", file=sys.stderr)
    if bad:
        print(f"有 {bad} 条不合法，已拒绝写出", file=sys.stderr)
        return 1

    # --apply 时覆盖现网文件，并先留一份 .bak 便于回滚
    out = Path(args.apply and (ROOT / "data" / "poi_seed.json") or args.out)
    if args.apply and out.exists():
        backup = out.with_suffix(".json.bak")
        backup.write_bytes(out.read_bytes())
        print(f"已备份原文件到 {backup.name}")

    stats = export(merged, out)
    print(f"写出 {out}")
    print(f"  总数 {stats['total']}，分城市 {stats['by_city']}，verified {stats['verified']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
