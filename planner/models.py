# -*- Coding:UTF-8 -*- #
"""
@filename:models.py
@author:skmgt
@time:2026-12-14
@description: 行程规划领域模型。

这里刻意把「用户需求」「POI」「行程」「预算」「校验指标」拆成独立结构，
目的不是堆类型，而是让 LLM 只负责填槽位，规划引擎只处理结构化数据。
所有时间均为本地时间（Asia/Shanghai），不带时区，避免跨服务序列化歧义。
"""
from __future__ import annotations

from datetime import date, datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

Pace = Literal["relaxed", "normal", "packed"]
Level = Literal["budget", "comfort", "premium"]
ItemKind = Literal["sight", "meal", "transfer", "rest"]
TransportMode = Literal["walk", "transit", "taxi"]


class GeoPoint(BaseModel):
    """经纬度。默认使用 GCJ-02（高德坐标系），种子数据同源。"""

    model_config = ConfigDict(extra="forbid")

    lat: float = Field(ge=-90, le=90)
    lng: float = Field(ge=-180, le=180)


class Poi(BaseModel):
    """结构化景点。字段选择以「能不能参与调度」为准，而不是介绍文案。"""

    model_config = ConfigDict(extra="ignore")

    id: str = Field(min_length=1)
    city: str = Field(min_length=1)
    name: str = Field(min_length=1)
    # category 用「人文 / 自然 / 亲子 / 夜景 / 街区」等粗粒度分类，供筛选与展示
    category: str = "人文"
    # tags 是规划器匹配偏好与备选相似度的主要依据（如“历史”“建筑”“熊猫”）
    tags: list[str] = Field(default_factory=list)
    location: GeoPoint
    # area 是片区分组键：同一天尽量安排同一片区，住宿推荐也按它聚合
    area: str = ""
    # 开放时间支持跨夜（close <= open）和 00:00–00:00 表示全天
    open_time: str = "09:00"
    close_time: str = "18:00"
    closed_days: list[int] = Field(default_factory=list, description="闭馆的星期，0=周一")
    recommended_minutes: int = Field(default=90, ge=15, le=720)
    # indoor 参与雨天调度：雨天给室内景点加分、室外景点减分
    indoor: bool = False
    ticket_price: float = Field(default=0, ge=0)
    rating: float = Field(default=4.5, ge=0, le=5)
    description: str = ""
    data_source: str = "seed"
    # 坐标来源：明确记录「这条坐标是从哪儿来的、经过了什么转换」。
    # 多源混库后如果不标，后续排查「为什么距离多算了 500 米」会无从下手。
    coordinate_source: str = ""
    # 数据截止时间（YYYY-MM-DD）。门票、开放时间会变，必须能回答「这条信息有多旧」。
    as_of: str = ""
    verified: bool = False

    @field_validator("open_time", "close_time")
    @classmethod
    def _check_hhmm(cls, value: str) -> str:
        """校验开放/闭馆时间必须是 HH:MM，避免脏数据进入调度器。"""
        value = (value or "").strip()
        try:
            hour, minute = value.split(":")
            if not (0 <= int(hour) <= 24 and 0 <= int(minute) <= 59):
                raise ValueError
        except (ValueError, AttributeError) as exc:
            raise ValueError("时间必须是 HH:MM 格式") from exc
        return value

    @model_validator(mode="after")
    def _check_closed_days(self) -> "Poi":
        """闭馆日统一用 0=周一 … 6=周日，越界直接报错而不是静默忽略。"""
        if any(day < 0 or day > 6 for day in self.closed_days):
            raise ValueError("closed_days 只能取 0~6")
        return self

    @property
    def key(self) -> str:
        """must_visit 既可能写 id，也可能写名称，统一用小写名称做兜底匹配。"""
        return self.name.strip().lower()


class DayWeather(BaseModel):
    """规划只需要几个决策字段，不复制整套气象数据。"""

    date: date
    condition: str = "晴"
    is_rain: bool = False
    temp_high: float | None = None
    temp_low: float | None = None
    source: str = "manual"


class IntercityPlan(BaseModel):
    """城际交通约束。由现有票务链路（12306 / 飞常准）产出后注入规划器。"""

    mode: Literal["train", "flight", "both", "none"] = "none"
    summary: str = ""
    arrival_time: datetime | None = None
    departure_time: datetime | None = None
    cost: float = Field(default=0, ge=0)
    detail: dict[str, Any] = Field(default_factory=dict)


class TripRequest(BaseModel):
    """一次规划请求，也是槽位状态机最终要填满的结构。"""

    model_config = ConfigDict(extra="ignore")

    city: str = Field(min_length=1)
    start_date: date
    days: int = Field(default=3, ge=1, le=7)
    origin: str | None = None
    arrival_time: datetime | None = None
    departure_time: datetime | None = None
    budget: float | None = Field(default=None, gt=0)
    travelers: int = Field(default=1, ge=1, le=10)
    preferences: list[str] = Field(default_factory=list)
    must_visit: list[str] = Field(default_factory=list)
    pace: Pace = "normal"
    lodging_level: Level = "comfort"
    meal_level: Level = "comfort"
    daily_start: str = "09:00"
    daily_end: str = "21:00"
    hotel_area: str | None = None
    notes: str = ""

    @field_validator("daily_start", "daily_end")
    @classmethod
    def _check_hhmm(cls, value: str) -> str:
        """每日可用时间窗同样只接受 HH:MM，且小时范围限制在 0–23。"""
        try:
            hour, minute = value.split(":")
            if not (0 <= int(hour) <= 23 and 0 <= int(minute) <= 59):
                raise ValueError
        except (ValueError, AttributeError) as exc:
            raise ValueError("时间必须是 HH:MM 格式") from exc
        return value

    @model_validator(mode="after")
    def _check_time_order(self) -> "TripRequest":
        """保证时间窗与城际时刻的顺序合法，否则调度器会得到负时长。"""
        if self.daily_start >= self.daily_end:
            raise ValueError("daily_start 必须早于 daily_end")
        if self.arrival_time and self.departure_time:
            if self.departure_time <= self.arrival_time:
                raise ValueError("departure_time 必须晚于 arrival_time")
        return self

    @property
    def end_date(self) -> date:
        """行程最后一天（含首日），用 ordinal 相加避免手写 timedelta。"""
        return date.fromordinal(self.start_date.toordinal() + self.days - 1)


class PlanItem(BaseModel):
    """行程中的一格。餐食和交通也占时间，所以也是 item，而不是备注。"""

    kind: ItemKind = "sight"
    title: str
    poi_id: str | None = None
    area: str | None = None
    start: datetime
    end: datetime
    travel_from_prev_minutes: int = Field(default=0, ge=0)
    travel_distance_km: float = Field(default=0, ge=0)
    travel_mode: TransportMode | None = None
    travel_cost: float = Field(default=0, ge=0)
    ticket_price: float = Field(default=0, ge=0)
    note: str = ""

    @model_validator(mode="after")
    def _check_order(self) -> "PlanItem":
        """单格行程的结束时间不能早于开始时间。"""
        if self.end < self.start:
            raise ValueError("end 不能早于 start")
        return self

    @property
    def duration_minutes(self) -> int:
        """该格占用的分钟数，向下取整，用于统计景点时长与过载判断。"""
        return int((self.end - self.start).total_seconds() // 60)


class DayPlan(BaseModel):
    """一天的编排结果。window 是可用时间窗，items 是实际排入的内容。"""

    date: date
    window_start: datetime
    window_end: datetime
    items: list[PlanItem] = Field(default_factory=list)
    total_travel_km: float = 0
    total_sight_minutes: int = 0
    warnings: list[str] = Field(default_factory=list)

    @property
    def sights(self) -> list[PlanItem]:
        """只取景点格，餐食/交通/休息不参与景点统计。"""
        return [item for item in self.items if item.kind == "sight"]

    @property
    def sight_count(self) -> int:
        """当天实际排入的景点数量。"""
        return len(self.sights)

    @property
    def active_minutes(self) -> int:
        """当天第一项到最后一格的实际跨度，用于判断是否过载。"""
        if not self.items:
            return 0
        return int((self.items[-1].end - self.items[0].start).total_seconds() // 60)

    @property
    def active_start(self) -> datetime | None:
        """当天第一格的开始时刻；空行程返回 None。"""
        return self.items[0].start if self.items else None

    @property
    def active_end(self) -> datetime | None:
        """当天最后一格的结束时刻；空行程返回 None。"""
        return self.items[-1].end if self.items else None


class BudgetBreakdown(BaseModel):
    """预算必须能逐项解释，否则用户问「为什么超了」时答不上来。"""

    tickets: float = 0
    intercity: float = 0
    lodging: float = 0
    meals: float = 0
    local_transport: float = 0
    total: float = 0
    per_person: float = 0
    budget: float | None = None
    delta: float = 0
    lodging_area: str | None = None
    lodging_note: str = ""
    suggestions: list[str] = Field(default_factory=list)


class PlanMetrics(BaseModel):
    """可自动校验的指标。后续评测集直接聚合这些字段即可。"""

    total_sights: int = 0
    # 时间冲突数：超出开放时间、闭馆日、item 重叠都计入
    open_time_conflicts: int = 0
    must_visit_missing: list[str] = Field(default_factory=list)
    total_travel_km: float = 0
    max_daily_minutes: int = 0
    overload_days: int = 0
    budget_total: float = 0
    budget_delta: float = 0
    budget_ratio: float | None = None
    rain_day_outdoor_sights: int = 0
    constraint_score: float = Field(default=0, ge=0, le=1)


class Itinerary(BaseModel):
    """交付物本体。前端按天渲染，重规划时按天替换并递增 version。"""

    id: str
    version: int = 1
    city: str
    start_date: date
    days: int
    request: TripRequest
    intercity: IntercityPlan = Field(default_factory=IntercityPlan)
    weather: list[DayWeather] = Field(default_factory=list)
    days_plan: list[DayPlan] = Field(default_factory=list)
    budget: BudgetBreakdown = Field(default_factory=BudgetBreakdown)
    metrics: PlanMetrics = Field(default_factory=PlanMetrics)
    warnings: list[str] = Field(default_factory=list)
    generated_at: datetime = Field(default_factory=datetime.now)
    data_note: str = ""

    @property
    def end_date(self) -> date:
        """行程结束日期，与 TripRequest.end_date 保持一致。"""
        return date.fromordinal(self.start_date.toordinal() + self.days - 1)

    def to_dict(self) -> dict[str, Any]:
        """序列化为可 JSON 传输的字典（date/datetime 自动转字符串）。"""
        return self.model_dump(mode="json")

    def used_poi_ids(self) -> set[str]:
        """收集整份行程已使用的 POI id，重规划时用于去重。"""
        return {
            item.poi_id
            for day in self.days_plan
            for item in day.items
            if item.poi_id
        }
