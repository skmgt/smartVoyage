# -*- Coding:UTF-8 -*- #
"""
@filename:wizard.py
@author:skmgt
@time:2026-12-15

多轮槽位向导：把「我想出去玩几天」这类模糊需求，补全成一份可求解的 TripRequest。

为什么单独做成一个模块：
    - 规划引擎只接受结构化输入，不接受自然语言；缺的那一层就是「问」。
    - 问的顺序是产品决策，不是算法：先定城市与日期，再定天数、人数、预算，
      最后收偏好、必去与住宿/餐饮档次，共 9 项。
    - 所有解析都是本地规则，不调 LLM。卡片点选本来就有确定值，
      自由输入也主要由数字/日期/关键词构成，规则命中率足够高，
      而且每轮响应是毫秒级，不会出现「问一句等 30 秒」的体验。

对外接口（app.py 只依赖这几个）：
    SLOT_ORDER / TOTAL_STEPS      槽位顺序与总步数
    WizardSession                一次向导会话，保存已填槽位
    build_question()             产出一张卡片需要的数据
    parse_answer()               把一句话解析成某个槽位的值
    to_trip_request()            槽位 → TripRequest
    looks_like_trip_request()    判断是否该进入规划向导
"""
from __future__ import annotations

import re
import time
import uuid
from datetime import date, timedelta
from typing import Any, Iterable, Sequence

from .models import Poi, TripRequest

# 9 个槽位，顺序即提问顺序；改顺序只改这里
SLOT_ORDER: list[str] = [
    "city",          # 目的地
    "start_date",    # 出发日期
    "days",          # 玩几天
    "travelers",     # 几个人
    "budget",        # 预算
    "preferences",   # 偏好（多选）
    "must_visit",    # 必去（多选 / 自由输入）
    "lodging_level", # 住宿档次
    "meal_level",    # 餐饮档次
]

# 进度条分母；与 SLOT_ORDER 保持同步
TOTAL_STEPS = len(SLOT_ORDER)

# 档位 → 中文，接口与导出报告都用它
LEVEL_LABELS: dict[str, str] = {"budget": "经济", "comfort": "舒适", "premium": "高档"}

# 偏好类别 → 种子库真实标签。
# 注意：poi_repo.recall() 是拿 preferences 与 poi.tags 求交集打分的，
# 所以这里必须展开成标签，不能直接把「历史人文」丢进去。
PREFERENCE_TAGS: dict[str, list[str]] = {
    "历史人文": ["历史", "建筑", "博物馆", "遗址", "宗教"],
    "自然风光": ["园林", "湖景", "登高", "徒步", "水乡"],
    "美食市井": ["美食", "老街", "茶馆", "弄堂"],
    "亲子出游": ["亲子", "乐园"],
    "夜景夜游": ["夜景", "夜游", "地标"],
    "拍照打卡": ["拍照", "文创", "艺术"],
}

# 偏好自由输入的关键词表：用户说「喜欢逛博物馆和吃小吃」也能命中两个类别
_PREF_RULES: dict[str, tuple[str, ...]] = {
    "历史人文": ("历史", "人文", "文化", "古", "博物馆", "宫", "寺", "祠", "遗址", "长城", "建筑"),
    "自然风光": ("自然", "风景", "山", "湖", "公园", "园林", "徒步", "水乡", "登高"),
    "美食市井": ("美食", "吃", "小吃", "火锅", "茶馆", "市井", "老街", "逛吃", "苍蝇馆"),
    "亲子出游": ("亲子", "孩子", "小孩", "带娃", "乐园", "老人"),
    "夜景夜游": ("夜", "夜景", "夜游", "灯光", "酒吧"),
    "拍照打卡": ("拍照", "打卡", "出片", "文创", "艺术", "网红"),
}

# 档位自由输入的关键词；premium 放前面，避免「高档」被「高性价比」类词误伤
_LEVEL_RULES: dict[str, tuple[str, ...]] = {
    "premium": ("高档", "高端", "豪华", "五星", "奢侈", "最好", "顶配"),
    "comfort": ("舒适", "中等", "中档", "标准", "四星", "一般", "正常"),
    "budget": ("经济", "省钱", "便宜", "青旅", "快捷", "预算有限", "穷游"),
}

# 中文数字：只覆盖 1–10，足够表达天数与人数
_CN_DIGITS = {"一": 1, "两": 2, "二": 2, "三": 3, "四": 4, "五": 5,
              "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}

# 相对日期词 → 偏移天数
_DATE_OFFSETS = {"今天": 0, "今日": 0, "明天": 1, "明日": 1, "后天": 2, "大后天": 3}

# 进入规划向导的触发词
_TRIP_WORDS = (
    "旅游", "旅行", "出游", "出去玩", "出去转", "度假", "自由行",
    "行程", "攻略", "规划", "安排一下", "玩几天", "玩一趟",
    "去哪玩", "去哪儿玩", "散散心", "做份计划", "出行计划",
)

# 一旦出现这些词，说明用户在问具体票务/天气，交给原有 A2A 链路更合适
_TICKET_WORDS = (
    "天气", "气温", "下雨", "温度", "多少度", "空气质量",
    "火车票", "高铁", "动车", "机票", "航班", "余票", "票价", "车次", "订票",
)


class WizardSession:
    """一次向导会话。

    只保存「已填槽位」和最终行程，不保存对话历史；
    前端每次只渲染当前问题，因此后端也不需要维护问答文本。
    """

    def __init__(self, session_id: str | None = None):
        """创建会话；id 用 trip- 前缀，便于和正式行程 id 区分。"""
        self.id = session_id or "trip-" + uuid.uuid4().hex[:10]
        # 槽位名 → 已解析的值（date / int / float|None / list[str] / str）
        self.answers: dict[str, Any] = {}
        # 生成后的行程对象，下载接口按 itinerary.id 取
        self.itinerary = None
        # 创建时间：仅用于后续做会话过期清理
        self.created = time.time()

    @property
    def step(self) -> int:
        """已完成的步数，即已填槽位数量，供进度条使用。"""
        return len(self.answers)

    def next_slot(self) -> str | None:
        """按固定顺序返回第一个未填槽位；全部填完返回 None。"""
        for key in SLOT_ORDER:
            if key not in self.answers:
                return key
        return None


# ---------------------------------------------------------------- 问题定义

# 每个槽位的固定文案。选项与动态内容由 _options_for() 生成。
_QUESTIONS: dict[str, dict[str, str]] = {
    "city": {
        "kicker": "DESTINATION · 01",
        "title": "这次想去哪儿？",
        "hint": "已接入北京、上海、成都，景点坐标、开放时间与门票都已校对。",
        "placeholder": "输入城市名，例如：成都",
    },
    "start_date": {
        "kicker": "DEPARTURE · 02",
        "title": "哪天出发？",
        "hint": "按出发当天算行程第一天，日期会用于避开闭馆日与雨天。",
        "placeholder": "输入日期，例如：2026-12-20、下周六",
    },
    "days": {
        "kicker": "DURATION · 03",
        "title": "准备玩几天？",
        "hint": "天数决定每天安排几个景点，2 天偏快闪，5 天可以慢下来。",
        "placeholder": "输入天数，例如：4 天",
    },
    "travelers": {
        "kicker": "PARTY · 04",
        "title": "几个人一起？",
        "hint": "人数会影响住宿间数与人均预算，不改变景点安排。",
        "placeholder": "输入人数，例如：2 人",
    },
    "budget": {
        "kicker": "BUDGET · 05",
        "title": "预算大概多少？",
        "hint": "按人均总花费估算，含门票、住宿、餐饮与市内交通。",
        "placeholder": "输入预算，例如：3000、5000 元、不限",
    },
    "preferences": {
        "kicker": "PREFERENCE · 06",
        "title": "更想体验哪些？",
        "hint": "可以多选，也可以直接输入「历史、美食」这样的关键词。",
        "placeholder": "输入偏好，例如：历史、美食",
    },
    "must_visit": {
        "kicker": "MUST-SEE · 07",
        "title": "有一定要去的地方吗？",
        "hint": "选中的景点会优先排进行程；没有就直接跳过。",
        "placeholder": "输入景点名，例如：故宫、宽窄巷子",
    },
    "lodging_level": {
        "kicker": "STAY · 08",
        "title": "住宿想住哪档？",
        "hint": "按间/晚计价，会直接体现在预算里。",
        "placeholder": "输入档次，例如：舒适",
    },
    "meal_level": {
        "kicker": "DINING · 09",
        "title": "吃饭按哪档算？",
        "hint": "按人/天计价，只影响预算估算，不会替你订餐。",
        "placeholder": "输入档次，例如：舒适",
    },
}


def _opt(label: str, value: str, desc: str = "", exclusive: bool = False) -> dict:
    """构造一个选项：label 给用户看，value 回传给后端，desc 是灰色副标题。

    exclusive=True 表示「没有 / 都行」这类终止性选项，多选时点一下就直接提交，
    不需要再点确认按钮。
    """
    option = {"label": label, "value": value, "desc": desc}
    if exclusive:
        option["exclusive"] = True
    return option


def _next_weekday(today: date, target: int) -> date:
    """取「下一个」指定星期几（0=周一），不包含今天。"""
    monday = today - timedelta(days=today.weekday())
    candidate = monday + timedelta(days=target)
    if candidate <= today:
        candidate += timedelta(days=7)
    return candidate


def _options_for(slot: str, session: WizardSession, repo, today: date) -> list[dict[str, str]]:
    """按槽位生成选项；日期、必去这类选项依赖运行时数据。"""
    cities = list(getattr(repo, "cities", []) or [])

    if slot == "city":
        # 只列种子库真正覆盖的城市，避免用户选了却生成不出行程
        descs = {
            "北京": "故宫、长城与胡同里的老北京",
            "上海": "外滩、梧桐区与城市天际线",
            "成都": "熊猫、火锅与慢生活",
        }
        # repo.cities 是字母序，这里按「首都优先」重排，更符合中文用户直觉
        preferred = ["北京", "上海", "成都"]
        ordered = [city for city in preferred if city in cities]
        ordered += [city for city in cities if city not in ordered]
        return [_opt(city, city, descs.get(city, "本地种子库已覆盖")) for city in ordered]

    if slot == "start_date":
        items = [
            ("今天", today, "当天出发，行程从今天算起"),
            ("明天", today + timedelta(days=1), "留一天收拾行李"),
            ("后天", today + timedelta(days=2), "最从容的短途准备"),
            ("下周六", _next_weekday(today, 5), "周末出发，少请一天假"),
        ]
        return [
            _opt(label, day.isoformat(), f"{day.isoformat()} · {desc}")
            for label, day, desc in items
        ]

    if slot == "days":
        return [
            _opt("2 天", "2 天", "周末快闪，只挑核心景点"),
            _opt("3 天", "3 天", "小长假节奏，城市精华基本覆盖"),
            _opt("4 天", "4 天", "可以加一天近郊或博物馆"),
            _opt("5 天", "5 天", "慢游，留出休息与闲逛时间"),
        ]

    if slot == "travelers":
        return [
            _opt("1 人", "1 人", "独自出行，行程最灵活"),
            _opt("2 人", "2 人", "情侣或朋友，一间房即可"),
            _opt("3 人", "3 人", "小团体，可能需要加床"),
            _opt("4 人", "4 人", "家庭出行，两间房更舒适"),
        ]

    if slot == "budget":
        return [
            _opt("¥2000 以内", "2000", "经济档：青旅/快捷 + 大众餐饮"),
            _opt("¥3000 以内", "3000", "舒适档：连锁酒店 + 本地餐馆"),
            _opt("¥5000 以内", "5000", "宽裕档：可以安排一两顿好的"),
            _opt("不限预算", "不限", "优先体验，不按价格妥协"),
        ]

    if slot == "preferences":
        descs = {
            "历史人文": "故宫、博物馆、古建与寺庙",
            "自然风光": "公园、湖景、登高与徒步",
            "美食市井": "小吃街、老字号、茶馆与火锅",
            "亲子出游": "乐园、动物园与适合带娃的路线",
            "夜景夜游": "夜景地标、夜游船与灯光秀",
            "拍照打卡": "出片机位、文创园与艺术街区",
        }
        return [_opt(name, name, descs[name]) for name in PREFERENCE_TAGS]

    if slot == "must_visit":
        city = session.answers.get("city")
        pois: list[Poi] = list(repo.by_city(city)) if city else []
        # 按评分挑 4 个本地高热景点做快捷选项；用户也可以直接输入别的
        picks = sorted(pois, key=lambda poi: poi.rating, reverse=True)[:4]
        options = [_opt("没有，按你推荐来", "没有", "完全交给规划引擎挑", exclusive=True)]
        options.extend(
            _opt(poi.name, poi.name, f"{poi.category} · 评分 {poi.rating:.1f}")
            for poi in picks
        )
        return options

    if slot in ("lodging_level", "meal_level"):
        return [
            _opt("经济", "经济", "青旅/快捷酒店" if slot == "lodging_level" else "快餐与小吃，人均 70 元/天"),
            _opt("舒适", "舒适", "连锁/四星酒店" if slot == "lodging_level" else "本地餐馆，人均 110 元/天"),
            _opt("高档", "高档", "五星/精品酒店" if slot == "lodging_level" else "正餐与特色餐厅，人均 180 元/天"),
        ]

    return []


def display_value(key: str, value: Any) -> str:
    """把槽位原始值转成人类可读字符串，供「已选」摘要与接口返回。"""
    if key == "city":
        return str(value)
    if key == "start_date":
        return value.isoformat() if isinstance(value, date) else str(value)
    if key == "days":
        return f"{value} 天"
    if key == "travelers":
        return f"{value} 人"
    if key == "budget":
        return "不限" if value is None else f"¥{float(value):,.0f}"
    if key in ("preferences", "must_visit"):
        items = [str(item) for item in (value or [])]
        return "、".join(items) if items else "无"
    if key in ("lodging_level", "meal_level"):
        return LEVEL_LABELS.get(str(value), str(value))
    return str(value)


def build_question(slot: str, session: WizardSession, *, repo, today: date | None = None) -> dict[str, Any]:
    """生成一张追问卡片所需的全部数据。

    返回结构直接给前端渲染：
        {key, step, total, kicker, title, hint, placeholder, multi, options, summary}
    """
    today = today or date.today()
    spec = _QUESTIONS[slot]
    return {
        "key": slot,
        "step": SLOT_ORDER.index(slot) + 1,
        "total": TOTAL_STEPS,
        "kicker": spec["kicker"],
        "title": spec["title"],
        "hint": spec["hint"],
        "placeholder": spec["placeholder"],
        # 只有偏好与必去支持多选
        "multi": slot in ("preferences", "must_visit"),
        "options": _options_for(slot, session, repo, today),
        "summary": {key: display_value(key, value) for key, value in session.answers.items()},
    }


# ---------------------------------------------------------------- 解析

def _parse_int(text: str, units: tuple[str, ...]) -> int | None:
    """从文本里取「数字 + 单位」。

    单位必须是必需的：早期版本把单位写成可选，结果
    「下周六」里的「六」会被当成 6 天、「一次」里的「一」会被当成 1 天。
    只有整句本身就是纯数字（卡片直接回传 "3"）时才允许省略单位。
    """
    unit_pattern = "|".join(units)
    match = re.search(rf"(\d+|[一二两三四五六七八九十])\s*(?:{unit_pattern})", text)
    if match:
        token = match.group(1)
        return int(token) if token.isdigit() else _CN_DIGITS.get(token)

    # 纯数字 / 单个中文数字：只接受整句，不接受句子片段
    stripped = text.strip()
    if stripped.isdigit():
        return int(stripped)
    if len(stripped) == 1 and stripped in _CN_DIGITS:
        return _CN_DIGITS[stripped]
    return None


def _parse_money(text: str) -> float | None:
    """解析金额：支持 3000 / 3k / 1.5万 / ¥5000 / 5,000 / 五千。"""
    cleaned = text.replace(",", "").replace("，", "")

    # 中文金额：「五千」「一万」「三百」这类口语表达
    cn_match = re.search(r"([一二两三四五六七八九十])\s*(万|千|百)", cleaned)
    if cn_match:
        base = _CN_DIGITS.get(cn_match.group(1), 0)
        unit = {"万": 10000, "千": 1000, "百": 100}[cn_match.group(2)]
        value = float(base * unit)
        return value if value > 0 else None

    match = re.search(r"(\d+(?:\.\d+)?)\s*(万|w|W|k|K|千)?", cleaned)
    if not match:
        return None
    value = float(match.group(1))
    unit = match.group(2)
    if unit in ("万", "w", "W"):
        value *= 10000
    elif unit in ("k", "K", "千"):
        value *= 1000
    return value if value > 0 else None


def _parse_date(text: str, today: date) -> date | None:
    """解析日期：今天/明天/后天、下周六、2026-12-20、12月20日。"""
    text = (text or "").strip()

    for word, offset in _DATE_OFFSETS.items():
        if word in text:
            return today + timedelta(days=offset)

    match = re.search(r"(\d{4})\s*[-/年.]\s*(\d{1,2})\s*[-/月.]\s*(\d{1,2})", text)
    if match:
        try:
            return date(int(match.group(1)), int(match.group(2)), int(match.group(3)))
        except ValueError:
            return None

    match = re.search(r"(\d{1,2})\s*月\s*(\d{1,2})\s*[日号]?", text)
    if match:
        month, day = int(match.group(1)), int(match.group(2))
        try:
            value = date(today.year, month, day)
        except ValueError:
            return None
        # 已经过去的日期视为明年，避免「1 月 3 日」被理解成历史日期
        return value if value >= today else date(today.year + 1, month, day)

    match = re.search(r"(下|本|这)?\s*(?:周|星期)\s*([一二三四五六日天])", text)
    if match:
        prefix, char = match.group(1), match.group(2)
        target = 6 if char == "天" else "一二三四五六日".index(char)
        monday = today - timedelta(days=today.weekday())
        base = monday + timedelta(days=7) if prefix == "下" else monday
        candidate = base + timedelta(days=target)
        # 本周已过的那一天，顺延到下周
        if candidate < today:
            candidate += timedelta(days=7)
        return candidate

    return None


def _parse_level(text: str) -> str | None:
    """解析住宿/餐饮档次；关键词按 premium → comfort → budget 顺序匹配。"""
    for level, words in _LEVEL_RULES.items():
        if any(word in text for word in words):
            return level
    return None


def _parse_preferences(text: str) -> list[str] | None:
    """解析偏好，返回命中的类别列表；完全没命中返回 None。"""
    hits: list[str] = []
    for name, words in _PREF_RULES.items():
        if name in text or any(word in text for word in words):
            hits.append(name)
    # 用户说「都行 / 你推荐」时，返回空列表表示不设偏好，而不是解析失败
    if not hits and re.search(r"随意|都行|不限|随便|你推荐|听你的|都可以|没有特别", text):
        return []
    return hits or None


def _parse_must_visit(text: str, city_pois: Sequence[Poi]) -> list[str]:
    """解析必去项：逐段匹配本城 POI 名称，匹配不到就保留用户原文。"""
    if re.search(r"没有|无|不需要|跳过|你推荐|听你的|随意|都行|还没想好", text):
        return []

    # 先按分隔符切开，再对每段做「等于 / 包含 / 被包含」三种匹配，
    # 这样「武侯祠、锦里」能分别对上「武侯祠」和「锦里古街」。
    parts = [part.strip() for part in re.split(r"[、,，;；/|\s]+", text) if part.strip()]
    result: list[str] = []
    for part in parts:
        hit = next(
            (
                poi.name
                for poi in city_pois
                if poi.name == part or part in poi.name or poi.name in part
            ),
            None,
        )
        name = hit or part
        if name not in result:
            result.append(name)
    return result[:5]


def parse_answer(
    slot: str,
    text: str,
    *,
    today: date | None = None,
    cities: Iterable[str] = (),
    city_pois: Sequence[Poi] = (),
) -> tuple[Any, bool, str]:
    """把一句话解析成指定槽位的值。

    Returns:
        (value, ok, message)
        ok=False 时 value 为 None，message 是给用户看的纠正提示。
    """
    if slot not in SLOT_ORDER:
        raise ValueError(f"未知槽位：{slot}")

    raw = (text or "").strip()
    if not raw:
        return None, False, "还没有输入内容，选一个选项或直接说一句也行。"

    today = today or date.today()

    if slot == "city":
        for city in cities:
            if city and city in raw:
                return city, True, ""
        aliases = {"北京市": "北京", "上海市": "上海", "成都市": "成都", "蓉城": "成都", "魔都": "上海", "帝都": "北京"}
        for alias, city in aliases.items():
            if alias in raw and (not cities or city in cities):
                return city, True, ""
        supported = "、".join(cities) or "北京、上海、成都"
        return None, False, f"目前只支持 {supported}，换一个试试？"

    if slot == "start_date":
        value = _parse_date(raw, today)
        if value:
            return value, True, ""
        return None, False, "没认出日期，试试「明天」「下周六」或「2026-12-20」。"

    if slot == "days":
        if re.search(r"随便|你定|都可以|看安排", raw):
            return 3, True, ""
        value = _parse_int(raw, ("天", "日"))
        if value and 1 <= value <= 7:
            return value, True, ""
        return None, False, "天数请填 1–7，例如「3 天」。"

    if slot == "travelers":
        if re.search(r"独自|一个人|自己一个|单身|就我", raw):
            return 1, True, ""
        if re.search(r"俩|两个|两口|情侣|夫妻|我和(朋友|对象|老婆|老公|闺蜜)", raw):
            return 2, True, ""
        value = _parse_int(raw, ("人", "位", "个人"))
        if value and 1 <= value <= 10:
            return value, True, ""
        return None, False, "人数请填 1–10，例如「2 人」。"

    if slot == "budget":
        if re.search(r"不限|无所谓|没有预算|不设|随意|看着办|都行|不差钱", raw):
            return None, True, ""
        value = _parse_money(raw)
        if value and value >= 100:
            return value, True, ""
        return None, False, "预算请填一个金额，例如「3000」或「5000 元」，也可以选「不限」。"

    if slot == "preferences":
        value = _parse_preferences(raw)
        if value is not None:
            return value, True, ""
        return None, False, "可以从上面选，或者直接说「历史、美食」。"

    if slot == "must_visit":
        return _parse_must_visit(raw, city_pois), True, ""

    if slot in ("lodging_level", "meal_level"):
        level = _parse_level(raw)
        if level:
            return level, True, ""
        return None, False, "选一个档次：经济 / 舒适 / 高档。"

    return None, False, "这个选项还没准备好。"


# ---------------------------------------------------------------- 汇总

def to_trip_request(session: WizardSession) -> TripRequest:
    """把已填槽位转成规划引擎的 TripRequest。

    偏好会展开成真实标签：poi_repo 是拿标签做交集打分的，
    直接传「历史人文」这样的类别名会命中 0 个 POI。
    """
    answers = session.answers
    preferences: list[str] = []
    for name in answers.get("preferences") or []:
        for tag in PREFERENCE_TAGS.get(str(name), [str(name)]):
            if tag not in preferences:
                preferences.append(tag)

    return TripRequest(
        city=str(answers["city"]),
        start_date=answers["start_date"],
        days=int(answers["days"]),
        travelers=int(answers["travelers"]),
        budget=answers.get("budget"),
        preferences=preferences,
        must_visit=[str(item) for item in (answers.get("must_visit") or [])],
        # 节奏不在 9 个必问项里，默认 normal；前端以后想加可以复用这个字段
        pace="normal",
        lodging_level=str(answers.get("lodging_level") or "comfort"),
        meal_level=str(answers.get("meal_level") or "comfort"),
    )


def prefill_from_message(session: WizardSession, message: str, *, repo, today: date | None = None) -> list[str]:
    """从用户首句里预填能识别的槽位，返回实际填入的槽位名。

    只尝试「一句话里容易说清」的 6 个槽位：城市、日期、天数、人数、预算、偏好。
    必去项与住宿/餐饮档次不预填，避免把整句误当成景点名或档次。
    """
    today = today or date.today()
    filled: list[str] = []

    for slot in ("city", "start_date", "days", "travelers", "budget", "preferences"):
        if slot in session.answers:
            continue
        city = session.answers.get("city")
        value, ok, _ = parse_answer(
            slot,
            message,
            today=today,
            cities=repo.cities,
            city_pois=repo.by_city(city) if city else (),
        )
        if ok:
            session.answers[slot] = value
            filled.append(slot)

    return filled


def looks_like_trip_request(message: str) -> bool:
    """判断一句话是否应该进入规划向导。

    规则：出现规划/旅行类词，且没有出现具体的天气/票务词。
    这样「我想出去玩几天」会进向导，「北京今天天气」仍然走 A2A。
    额外补两个常见句式：「玩三天」「想去成都玩」，因为关键词表很难穷举。
    """
    text = (message or "").strip()
    if not text:
        return False
    if any(word in text for word in _TICKET_WORDS):
        return False
    if any(word in text for word in _TRIP_WORDS):
        return True
    # 「玩三天 / 玩两天」：数字 + 天，前面必须有「玩」
    if re.search(r"玩\s*[一二两三四五六七八九十\d]+\s*[天日]", text):
        return True
    # 「想去成都玩 / 打算去西安转转」：目的地 + 游玩动词
    if re.search(r"(想去|打算去|准备去|要去|去哪).{0,8}(玩|旅游|旅行|逛逛|转转|走走)", text):
        return True
    return False
