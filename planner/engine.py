# -*- Coding:UTF-8 -*- #
"""规划引擎入口。

对外只有一个方法 plan()，内部流程固定：
    召回候选 → 按天聚类 → 日内时间窗调度 → 预算汇总 → 规则校验

LLM 不参与这个文件。它只负责把用户的话解析成 TripRequest，
以及最后把已校验的 Itinerary 转成自然语言说明。
"""
from __future__ import annotations

import uuid
from datetime import datetime

from .budget import build_budget
from .constraints import collect_warnings, evaluate
from .models import (
    DayPlan,
    DayWeather,
    GeoPoint,
    IntercityPlan,
    Itinerary,
    TripRequest,
)
from .poi_repo import PoiRepository
from .scheduler import (
    avoid_closed_days,
    build_day_windows,
    centroid,
    cluster_pois,
    ensure_rain_indoor,
    order_clusters_by_center,
    schedule_day,
)
from .settings import PlannerConfig
from .timeutil import date_range


class ItineraryPlanner:
    """行程规划器：把结构化请求求解为可校验的 Itinerary。

    构造时加载本地 POI 种子库与默认参数；同一个实例可以复用，
    内部不保存请求级状态，因此并发调用是安全的（repo/config 只读）。
    """

    def __init__(
        self,
        repo: PoiRepository | None = None,
        config: PlannerConfig | None = None,
    ):
        """注入 POI 仓库与参数；默认读取种子库和内置参数。"""
        # 允许测试注入自定义 POI 库/参数；生产默认读取 data/poi_seed.json
        self.repo = repo or PoiRepository.from_json()
        self.config = config or PlannerConfig()

    def plan(
        self,
        request: TripRequest,
        *,
        weather: list[DayWeather] | None = None,
        intercity: IntercityPlan | None = None,
    ) -> Itinerary:
        """生成一份完整行程。

        Args:
            request: 城市、日期、天数、预算、偏好、必去项等结构化约束。
            weather: 逐日天气，只有落在行程日期内的条目会参与调度。
            intercity: 城际交通约束；若请求里没填到达/离开时刻会自动补齐。

        Returns:
            Itinerary：含逐日安排、预算分项、约束指标、警告与版本号。

        Raises:
            ValueError: 城市不在种子库覆盖范围内，或请求本身不合法。
        """
        # 1) 先确认城市有可召回数据，避免后面得到一份空行程
        city_pois = self.repo.by_city(request.city)
        if not city_pois:
            raise ValueError(
                f"暂无可用于规划的城市：{request.city}。"
                f"当前种子库覆盖：{'、'.join(self.repo.cities)}"
            )

        intercity = intercity or IntercityPlan()
        request = self._merge_intercity(request, intercity)

        # 2) 统一生成日期序列，并只保留行程范围内的天气
        dates = date_range(request.start_date, request.days)
        weather_by_date = {
            item.date: item for item in (weather or []) if item.date in dates
        }

        # 3) 计算每日可用时间窗与景点容量（首末日受车次/航班约束）
        windows = build_day_windows(request, self.config)
        caps = self._caps(request)
        # 4) 按偏好/必去项召回候选，限制数量，避免全城 POI 都进调度
        candidates = self.repo.recall(
            request.city,
            preferences=request.preferences,
            must_visit=request.must_visit,
            limit=min(25, sum(caps) + 5),
        )
        # 5) 地理聚类分天：同一天尽量玩同一片区，并考虑容量与雨天
        clusters = cluster_pois(
            candidates,
            days=request.days,
            caps=caps,
            dates=dates,
            request=request,
            weather_by_date=weather_by_date,
        )

        # 6) 以住宿片区/城市中心为锚点，按距离重排每天的顺序
        anchor = self._anchor(request, city_pois)
        clusters = order_clusters_by_center(clusters, center=anchor)
        # 按中心重排簇会改变「簇 → 日期」的对应关系，必须再修一次闭馆日
        clusters = avoid_closed_days(clusters, dates)
        clusters = ensure_rain_indoor(clusters, dates, weather_by_date)
        clusters = avoid_closed_days(clusters, dates)

        # 7) 逐日做时间窗调度：开放时间、建议时长、通行耗时、餐食一起排
        days: list[DayPlan] = []
        for index, day in enumerate(dates):
            day_pois = clusters[index] if index < len(clusters) else []
            days.append(
                schedule_day(
                    day_date=day,
                    window=windows[index],
                    pois=day_pois,
                    anchor=anchor,
                    request=request,
                    weather=weather_by_date.get(day),
                    config=self.config,
                )
            )

        # 8) 预算与规则校验：所有数字都可逐项解释
        budget = build_budget(days, request, intercity, self.config)
        metrics = evaluate(
            days, request, budget, weather_by_date, self.config, self.repo
        )

        # 9) 组装最终交付物；warnings 汇总单日问题与全局约束违反
        return Itinerary(
            id="trip-" + uuid.uuid4().hex[:10],
            city=request.city,
            start_date=request.start_date,
            days=request.days,
            request=request,
            intercity=intercity,
            weather=list(weather or []),
            days_plan=days,
            budget=budget,
            metrics=metrics,
            warnings=collect_warnings(days, metrics, budget),
            generated_at=datetime.now(),
            data_note=self.config.data_note,
        )

    def _caps(self, request: TripRequest) -> list[int]:
        """按节奏给每天分配景点容量；首末日有到达/离开缓冲，少排一个。"""
        base = self.config.pace_cap(request.pace)
        caps = [base for _ in range(request.days)]
        if request.days == 1:
            return caps

        if request.arrival_time and request.arrival_time.date() >= request.start_date:
            caps[0] = 1 if request.arrival_time.hour >= 15 else max(1, base - 1)
        if request.departure_time and request.departure_time.date() <= request.end_date:
            caps[-1] = 1 if request.departure_time.hour < 13 else max(1, base - 1)
        return caps

    def _anchor(self, request: TripRequest, city_pois: list) -> GeoPoint:
        """每天从住宿片区/城市中心出发。"""
        if request.hotel_area:
            area_pois = [poi for poi in city_pois if poi.area == request.hotel_area]
            if area_pois:
                return centroid(area_pois)

        center = self.config.city_center(request.city)
        if center.lat == 0 and center.lng == 0:
            return centroid(city_pois)
        return center

    def _merge_intercity(
        self, request: TripRequest, intercity: IntercityPlan
    ) -> TripRequest:
        """票务结果已经带了到达/发车时刻时，自动补进请求，调用方不用填两遍。"""
        updates = {}
        if request.arrival_time is None and intercity.arrival_time:
            updates["arrival_time"] = intercity.arrival_time
        if request.departure_time is None and intercity.departure_time:
            updates["departure_time"] = intercity.departure_time
        return request.model_copy(update=updates) if updates else request
