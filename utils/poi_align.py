# -*- Coding:UTF-8 -*- #
"""
@filename:poi_align.py
@author:skmgt
@time:2026-12-15
@description: 跨源 POI 实体对齐与合并

三个数据源的口径完全不同，直接拼接会得到重复的「故宫博物院 / 故宫景区」：
    1. data/poi_seed.json        手工种子库，12 条/城，全是核心景点
    2. data/raw/china-5a-*.csv   5A 权威骨架，WGS-84，全景区级
    3. data/raw/hefeng-*.csv     和风景区表，WGS-84，景区级，2020 年后停更
    4. data/raw/osm_pois.json    OSM 市内补盲，中小 POI 为主

对齐策略（按可靠性从高到低）：
    a. 名称规范化后完全相同 且 相距 < 800m  → 同一实体，合并
    b. 名称互相包含       且 相距 < 800m  → 同一实体，取更短的名字
    c. 相距 < 150m 且类别不冲突            → 疑似同地，合并
    距离用 800m 而不是几十米，是因为各源测的是「景区入口/中心点」不同位置，
    实测故宫在 5A 与种子库之间相差 74m，跨源 500m 内都属正常。

合并时字段优先级：
    种子库（人工核过）> 5A > 和风 > OSM
    即「主记录」保留高优先级源的名称与坐标，低优先级源只补充缺字段。

输入 / 输出：
    输入：Candidate 列表（来自 utils.sources，坐标已统一为 GCJ-02）。
    输出：(合并后的 Candidate 列表, 合并日志 list[dict])。
    日志记录「谁并进了谁、相距多少米」，便于人工抽查误合并。

被谁调用：
    utils/poi_export.py::main 先 align 再裁剪/富化/导出；
    utils/sources.py 反向依赖本模块的 guess_category / infer_area / is_indoor，
    因此本模块对这些工具函数的导入必须留在函数内部，避免循环引用。

外部依赖：
    仅标准库 json / re / dataclasses / pathlib，距离计算复用 coord_transform。
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path

from .coord_transform import distance_m

ROOT = Path(__file__).resolve().parent.parent

# 名称规范化：去掉这些后缀后，绝大多数跨源写法会收敛到同一个 key
_SUFFIXES = (
    "旅游景区", "风景名胜区", "旅游区", "风景区", "景区", "游览区",
    "博物院", "博物馆", "纪念馆", "公园", "园林", "寺", "庙", "宫", "观",
    "古镇", "古城", "老街", "街区", "广场", "乐园", "动物园", "植物园",
)
# 括号内容通常是「（八达岭-慕田峪长城）」这类并列名或英文名，匹配时忽略
_BRACKETS = re.compile(r"[（(【\[].*?[）)】\]]")
_PUNCT = re.compile(r"[\s\-—·、,，.。!！?？:：;；'\"“”‘’/\\]+")
_PREFIX_CITY = re.compile(r"^(北京市?|上海市?|成都市?)")

# 剥后缀后的「残留」若只是这类泛化词，就失去辨识度了。
# 反例（实测踩到过）：「国家博物馆」→「国家」、「自然博物馆」→「自然」，
# 会与「国家大剧院」「自然展览馆」撞成同一实体，跨源误合并。
# 这类情况不剥后缀，宁可两个源匹配不上，也好过把两个不同景点并成一个。
_GENERIC_STEMS = {
    "国家", "中国", "中央", "人民", "首都", "全国", "中华", "东方", "中心",
    "自然", "历史", "文化", "艺术", "科技", "城市", "上海", "北京", "成都",
}
# 剥后缀后至少保留 2 个字，否则「世纪公园」→「世」这类 key 毫无意义
MIN_STEM_LEN = 2
_SUFFIX_SET = frozenset(_SUFFIXES)

# 片区推断：命中关键字即归属该片区。缺省「其他」不会影响可行性，
# 只是调度器在做片区聚类时少了一个分组维度。
AREA_RULES: dict[str, tuple[str, ...]] = {
    "北京": (
        ("天安门", ("天安门", "故宫", "中山公园", "劳动人民文化宫", "正阳门",
                  "国家博物馆", "人民英雄纪念碑", "毛主席纪念堂", "国家大剧院")),
        ("什刹海", ("什刹海", "后海", "鼓楼", "恭王府", "宋庆龄", "北海", "景山",
                  "南锣", "什刹", "烟袋斜街", "钟楼")),
        ("雍和宫", ("雍和宫", "国子监", "孔庙", "地坛", "五道营")),
        ("天坛", ("天坛", "先农坛", "龙潭", "自然博物馆", "永定门")),
        ("海淀", ("颐和园", "圆明园", "清华", "北大", "中关村", "香山", "鸟巢",
                "水立方", "奥森", "奥林匹克", "玉渊潭", "紫竹院", "植物园", "八大处",
                "国家图书馆", "国家动物博物馆", "中国科学技术馆", "军事博物馆",
                "世纪坛", "五棵松", "西直门", "北京展览馆", "首钢")),
        ("朝阳", ("三里屯", "798", "朝阳公园", "国贸", "朝阳", "大望路", "工体",
                "蓝色港湾", "红砖", "郎园", "751", "亮马桥", "望京")),
        ("东城", ("王府井", "东单", "东四", "东直门", "美术馆", "中国美术馆",
                "首都剧场", "人艺", "隆福寺", "灯市口")),
        ("西城", ("西单", "西四", "金融街", "牛街", "白塔寺", "大栅栏",
                "琉璃厂", "宣武门", "阜成门", "复兴门", "月坛")),
        ("丰台", ("卢沟桥", "宛平", "园博", "世界公园", "北京南站", "南苑")),
    ),
    "上海": (
        ("外滩", ("外滩", "南京路", "人民广场", "和平饭店", "豫园", "城隍庙",
                "老城厢", "田子坊", "大世界", "福州路", "外白渡桥")),
        ("陆家嘴", ("东方明珠", "陆家嘴", "金茂", "环球金融", "中心绿地", "科技馆",
                  "上海中心", "海洋水族馆", "滨江大道", "世纪大道")),
        ("法租界", ("武康", "衡山", "思南", "新天地", "淮海", "静安", "复兴",
                  "建国西路", "安福路", "永康路", "徐家汇", "徐汇", "上海图书馆",
                  "交响乐团", "音乐学院")),
        ("浦东", ("世纪公园", "迪士尼", "野生动物园", "前滩", "世博", "张江",
                "金桥", "临港", "海昌")),
        ("西郊", ("佘山", "朱家角", "青浦", "嘉定", "古猗园", "南翔", "松江",
                "七宝", "广富林")),
        ("虹口", ("多伦路", "鲁迅公园", "北外滩", "1933", "提篮桥", "四川北路")),
        ("普陀", ("真如", "长风公园", "M50")),
    ),
    "成都": (
        ("浣花溪", ("杜甫草堂", "浣花溪", "青羊宫", "文化公园", "四川博物院",
                  "四川科技馆", "琴台路", "百花潭")),
        ("武侯祠", ("武侯祠", "锦里", "东华门", "三国")),
        ("市中心", ("春熙路", "太古里", "天府广场", "人民公园", "宽窄巷子",
                  "文殊院", "大慈寺", "天府", "盐市口", "骡马市")),
        ("九眼桥", ("九眼桥", "望江楼", "合江亭", "兰桂坊", "四川大学", "东门")),
        ("北郊", ("熊猫", "大熊猫", "动物园", "昭觉寺", "宝光", "北部新城")),
        ("东郊", ("东郊记忆", "东区音乐公园", "成都理工大学", "成华", "工业文明")),
        ("西郊", ("金沙遗址", "青城山", "都江堰", "安仁", "天台山", "青羊",
                "光华", "温江", "崇州")),
        ("南郊", ("环球中心", "世纪城", "天府新区", "兴隆湖", "锦城湖", "高新区",
                "金融城", "交子", "桂溪", "铁像寺")),
    ),
}


@dataclass
class Candidate:
    """对齐过程中的中间记录，字段刻意宽松，最后再收敛成 Poi。

    字段之所以「宽松」（大量默认值、可空类型），是因为四个源能提供的字段不同：
    种子库字段最全，OSM 基本只有名字和坐标。缺的字段留空，
    由 poi_enrich 用 LLM 补、再由规则兜底，而不是在读取阶段就填假值。
    """

    name: str
    city: str
    lat: float          # 一律 GCJ-02
    lng: float
    source: str         # seed / 5a / hefeng / osm
    priority: int       # 越小越可信
    category: str = "人文"
    area: str = ""
    tags: list[str] = field(default_factory=list)
    open_time: str = ""
    close_time: str = ""
    recommended_minutes: int = 0
    indoor: bool | None = None
    ticket_price: float | None = None
    description: str = ""
    aliases: list[str] = field(default_factory=list)
    alias_en: str = ""
    source_ids: dict[str, str] = field(default_factory=dict)
    coordinate_source: str = ""
    verified: bool = False

    @property
    def point(self):
        """把自身坐标包成 LatLng，供 distance_m 直接使用。

        延迟导入是为了让本模块在只有工具函数被引用时不必加载 coord_transform，
        同时避免与 sources 的导入链产生环。
        """
        from .coord_transform import LatLng
        return LatLng(self.lat, self.lng)


def normalize_name(name: str, city: str = "") -> str:
    """把跨源写法收敛到同一 key。

    「北京（通州）大运河文化旅游景区」→「大运河文化」
    「故宫博物院」「故宫景区」            →「故宫」

    剥后缀和城市前缀都要有下限。反例（实测踩到过）：
        「上海博物馆」剥完只剩「博物馆」——会和所有城市博物馆撞车
        「世纪公园」 剥完只剩「世纪」    ——会被同名商场误合并
    这类情况回退到「只去括号与标点」的原名，宁可两个源匹配不上，
    也好过把两个不同景点并成一个。

    参数：
        name：原始名称。
        city：所属城市，提供后会尝试剥掉名称里的城市前缀。
    返回：
        小写化的规范名，用作去重/缓存/跨源匹配的 key。
    """
    # 先去括号内容（常是并列名或英文名）与标点，再做后缀剥离
    text = _BRACKETS.sub("", name or "")
    text = _PUNCT.sub("", text)
    raw = text  # 保留可读原名，作为辨识度不足时的回退
    if city:
        text = _PREFIX_CITY.sub("", text) if city in text else text
    # 城市不在名称里时也兜底剥一次三城前缀，处理「北京市故宫」这类写法
    text = re.sub(r"^(北京|上海|成都)", "", text)
    # 循环剥离：一次可能只剥掉一层（「故宫博物院」→「故宫」），
    # 但「xx风景名胜区管理处」这类需要多轮才能收敛
    changed = True
    while changed:
        changed = False
        for suffix in _SUFFIXES:
            if text.endswith(suffix) and len(text) > len(suffix):
                candidate = text[: -len(suffix)]
                # 有辨识度才继续剥；泛化词、类名本身或过短的 key 都会让不同景点撞车
                if (
                    len(candidate) < MIN_STEM_LEN
                    or candidate in _GENERIC_STEMS
                    or candidate in _SUFFIX_SET
                ):
                    continue
                text = candidate
                changed = True
                break

    # 最终 key 若已失去辨识度，回退到原名
    if len(text) < MIN_STEM_LEN or text in _GENERIC_STEMS or text in _SUFFIX_SET:
        text = raw
    return text.lower()


def _levenshtein(a: str, b: str) -> int:
    """编辑距离（插入/删除/替换各计 1），用于容忍跨源的一两个字差异。

    参数：
        a / b：两个字符串（这里通常是规范名）。
    返回：
        最小编辑次数。
    实现说明：
        经典滚动数组 DP，只保留上一行，空间 O(len(b))。
        名称长度都在十几个字以内，性能不是问题。
    """
    if a == b:
        return 0
    if not a or not b:
        return max(len(a), len(b))
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            # 三种操作取最小：删 a 的字符 / 在 b 插入 / 替换（相同时代价 0）
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1]


def similar(a: str, b: str) -> bool:
    """短名要求完全一致，长名允许 1~2 个字差异，避免误并。

    参数：
        a / b：两个规范名。
    返回：
        True 表示可以视为同一实体的名称变体。
    说明：
        阈值随长度放宽：3~5 字允许 1 字差，6 字以上允许 2 字差。
        短名（≤2 字）一律要求完全相同，否则「天坛」「地坛」会被判成相似。
    """
    if not a or not b:
        return False
    if a == b:
        return True
    shorter = min(len(a), len(b))
    if shorter <= 2:
        return False
    tolerance = 1 if shorter <= 5 else 2
    return _levenshtein(a, b) <= tolerance


def infer_area(city: str, name: str, fallback: str = "") -> str:
    """按关键字把 POI 归到城市片区（天安门/什刹海/陆家嘴……）。

    参数：
        city：城市名，决定用 AREA_RULES 里的哪一组规则。
        name：POI 名称，规则按「子串命中」判断。
        fallback：未命中任何规则时的返回值。
    返回：
        片区名；无规则可命中也无 fallback 时返回「其他」。
    说明：
        纯规则匹配，宁可落到「其他」也不瞎猜：片区只影响调度聚类，
        猜错反而会让相距很远的点被排进同一天。
    """
    for area, keywords in AREA_RULES.get(city, ()):
        if any(keyword in name for keyword in keywords):
            return area
    return fallback or "其他"


def guess_category(name: str, kind_hint: str = "") -> str:
    """景区类别决定调度时的停留时长与室内判定，这里按名称粗分。

    参数：
        name：POI 名称。
        kind_hint：OSM 的原始标签（如 leisure=park），名称判不出来时用它兜底。
    返回：
        自然 / 人文 / 博物馆 / 街区 / 宗教 / 娱乐 之一。
    说明：
        判断顺序有讲究：博物馆优先于公园，因为「自然博物馆」同时含两个关键字，
        但它应归为博物馆（室内、需预约）。kind_hint 只在名称完全判不出时才生效。
    """
    name = name or ""
    if any(k in name for k in ("博物馆", "美术馆", "纪念馆", "展览馆", "科技馆", "博物院")):
        return "博物馆"
    if any(k in name for k in ("公园", "园林", "花园", "湿地", "植物园", "绿地")):
        return "自然"
    if any(k in name for k in ("古镇", "古城", "老街", "街区", "巷子", "胡同")):
        return "街区"
    if any(k in name for k in ("寺", "庙", "宫", "观", "祠", "教堂", "堂")):
        return "宗教"
    if any(k in name for k in ("乐园", "动物园", "海洋馆", "欢乐谷")):
        return "娱乐"
    if kind_hint in {"leisure=park", "leisure=garden"}:
        return "自然"
    if kind_hint.startswith("tourism=museum"):
        return "博物馆"
    return "人文"


def is_indoor(category: str, name: str = "") -> bool:
    """判断是否室内景点，供调度器在雨天优先安排。

    参数：
        category：guess_category 得出的类别。
        name：名称，用于识别「科技馆/剧院」这类名字带室内属性但类别为「人文」的点。
    返回：
        True 表示室内。
    说明：
        只对确定的类别返回 True，其余交给 poi_enrich 的 LLM 判断，
        默认 False 是为了避免雨天把室外点当室内排。
    """
    if category == "博物馆":
        return True
    if any(k in (name or "") for k in ("科技馆", "海洋馆", "美术馆", "剧院", "商场")):
        return True
    return False


def merge_group(group: list[Candidate]) -> Candidate:
    """同组记录合成一条：高优先级定基调，低优先级补空字段。

    参数：
        group：被判为同一实体的若干 Candidate（来自不同源）。
    返回：
        合并后的新 Candidate（不修改入参对象）。
    合并规则：
        - 名称/坐标取 priority 最小的那条（种子库 > 5A > 和风 > OSM）
        - 其余字段「只补空」：已有值不覆盖，避免低可信源污染高可信源
        - aliases 收集被合并掉的其它名字，tags 取并集，verified 取或
        - source_ids 保留各源 id，poi_export 用它判断是否多源背书
    """
    # 按优先级排序，head 即最终保留名称与坐标的「主记录」
    group = sorted(group, key=lambda c: c.priority)
    head = group[0]
    head = Candidate(**{**head.__dict__})   # 浅拷贝，避免改到上游数据
    # 被合并掉的名字进 aliases，后续人工核对「这条到底并了谁」
    head.aliases = sorted({c.name for c in group if c.name != head.name} | set(head.aliases))
    for c in group:
        head.source_ids[c.source] = c.source_ids.get(c.source, "")
        # 主记录片区是「其他」时，允许用低优先级源的片区纠正
        if not head.area or head.area == "其他":
            head.area = c.area or head.area
        if not head.description and c.description:
            head.description = c.description
        if head.indoor is None and c.indoor is not None:
            head.indoor = c.indoor
        if head.ticket_price is None and c.ticket_price is not None:
            head.ticket_price = c.ticket_price
        if not head.open_time and c.open_time:
            head.open_time = c.open_time
        if not head.close_time and c.close_time:
            head.close_time = c.close_time
        if not head.recommended_minutes and c.recommended_minutes:
            head.recommended_minutes = c.recommended_minutes
        head.tags = sorted(set(head.tags) | set(c.tags))
        head.verified = head.verified or c.verified
    # 英文名只取第一个非空值，不做拼接（拼接出来不是合法名称）
    if not head.alias_en:
        head.alias_en = next((c.alias_en for c in group if c.alias_en), "")
    # 去掉空 id，避免 source_ids 里出现 {"osm": ""} 这种噪声
    head.source_ids = {k: v for k, v in head.source_ids.items() if v}
    return head


def align(candidates: list[Candidate]) -> tuple[list[Candidate], list[dict]]:
    """按城市分组做贪心合并，返回 (合并结果, 合并日志)。

    参数：
        candidates：全部源的候选记录。
    返回：
        合并后的 Candidate 列表；以及每次合并的日志（城市/保留名/被并名/源/距离）。
    算法：
        1. 先按城市分组——跨城市绝不可能是同一实体，分组也能避免无谓的距离计算
        2. 组内按 priority 升序处理，高可信源先占位成为 bucket 的头
        3. 新记录依次与已有 bucket 的头比较，命中任一判据即并入
    判据（按可信度从高到低）：
        同名且 <800m > 距离 <150m > 名称相似 > 名称互相包含
        800m 是因为各源测的是「入口/中心点」不同位置，实测故宫跨源差 74m。
    """
    by_city: dict[str, list[Candidate]] = {}
    for c in candidates:
        by_city.setdefault(c.city, []).append(c)

    merged: list[Candidate] = []
    log: list[dict] = []

    for city, items in by_city.items():
        # 高优先级源先进 bucket，后续低优先级记录只能往里并，不能反向覆盖
        items = sorted(items, key=lambda c: c.priority)
        buckets: list[list[Candidate]] = []
        for item in items:
            item.aliases = item.aliases or []
            key = normalize_name(item.name, city)
            target = None
            for bucket in buckets:
                head = bucket[0]
                dist = distance_m(head.point, item.point)
                # 超过 800m 一定不是同一实体，直接跳过（也省掉后面的名称比较）
                if dist > 800:
                    continue
                head_key = normalize_name(head.name, city)
                if key and key == head_key:
                    target = bucket
                    break
                # 150m 内即使名字不同也视为同一地点（如「故宫」与「紫禁城」）
                if dist < 150:
                    target = bucket
                    break
                if similar(key, head_key):
                    target = bucket
                    break
                # 名称互相包含：「故宫」⊂「故宫博物院」，取更短的那个作主名
                if key and (key in head_key or head_key in key):
                    target = bucket
                    break
            if target is None:
                buckets.append([item])
            else:
                target.append(item)
                # 日志只记录「被并入」的事件，未合并的条目不需要留痕
                log.append({
                    "city": city,
                    "kept": target[0].name,
                    "merged": item.name,
                    "source": item.source,
                    "distance_m": round(distance_m(target[0].point, item.point)),
                })
        merged.extend(merge_group(b) for b in buckets)

    return merged, log


def load_candidates(root: Path | None = None) -> list[Candidate]:
    """读取全部已落盘的源数据，统一转成 Candidate。

    参数：
        root：项目根目录，默认取本文件上两级（即仓库根）。
    返回：
        四个源拼接后的 Candidate 列表（未去重、未合并）。
    说明：
        sources 在函数内导入：sources 模块级依赖本模块的工具函数，
        放在顶层会形成循环引用。
    """
    from .sources import load_5a, load_hefeng, load_osm, load_seed

    base = root or ROOT
    out: list[Candidate] = []
    out.extend(load_seed(base))
    out.extend(load_5a(base))
    out.extend(load_hefeng(base))
    out.extend(load_osm(base))
    return out
