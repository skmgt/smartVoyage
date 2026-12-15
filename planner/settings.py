# -*- Coding:UTF-8 -*- #
"""规划器可调参数。

把这些数字集中在一处，面试时可以明确说「时长、缓冲、档位都是显式假设，
不是藏在代码里的魔法数」。后续接真实路径规划时只替换估速，不改调度逻辑。
"""
from __future__ import annotations

from pydantic import BaseModel, Field

from .models import GeoPoint


def _centers() -> dict[str, GeoPoint]:
    """三个 MVP 城市的默认中心点，用于无住宿片区时的出发点。"""
    return {
        "北京": GeoPoint(lat=39.9042, lng=116.4074),
        "上海": GeoPoint(lat=31.2304, lng=121.4737),
        "成都": GeoPoint(lat=30.5728, lng=104.0668),
    }


class PlannerConfig(BaseModel):
    """规划器全部可调参数。

    这些数字是显式假设而不是魔法数：改节奏、餐食窗口、缓冲、预算档位
    都只改这里，调度与校验代码不需要跟着改。
    """

    # 每天最多安排几个景点：慢游 / 正常 / 特种兵
    pace_caps: dict[str, int] = Field(
        default_factory=lambda: {"relaxed": 3, "normal": 4, "packed": 5}
    )

    # 餐食只留时间窗和就近商圈，不做餐厅推荐（MVP 的明确降级）
    lunch_minutes: int = 60
    dinner_minutes: int = 60
    lunch_from: str = "11:30"
    lunch_until: str = "14:00"
    dinner_from: str = "17:30"
    dinner_until: str = "20:00"

    # 首日到达 / 末日离开的缓冲：取行李、进城、进站都要时间
    arrival_buffer_minutes: int = 60
    departure_buffer_minutes: int = 90

    # 为了等一个景点开门最多愿意等多久；超过就换下一个
    max_wait_minutes: int = 60
    # 单日活动跨度超过该值视为过载
    overload_minutes: int = 12 * 60

    # 预算档位（住宿按「间/晚」，餐饮按「人/天」）
    lodging_tiers: dict[str, float] = Field(
        default_factory=lambda: {"budget": 280, "comfort": 480, "premium": 800}
    )
    meal_tiers: dict[str, float] = Field(
        default_factory=lambda: {"budget": 70, "comfort": 110, "premium": 180}
    )

    # 城市中心兜底；未配置的城市会退回候选 POI 质心，而不是 (0,0)
    city_centers: dict[str, GeoPoint] = Field(default_factory=_centers)
    # 随行程一起返回的数据免责声明，提醒用户核对官方信息
    data_note: str = (
        "POI 为演示种子数据，坐标采用 GCJ-02；开放时间、票价、闭馆日需以官方最新公告为准。"
    )

    def city_center(self, city: str) -> GeoPoint:
        """取城市中心；未配置时返回 (0,0)，由调用方决定是否用质心兜底。"""
        return self.city_centers.get(city, GeoPoint(lat=0, lng=0))

    def pace_cap(self, pace: str) -> int:
        """按节奏返回每日景点容量，未知节奏按 normal=4 处理。"""
        return self.pace_caps.get(pace, 4)
