# -*- Coding:UTF-8 -*- #
"""
@filename:osm_poi.py
@author:skmgt
@time:2026-12-15
@description: 从 OSM 省级 pbf 提取市内中小 POI

为什么需要这一层：
    5A 名单与和风景区表都是「景区级」数据，北京 10 条、上海 7 条、成都 3 条，
    且大量位于远郊（八达岭、青城山、天台山）。做「成都市 4 天」行程时，
    真正需要的是博物馆、公园、寺观、街区这类中小 POI——只能从 OSM 取。

    Overpass 公共实例在本机不可达（全部超时或 406/5xx），因此改为
    下载 osm.fr 省级 extract 后用 pyosmium 本地流式过滤，结果落盘复用。

坐标说明：
    OSM 原始坐标为 WGS-84，输出前统一转 GCJ-02，与 planner/poi_seed.json 同源。

用法：
    python -m utils.osm_poi --region beijing
    python -m utils.osm_poi --region all --out data/raw/osm_pois.json

输入 / 输出：
    输入：data/raw/osm/{region}-latest.osm.pbf（osm.fr 省级 extract，需自行下载）。
    输出：data/raw/osm_pois.json，按城市覆盖写回，字段见 OsmPoi。
    坐标同时保留 WGS-84 与 GCJ-02 两份，便于以后换坐标系重算而不用重跑 pbf。

被谁调用：
    utils/sources.py::load_osm 读取本模块产出的 JSON 作为 OSM 补盲源；
    也可直接以 `python -m utils.osm_poi` 运行（本文件含 CLI 入口）。

外部依赖：
    pyosmium（osmium）用于流式解析 pbf，属于可选依赖——
    只在真正解析时需要，因此放在 extract() 内部导入，
    让不跑 OSM 管道的环境（例如只跑 planner）不必安装。
"""
from __future__ import annotations

import argparse
import json
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path
import re

from .coord_transform import LatLng, wgs84_to_gcj02

ROOT = Path(__file__).resolve().parent.parent
RAW_DIR = ROOT / "data" / "raw" / "osm"
OUT_PATH = ROOT / "data" / "raw" / "osm_pois.json"

# 省级 extract 与城市名的对应关系（osm.fr 的 extract 命名）
REGIONS = {
    "beijing": "北京",
    "shanghai": "上海",
    "sichuan": "成都",   # 成都只用省内切片，后续按城市包围盒过滤
}

# 只保留能进行程的类别，避免把「景区内小店」「路边雕塑」全拉进来
TOURISM_KEEP = {
    "museum": "博物馆",
    "gallery": "美术馆",
    "attraction": "景点",
    "zoo": "动物园",
    "theme_park": "乐园",
    "viewpoint": "观景台",
    "artwork": None,      # 不收：数量大且无游览价值
}
LEISURE_KEEP = {
    "park": "公园",
    "garden": "园林",
}

# ---- 入库门槛：OSM 覆盖率不均，不设门槛会灌进大量无名小绿地 ----
# 实测北京 1582 条里，932 条是公园，其中大半是「小区绿化带」级别。
# 判据（任一满足）：
#   1. 有 wikidata：说明该实体在维基有条目，客观上是知名地点
#   2. 有 website：说明有对外服务页面，通常是正规场馆
#   3. 强类别 + 名称像正经场馆（博物馆/美术馆/动物园/乐园）
STRONG_CATEGORIES = {"博物馆", "美术馆", "动物园", "乐园"}
# 这些词出现在名称里基本是景区内部展陈或临时空间，不适合独立成节点
_WEAK_NAME_HINTS = ("光影", "壁画", "艺术空间", "Gallery", "临时", "展销")
# 商业模式名称：OSM 里有个体户把自己标成 museum/theme_park 蹭流量。
# 这类名字在第一段出现基本可判为非公共文化设施。
_COMMERCIAL_HINTS = (
    "店", "茶", "茗", "咖啡", "餐饮", "餐厅", "火锅", "烧烤", "超市", "商城",
    "编程", "培训", "教育", "咨询", "地产", "置业", "物业", "健身", "美容",
    "美发", "诊所", "医院", "药房", "银行", "证券", "保险", "酒店", "宾馆",
    "民宿", "俱乐部", "会所",
)
MIN_STRONG_NAME_LEN = 3
# 判断名称是否含中文（含扩展区），用于剔除纯外文的展览/展厅名
_CJK = re.compile(r"[\u4e00-\u9fff\u3400-\u4dbf]")
# 官方场馆常以这些前缀开头，公共属性明确，不需要再靠商业词判据
_NAME_OFFICIAL_PREFIX = re.compile(r"^(中国|国家|中央|北京|上海|成都|首都|四川|故宫|清华|北大)")
# 明确要排除的标签值，它们通常是景区内部设施而非独立景点
TAG_DROP_VALUES = {"information", "artwork", "picnic_site", "fitness_station", "playground"}

# 名称黑名单：OSM 里存在大量「地块绿化用地」「2号观景平台」这类规划编号，
# 它们不是可游览的 POI。用正则剔除，比事后人工筛划算。
_NAME_REJECT = re.compile(
    r"地块|绿化用地|绿地$|^\d+号|^\d+[·\-]|^\d+$|^[一二三四五六七八九十百]+号$|"
    r"停车场|管理处|服务中心|"
    r"公厕|卫生间|垃圾|公交|地铁|出入口|营地$|施工|待建|预留|"
    r"广场$|院老民居|^[A-Za-z0-9\s]+$"
)
# 设施类与纯英语名几乎都是无效条目（球场、健身区、Community Exercise Area）
_NAME_REJECT_SUBSTR = (
    "健身", "球场", "操场", "训练场", "停车场", "社区", "小区", "家属院",
    "Exercise", "Playground", "Sports", "Machines", "Area",
)
# 名称过于通用的，即使有名字也不适合作为行程节点
_NAME_BLACKLIST = {
    "景观", "小花园", "小广场", "街心花园", "口袋公园", "绿地", "广场", "草坪",
    # 纯设施名：OSM 里大量未命名/沿用类型名的节点，导入后行程里只会显示「美术馆」
    "美术馆", "图书馆", "博物馆", "展览馆", "电影院", "剧场", "公园", "花园",
    "校史馆", "校史博物馆", "陈列馆", "规划馆", "展览中心", "会议中心",
    "北院", "南院", "东院", "西院", "校友之家", "绘画室", "书法室", "茶社",
    "过山车", "摩天轮", "动物园", "植物园", "标本馆", "档案馆",
}
# 单字名几乎都是无效条目
MIN_NAME_LEN = 2

# 城市包围盒（lat_min, lat_max, lng_min, lng_max），WGS-84，用于裁掉远郊
CITY_BBOX = {
    "北京": (39.75, 40.15, 116.10, 116.70),
    "上海": (30.95, 31.45, 121.20, 121.75),
    "成都": (30.45, 30.90, 103.85, 104.30),
}


@dataclass
class OsmPoi:
    """单条 OSM POI 的落盘结构。

    字段与 data/raw/osm_pois.json 的数组元素一一对应；
    osm_id 形如 "node/123456"，保留类型前缀是为了能和 OSM 原始数据对回去。
    """

    osm_id: str
    name: str
    name_en: str
    city: str
    category: str
    osm_kind: str
    lat_gcj: float
    lng_gcj: float
    lat_wgs: float
    lng_wgs: float
    website: str = ""
    wikidata: str = ""
    tags: list[str] = field(default_factory=list)


def _is_in_box(lat: float, lng: float, box: tuple[float, float, float, float]) -> bool:
    """判断坐标是否落在城市包围盒内（闭区间）。

    参数：
        lat / lng：待判断坐标（WGS-84，与 CITY_BBOX 同坐标系）。
        box：(lat_min, lat_max, lng_min, lng_max)。
    返回：
        True 表示在框内。省级 extract 里包含大量远郊与邻市数据，靠这一步裁掉。
    """
    lat_min, lat_max, lng_min, lng_max = box
    return lat_min <= lat <= lat_max and lng_min <= lng <= lng_max


def _classify(tags: dict) -> tuple[str, str] | None:
    """返回 (category, osm_kind)；不想要的类型返回 None。

    参数：
        tags：OSM 元素的标签字典（tag.k -> tag.v）。
    返回：
        (中文类别, 原始标签串如 "tourism=museum")；tourism 优先于 leisure，
        因为一个元素可能同时带 tourism=attraction 与 leisure=park，
        此时按旅游属性归类更贴近行程语义。
    """
    for key, mapping in (("tourism", TOURISM_KEEP), ("leisure", LEISURE_KEEP)):
        value = tags.get(key)
        if value and value in mapping:
            label = mapping[value]
            # 映射值为 None 表示显式不收（如 artwork：量大且无游览价值）
            if label is None:
                return None
            return label, f"{key}={value}"
    return None


def _pick_name(tags: dict) -> tuple[str, str]:
    """优先中文名，回落到通用 name；同时保留英文名便于跨源匹配。

    OSM 里存在「全国农业展览馆;中国农业博物馆」这类并列名，
    直接入库会让行程节点出现分号，且跨源匹配对不上。取第一个即可。

    参数：
        tags：OSM 标签字典。
    返回：
        (中文名, 英文名)，均已 strip。中文名可能为空，由调用方判断丢弃。
    """
    name_zh = tags.get("name:zh") or tags.get("name") or ""
    name_en = tags.get("name:en") or ""
    # 并列名只取第一段，避免 ";" 进入下游的名称匹配与展示
    for sep in (";", "；"):
        if sep in name_zh:
            name_zh = name_zh.split(sep)[0]
    # 纯英文名时顺手把它当英文名，方便跨源按英文名对齐
    if not name_en and name_zh and name_zh.isascii():
        name_en = name_zh
    return name_zh.strip(), name_en.strip()


def _dedupe_key(name: str, lat: float, lng: float) -> str:
    """同一公园在 OSM 里常被拆成多个 way（分段边界），用 ~1km 网格收敛。

    只按名称去重会误伤「牡丹园」这类同名但确实不同的绿地，
    所以名称 + 粗网格一起作为 key。

    参数：
        name / lat / lng：候选名称与坐标。
    返回：
        去重 key 字符串。坐标保留 2 位小数，即约 1.1km 的格子。
    """
    return f"{name.lower()}|{round(lat, 2)}|{round(lng, 2)}"


def _is_valid_name(name: str) -> bool:
    """剔除规划编号、设施名、过于通用的名称。

    实测北京 1762 条里有近千条是「056地块绿化用地」「3号观景平台」，
    这类条目塞进行程只会让用户看到一串代码。

    参数：
        name：待校验名称。
    返回：
        True 表示名称可用作行程节点。
    """
    if len(name) < MIN_NAME_LEN:
        return False
    if name in _NAME_BLACKLIST:
        return False
    if _NAME_REJECT.search(name):
        return False
    if any(token in name for token in _NAME_REJECT_SUBSTR):
        return False
    return True


def _meets_quality_bar(category: str, name: str, wikidata: str, website: str) -> bool:
    """OSM 覆盖不均，必须按「有没有外部证据」决定是否可入库。

    只按类别全收会把 900 多个小区绿地灌进候选池，LLM 标注成本会爆掉，
    而且召回到的「XX 小区花园」对行程毫无价值。

    强类别（博物馆/美术馆/乐园）也不能直接放行：OSM 里有商户把自己
    标成 museum 蹭流量（实测「天福茗茶」「斯坦星球科创编程」），
    这类名字里带商业词，且没有 wikidata/website 佐证，一律不收。

    参数：
        category：_classify 得出的中文类别。
        name：POI 名称。
        wikidata：wikidata QID，空串表示没有。
        website：官网地址，空串表示没有。
    返回：
        True 表示达到入库门槛。
    """
    # 有外部证据（维基条目 / 官网）说明是客观存在的公共设施，直接放行
    if wikidata or website:
        return True
    # 纯外文名在中文城市里几乎都是临时展览或外企展厅（实测「Encuéntrate con México」），
    # 没有 wikidata 佐证就不该成为行程节点
    if not _CJK.search(name):
        return False
    if category not in STRONG_CATEGORIES or len(name) < MIN_STRONG_NAME_LEN:
        return False
    if any(hint in name for hint in _WEAK_NAME_HINTS):
        return False
    # 官方场馆常以「中国/国家/省市」开头，这类前缀足以证明公共属性，不受商业词误伤
    if _NAME_OFFICIAL_PREFIX.match(name):
        return True
    return not any(hint in name for hint in _COMMERCIAL_HINTS)


def extract(region: str, bbox_city: str, pbf_path: Path) -> list[OsmPoi]:
    """流式扫描 pbf，只保留目标城市包围盒内的目标类型 POI。

    pbf 每小时更新，同一条 POI 可能同时存在 node 与 way（如公园的边界多边形），
    因此用「名称 + 坐标四舍五入」做去重，保留先出现的那条。

    参数：
        region：osm.fr extract 的区域名（beijing/shanghai/sichuan），仅用于日志语义。
        bbox_city：目标城市中文名，决定用 CITY_BBOX 里的哪个包围盒。
        pbf_path：pbf 文件路径。
    返回：
        OsmPoi 列表，坐标已含 WGS-84 与 GCJ-02 两份。
    副作用：
        只读 pbf，不写文件；解析全程流式，内存占用与城市规模相关而非文件大小。
    """
    import osmium

    found: list[OsmPoi] = []
    seen: set[str] = set()
    box = CITY_BBOX[bbox_city]

    def record(obj_type: str, obj_id: int, tags: dict, lat: float, lng: float) -> None:
        """node / way 共用的入库判定：坐标 → 名称 → 标签 → 质量门槛 → 去重 → 换算。

        之所以抽成一个内部函数，是为了让 node 与 way 两条路径共用同一套规则，
        避免以后改判据时只改了一边。
        """
        # (0,0) 是 OSM 里典型的无效坐标（数据缺失），先排除再算距离
        if lat == 0.0 and lng == 0.0:
            return
        if not _is_in_box(lat, lng, box):
            return
        name, name_en = _pick_name(tags)
        if not name or not _is_valid_name(name):
            return
        # 这些值（information/artwork/picnic_site…）是景区内部设施，不是独立景点
        if tags.get("tourism") in TAG_DROP_VALUES or tags.get("leisure") in TAG_DROP_VALUES:
            return
        classified = _classify(tags)
        if not classified:
            return
        category, osm_kind = classified
        # website 兼容 contact:website，两种写法在 OSM 里都很常见
        wikidata = (tags.get("wikidata") or "").strip()
        website = (tags.get("website") or tags.get("contact:website") or "").strip()
        if not _meets_quality_bar(category, name, wikidata, website):
            return
        key = _dedupe_key(name, lat, lng)
        if key in seen:
            return
        seen.add(key)

        gcj = wgs84_to_gcj02(lat, lng)
        found.append(OsmPoi(
            osm_id=f"{obj_type}/{obj_id}",
            name=name,
            name_en=name_en,
            city=bbox_city,
            category=category,
            osm_kind=osm_kind,
            lat_gcj=round(gcj.lat, 6),
            lng_gcj=round(gcj.lng, 6),
            lat_wgs=round(lat, 6),
            lng_wgs=round(lng, 6),
            website=tags.get("website") or tags.get("contact:website") or "",
            wikidata=tags.get("wikidata") or "",
            # 只保留对行程有意义的标签，原始 tag 全量太大且大多无价值
            tags=[v for k, v in tags.items() if k in {"tourism", "leisure", "historic", "religion"}],
        ))

    class Handler(osmium.SimpleHandler):
        """pyosmium 的流式回调处理器：只关心 node 与 way，relation 不处理。

        relation（如大型景区的关系多边形）在行程粒度上用不到，
        且解析成本高，这里直接略过。
        """

        def node(self, n):
            """处理单个 node：先按坐标粗筛，再解标签。

            参数：
                n：osmium 的 Node 对象。
            副作用：
                命中条件时向 found 追加一条 OsmPoi。
            """
            if not n.location.valid():
                return
            lat, lng = n.location.lat, n.location.lon
            # 先做粗筛再解标签，node 数量级远大于命中数
            if not _is_in_box(lat, lng, box):
                return
            record("node", n.id, {tag.k: tag.v for tag in n.tags}, lat, lng)

        def way(self, w):
            """处理 way：用顶点均值近似面要素中心。

            参数：
                w：osmium 的 Way 对象。
            说明：
                way 的节点坐标需要 locations=True 才会被填充；
                没有 tourism/leisure 标签的 way（绝大多数是道路、建筑轮廓）直接跳过，
                避免为整个城市的路网建坐标索引。
            """
            tags = {tag.k: tag.v for tag in w.tags}
            # 无目标标签的 way 不解析节点，避免为整条道路建索引
            if not ({"tourism", "leisure"} & tags.keys()):
                return
            coords = []
            for node in w.nodes:
                if node.location.valid():
                    coords.append((node.location.lat, node.location.lon))
            if not coords:
                return
            # 多边形用顶点均值近似中心，足够做片区聚类
            lat = sum(c[0] for c in coords) / len(coords)
            lng = sum(c[1] for c in coords) / len(coords)
            record("way", w.id, tags, lat, lng)

    Handler().apply_file(str(pbf_path), locations=True)
    return found


def merge_into(target: Path, records: list[dict]) -> dict:
    """按城市覆盖写回，方便对单省重跑而不影响其它城市。

    参数：
        target：输出 JSON 路径（通常是 data/raw/osm_pois.json）。
        records：本次提取到的记录（asdict 后的字典列表）。
    返回：
        {"total": 合并后总数, "updated_cities": 本次覆盖的城市}。
    副作用：
        读旧文件 → 删掉同名城市记录 → 追加新记录 → 整体重写。
        旧文件损坏（JSON 解析失败）时按空库处理，不会中断流程。
    """
    payload = {"coord_system": "GCJ-02", "generated_by": "utils.osm_poi", "pois": []}
    if target.exists():
        try:
            existing = json.loads(target.read_text(encoding="utf-8"))
            payload["pois"] = existing.get("pois", [])
        except json.JSONDecodeError:
            payload["pois"] = []
    # 只替换本次涉及的城市，其它城市的历史结果原样保留
    cities = {r["city"] for r in records}
    payload["pois"] = [p for p in payload["pois"] if p.get("city") not in cities] + records
    # 排序只为让 diff 可读：重跑同区域时文件内容稳定
    payload["pois"].sort(key=lambda p: (p["city"], p["name"]))
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return {"total": len(payload["pois"]), "updated_cities": sorted(cities)}


def main(argv: list[str] | None = None) -> int:
    """CLI 入口：按区域逐个提取并合并落盘。

    参数：
        argv：命令行参数列表，None 表示取 sys.argv[1:]。
    返回：
        进程退出码，恒为 0——单区域失败只跳过并提示，不影响其它区域。
    说明：
        --region all 时按 REGIONS 顺序处理；缺 pbf 或 pbf 不完整都只跳过，
        这样下载了部分省份也能先出可用结果。
    """
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="从 OSM pbf 提取市内 POI")
    parser.add_argument("--region", default="all", help="beijing / shanghai / sichuan / all")
    parser.add_argument("--out", default=str(OUT_PATH))
    args = parser.parse_args(argv)

    regions = list(REGIONS) if args.region == "all" else [args.region]
    out = Path(args.out)

    for region in regions:
        city = REGIONS[region]
        pbf = RAW_DIR / f"{region}-latest.osm.pbf"
        if not pbf.exists():
            print(f"跳过 {region}：缺少 {pbf}", file=sys.stderr)
            continue
        # pbf 下载中断时 osmium 只在流式读取末尾才抛「unexpected EOF」，
        # 不兜住会让 --region all 在最后一个区域整批失败，前面已提取的结果也白跑。
        try:
            extracted = extract(region, city, pbf)
        except RuntimeError as exc:
            print(
                f"跳过 {region}：{pbf.name} 读取失败（可能未下载完整），{exc}",
                file=sys.stderr,
            )
            continue
        records = [asdict(p) for p in extracted]
        info = merge_into(out, records)
        print(f"{region} -> {city}: 提取 {len(records)} 条，累计 {info['total']} 条")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
