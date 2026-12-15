# -*- Coding:UTF-8 -*- #
"""地理距离与市内通行时间估算。

MVP 不接高德路径规划，先用「直线距离 + 分档速度」估算：
- 1.5km 内按步行；
- 10km 内按地铁/公交；
- 更远按打车。
误差肯定有，但足以支撑「同一天玩同一片区」和预算量级判断；
后续把 estimate_travel 换成高德路径规划即可，调度器不用改。
"""
from __future__ import annotations

import math
from dataclasses import dataclass

from .models import GeoPoint, TransportMode

EARTH_RADIUS_KM = 6371.0


@dataclass(frozen=True)
class TravelEstimate:
    """一次市内通行的估算结果，字段与 PlanItem 的交通字段一一对应。"""

    minutes: int
    distance_km: float
    cost: float
    mode: TransportMode


def haversine_km(a: GeoPoint, b: GeoPoint) -> float:
    """球面两点大圆距离（公里），用于聚类、最近邻与通行估算。"""
    lat1, lng1, lat2, lng2 = map(math.radians, (a.lat, a.lng, b.lat, b.lng))
    dlat, dlng = lat2 - lat1, lng2 - lng1
    h = math.sin(dlat / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin(dlng / 2) ** 2
    return 2 * EARTH_RADIUS_KM * math.asin(math.sqrt(h))


def estimate_travel(a: GeoPoint, b: GeoPoint) -> TravelEstimate:
    """按距离分档估算通行方式、耗时与费用。

    1.5km 内步行；10km 内地铁/公交；更远打车。
    这些是显式假设，后续接入高德路径规划时只需替换本函数。
    """
    distance = haversine_km(a, b)
    if distance <= 1.5:
        mode: TransportMode = "walk"
        minutes = max(4, distance / 4.5 * 60)
        cost = 0.0
    elif distance <= 10:
        mode = "transit"
        minutes = 8 + distance / 15 * 60          # 含进出站与等待
        cost = 2 + distance * 0.25
    else:
        mode = "taxi"
        minutes = 5 + distance / 30 * 60
        cost = 12 + distance * 2.4

    return TravelEstimate(
        minutes=max(1, int(round(minutes))),
        distance_km=round(distance, 2),
        cost=round(cost, 1),
        mode=mode,
    )
