# -*- Coding:UTF-8 -*- #
"""局部重规划。

用户说「换掉第二天下午的某个景点」时，不应该整份行程重排：
- 只替换目标那一天的 POI 集合；
- 重新调度该天，其他天原样保留；
- 预算与指标全量重算，版本号 +1。

这就是「查询工具」和「规划 Agent」的分水岭：结果可改、可版本化、可增量修正。
"""
from __future__ import annotations

from datetime import datetime

from .budget import build_budget
from .constraints import collect_warnings, evaluate
from .geo import haversine_km
from .models import DayPlan, GeoPoint, Itinerary, Poi, TripRequest
from .poi_repo import PoiRepository
from .scheduler import DayWindow, centroid, is_closed, schedule_day
from .settings import PlannerConfig


class ItineraryReplanner:
    """局部重规划器：只改动目标天，其余天与请求保持原样。"""

    def __init__(
        self,
        repo: PoiRepository | None = None,
        config: PlannerConfig | None = None,
    ):
        """注入 POI 仓库与参数；默认与规划器共用同一份种子库。"""
        # 与 ItineraryPlanner 共享同一份 POI 库和参数，保证重排结果一致
        self.repo = repo or PoiRepository.from_json()
        self.config = config or PlannerConfig()

    def replace_poi(
        self,
        itinerary: Itinerary,
        *,
        old_poi_id: str,
        new_poi_id: str,
    ) -> Itinerary:
        """把行程中的某个景点换成另一个，只重排它所在的那一天。"""
        new_poi = self.repo.get(new_poi_id)
        if new_poi is None:
            raise ValueError(f"未知景点：{new_poi_id}")
        if new_poi.city != itinerary.city:
            raise ValueError(f"{new_poi.name} 不在 {itinerary.city}")

        day_index = self._find_day_index(itinerary, old_poi_id)
        if day_index is None:
            raise ValueError(f"行程中没有景点：{old_poi_id}")

        used_elsewhere = {
            item.poi_id
            for index, day in enumerate(itinerary.days_plan)
            if index != day_index
            for item in day.items
            if item.poi_id
        }
        if new_poi_id in used_elsewhere:
            raise ValueError(f"{new_poi.name} 已在其他日期安排，避免重复")

        old_day = itinerary.days_plan[day_index]
        current_ids = [item.poi_id for item in old_day.sights if item.poi_id]
        replaced_ids = [
            new_poi_id if poi_id == old_poi_id else poi_id for poi_id in current_ids
        ]
        pois = [self.repo.get(poi_id) for poi_id in replaced_ids]
        pois = [poi for poi in pois if poi is not None]
        if not any(poi.id == new_poi_id for poi in pois):
            raise ValueError("替换后的景点集合不完整")

        weather_by_date = {item.date: item for item in itinerary.weather}
        new_day = schedule_day(
            day_date=old_day.date,
            window=DayWindow(start=old_day.window_start, end=old_day.window_end),
            pois=pois,
            anchor=self._anchor(itinerary.request, new_day_anchor_seed=pois),
            request=itinerary.request,
            weather=weather_by_date.get(old_day.date),
            config=self.config,
        )
        if not any(item.poi_id == new_poi_id for item in new_day.sights):
            raise ValueError(f"{new_poi.name} 无法在 {old_day.date} 的时间窗内安排，请换一个备选")

        updated = itinerary.model_copy(deep=True)
        updated.days_plan[day_index] = new_day
        updated.budget = build_budget(
            updated.days_plan, updated.request, updated.intercity, self.config
        )
        updated.metrics = evaluate(
            updated.days_plan,
            updated.request,
            updated.budget,
            weather_by_date,
            self.config,
            self.repo,
        )
        updated.warnings = collect_warnings(updated.days_plan, updated.metrics, updated.budget)
        updated.version += 1
        updated.generated_at = datetime.now()
        return updated

    def alternatives(
        self,
        itinerary: Itinerary,
        *,
        poi_id: str,
        limit: int = 3,
    ) -> list[Poi]:
        """给某个景点找备选：同城、未使用、当天不闭馆、标签与位置尽量接近。"""
        old_poi = self.repo.get(poi_id)
        if old_poi is None:
            return []
        day = self._find_day(itinerary, poi_id)
        used = itinerary.used_poi_ids()
        used.discard(poi_id)

        candidates = [
            poi
            for poi in self.repo.by_city(itinerary.city)
            if poi.id != poi_id
            and poi.id not in used
            and (day is None or not is_closed(poi, day.date))
        ]

        def score(poi: Poi) -> tuple:
            """备选排序键：标签重合多、距离近、评分高者优先。"""
            tag_overlap = len(set(poi.tags) & set(old_poi.tags))
            return (-tag_overlap, haversine_km(poi.location, old_poi.location), -poi.rating)

        candidates.sort(key=score)
        return candidates[:limit]

    def _find_day_index(self, itinerary: Itinerary, poi_id: str) -> int | None:
        """定位景点所在的天序号；找不到返回 None。"""
        for index, day in enumerate(itinerary.days_plan):
            if any(item.poi_id == poi_id for item in day.sights):
                return index
        return None

    def _find_day(self, itinerary: Itinerary, poi_id: str) -> DayPlan | None:
        """按景点 id 找到对应 DayPlan，供备选过滤闭馆日使用。"""
        index = self._find_day_index(itinerary, poi_id)
        return itinerary.days_plan[index] if index is not None else None

    def _anchor(
        self,
        request: TripRequest,
        *,
        new_day_anchor_seed: list[Poi],
    ) -> GeoPoint:
        """重排目标天时重新确定出发点：优先住宿片区，其次城市中心。

        城市中心未配置时，用目标天候选点的质心兜底，保证不会从 (0,0) 出发。
        """
        if request.hotel_area:
            area_pois = [
                poi for poi in self.repo.by_city(request.city)
                if poi.area == request.hotel_area
            ]
            if area_pois:
                return centroid(area_pois)
        center = self.config.city_center(request.city)
        if center.lat == 0 and center.lng == 0:
            return centroid(new_day_anchor_seed)
        return center
