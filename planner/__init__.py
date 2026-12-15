# -*- Coding:UTF-8 -*- #
"""SmartVoyage 行程规划引擎。

这一层只做「约束求解 + 可校验交付物」，不依赖 LLM 和外部服务。
对外统一从这里导入，避免调用方直接依赖内部模块路径。
"""
# 领域模型：请求、POI、行程、预算、指标
from .engine import ItineraryPlanner
from .models import (
    BudgetBreakdown,
    DayPlan,
    DayWeather,
    GeoPoint,
    IntercityPlan,
    Itinerary,
    PlanItem,
    PlanMetrics,
    Poi,
    TripRequest,
)
# 数据访问、局部重规划、可调参数
from .poi_repo import PoiRepository
from .replanner import ItineraryReplanner
from .settings import PlannerConfig

__all__ = [
    "BudgetBreakdown",
    "DayPlan",
    "DayWeather",
    "GeoPoint",
    "IntercityPlan",
    "Itinerary",
    "ItineraryPlanner",
    "ItineraryReplanner",
    "PlanItem",
    "PlanMetrics",
    "PlannerConfig",
    "Poi",
    "PoiRepository",
    "TripRequest",
]
