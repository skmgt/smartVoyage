# -*- Coding:UTF-8 -*- #
"""约束调度器：分天聚类 + 日内时间窗贪心。

这里是整个规划引擎的核心，刻意不使用 LLM：
- 分天：把候选 POI 按地理距离聚成 k 簇，同一天尽量玩同一片区；
- 日内：在「开放时间 + 建议时长 + 通行耗时 + 可用时间窗」约束下逐点插入；
- 餐食：只留时段与就近商圈，不推荐具体餐厅；
- 雨天：给室外 POI 加惩罚，优先室内候选。

这是带时间窗定向越野问题（OP-TW）的简化版。启发式不保证全局最优，
但每个决策都能解释，且约束违反可以被规则自动检出。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta

from .geo import estimate_travel, haversine_km
from .models import (
    DayPlan,
    DayWeather,
    GeoPoint,
    Poi,
    PlanItem,
    TripRequest,
)
from .settings import PlannerConfig
from .timeutil import at, ceil_dt, close_at, date_range, floor_dt, hhmm, is_all_day


@dataclass(frozen=True)
class DayWindow:
    """某一天的可用时间窗，由每日作息与城际时刻共同裁剪得到。"""

    start: datetime
    end: datetime

    @property
    def valid(self) -> bool:
        """时间窗是否为正长度；首末日到达过晚会得到无效窗口。"""
        return self.end > self.start


def build_day_windows(
    request: TripRequest,
    config: PlannerConfig,
) -> list[DayWindow]:
    """首日受到达时刻约束，末日受出发时刻约束，中间日按每日作息。"""
    dates = date_range(request.start_date, request.days)
    windows: list[DayWindow] = []
    for index, day in enumerate(dates):
        start = ceil_dt(at(day, request.daily_start))
        end = ceil_dt(at(day, request.daily_end))

        if index == 0 and request.arrival_time and request.arrival_time.date() == day:
            earliest = ceil_dt(
                request.arrival_time + timedelta(minutes=config.arrival_buffer_minutes)
            )
            start = max(start, earliest)

        if index == len(dates) - 1 and request.departure_time and request.departure_time.date() == day:
            latest = floor_dt(
                request.departure_time - timedelta(minutes=config.departure_buffer_minutes)
            )
            end = min(end, latest)

        windows.append(DayWindow(start=start, end=end))
    return windows


def is_closed(poi: Poi, day: date) -> bool:
    """判断景点在给定日期是否闭馆（closed_days 用 0=周一）。"""
    return day.weekday() in poi.closed_days


def is_must_visit(poi: Poi, request: TripRequest) -> bool:
    """必去项匹配：id 或名称任一命中都算，忽略大小写和首尾空格。"""
    keys = {item.strip().lower() for item in request.must_visit if item.strip()}
    return poi.id.lower() in keys or poi.name.strip().lower() in keys


def poi_priority(poi: Poi, request: TripRequest, rainy: bool) -> float:
    """优先级越高越值得排。评分参与计算，但必去项和偏好标签权重更高。"""
    value = poi.rating * 4
    if is_must_visit(poi, request):
        value += 40
    matched = set(poi.tags) & {tag.strip() for tag in request.preferences if tag.strip()}
    value += 8 * len(matched)
    if rainy:
        value += 25 if poi.indoor else -30
    if not poi.verified:
        value -= 1
    return value


def centroid(pois: list[Poi]) -> GeoPoint:
    """一组 POI 的经纬度质心；空集合返回 (0,0) 作为“未配置”哨兵。"""
    if not pois:
        return GeoPoint(lat=0, lng=0)
    return GeoPoint(
        lat=sum(poi.location.lat for poi in pois) / len(pois),
        lng=sum(poi.location.lng for poi in pois) / len(pois),
    )


def cluster_pois(
    pois: list[Poi],
    *,
    days: int,
    caps: list[int],
    dates: list[date],
    request: TripRequest,
    weather_by_date: dict[date, DayWeather] | None = None,
) -> list[list[Poi]]:
    """确定性最远点聚类 + 容量分配。

    不引入随机性，保证同样输入得到同样行程，便于测试与复现。
    """
    weather_by_date = weather_by_date or {}
    if days <= 0:
        return []
    if days == 1:
        return [list(pois)]

    # 整段行程都闭馆的 POI 直接剔除，避免占候选名额
    usable = [poi for poi in pois if not all(is_closed(poi, day) for day in dates)]
    if not usable:
        return [[] for _ in range(days)]

    def priority(poi: Poi, day: date) -> float:
        """按目标日期的天气计算候选优先级（雨天会改变室内/室外权重）。"""
        return poi_priority(poi, request, bool(weather_by_date.get(day) and weather_by_date[day].is_rain))

    def rainy_day(index: int) -> bool:
        """判断第 index 天是否雨天；越界按非雨天处理。"""
        if index >= len(dates):
            return False
        weather = weather_by_date.get(dates[index])
        return bool(weather and weather.is_rain)

    def weighted_distance(poi: Poi, center: GeoPoint, index: int) -> float:
        """雨天把室内 POI 往当天拉、室外 POI 往外推。"""
        distance = haversine_km(poi.location, center)
        if rainy_day(index):
            distance *= 0.55 if poi.indoor else 1.45
        return distance

    # 种子：评分最高的必去项优先，其余用最远点采样保证片区分散
    first = max(usable, key=lambda poi: priority(poi, dates[0]) + (100 if is_must_visit(poi, request) else 0))
    seeds = [first]
    while len(seeds) < min(days, len(usable)):
        remaining = [poi for poi in usable if poi not in seeds]
        if not remaining:
            break
        seeds.append(
            max(
                remaining,
                key=lambda poi: min(haversine_km(poi.location, seed.location) for seed in seeds),
            )
        )

    # k-means 迭代：比「种子 + 就近分配」更能形成紧凑片区
    centers = [seed.location for seed in seeds]
    centers.extend([seeds[-1].location] * (days - len(centers)))
    assignments: list[int] = []
    for _ in range(10):
        assignments = [
            min(range(days), key=lambda index: weighted_distance(poi, centers[index], index))
            for poi in usable
        ]
        moved = False
        for index in range(days):
            members = [poi for poi, assigned in zip(usable, assignments) if assigned == index]
            new_center = centroid(members) if members else centers[index]
            if haversine_km(new_center, centers[index]) > 0.05:
                moved = True
            centers[index] = new_center
        if not moved:
            break

    # 容量分配：低优先级候选在满员时直接放弃，而不是硬塞进远郊簇破坏地理纯度
    clusters: list[list[Poi]] = [[] for _ in range(days)]
    ordered = sorted(
        zip(usable, assignments),
        key=lambda pair: priority(pair[0], dates[0]),
        reverse=True,
    )
    for poi, _ in ordered:
        order = sorted(range(days), key=lambda index: weighted_distance(poi, centers[index], index))
        placed = False
        for index in order:
            if len(clusters[index]) < caps[index]:
                clusters[index].append(poi)
                placed = True
                break
        if not placed and is_must_visit(poi, request):
            clusters[order[0]].append(poi)

    # 空簇从最大簇借一个离自己中心最近的点，避免某天完全没内容
    for index in range(days):
        if clusters[index]:
            continue
        donors = sorted(range(days), key=lambda j: len(clusters[j]), reverse=True)
        for donor in donors:
            if len(clusters[donor]) <= 1:
                continue
            moved = min(
                clusters[donor],
                key=lambda poi: weighted_distance(poi, centers[index], index),
            )
            clusters[donor].remove(moved)
            clusters[index].append(moved)
            break

    clusters = avoid_closed_days(clusters, dates)
    clusters = optimize_clusters(clusters, caps, dates, centroid(usable))
    # 局部交换可能再次引入闭馆日，最后再修一次
    return avoid_closed_days(clusters, dates)


def cluster_travel_cost(cluster: list[Poi], anchor: GeoPoint) -> float:
    """用最近邻路径长度近似一个片区的日内通行成本。"""
    if not cluster:
        return 0.0
    remaining = list(cluster)
    current = anchor
    total = 0.0
    while remaining:
        nearest = min(remaining, key=lambda poi: haversine_km(current, poi.location))
        total += haversine_km(current, nearest.location)
        current = nearest.location
        remaining.remove(nearest)
    return total


def optimize_clusters(
    clusters: list[list[Poi]],
    caps: list[int],
    dates: list[date],
    anchor: GeoPoint,
) -> list[list[Poi]]:
    """局部移动优化：把 POI 挪到另一天若能降低两天总通行距离，就挪。

    k-means 只保证「离簇中心近」，不保证「一天内动线短」。
    这一步用最近邻路径成本做局部搜索，通常能消掉明显的跨区折返。
    """
    for _ in range(20):
        improved = False
        # 1) 单点移动：源簇留至少一个点，目标簇不能超容量
        for source in range(len(clusters)):
            if len(clusters[source]) <= 1:
                continue
            for poi in list(clusters[source]):
                for target in range(len(clusters)):
                    if target == source or len(clusters[target]) >= caps[target]:
                        continue
                    if target < len(dates) and is_closed(poi, dates[target]):
                        continue
                    before = (
                        cluster_travel_cost(clusters[source], anchor)
                        + cluster_travel_cost(clusters[target], anchor)
                    )
                    clusters[source].remove(poi)
                    clusters[target].append(poi)
                    after = (
                        cluster_travel_cost(clusters[source], anchor)
                        + cluster_travel_cost(clusters[target], anchor)
                    )
                    if after + 1e-6 < before:
                        improved = True
                        break
                    clusters[target].remove(poi)
                    clusters[source].append(poi)
                if improved:
                    break
            if improved:
                break
        if improved:
            continue

        # 2) 两天交换：容量不变，专门解决「西边的点和东边的点被塞进同一天」
        for left in range(len(clusters)):
            for right in range(left + 1, len(clusters)):
                for a in list(clusters[left]):
                    for b in list(clusters[right]):
                        if left < len(dates) and is_closed(b, dates[left]):
                            continue
                        if right < len(dates) and is_closed(a, dates[right]):
                            continue
                        before = (
                            cluster_travel_cost(clusters[left], anchor)
                            + cluster_travel_cost(clusters[right], anchor)
                        )
                        clusters[left].remove(a)
                        clusters[right].remove(b)
                        clusters[left].append(b)
                        clusters[right].append(a)
                        after = (
                            cluster_travel_cost(clusters[left], anchor)
                            + cluster_travel_cost(clusters[right], anchor)
                        )
                        if after + 1e-6 < before:
                            improved = True
                            break
                        clusters[left].remove(b)
                        clusters[right].remove(a)
                        clusters[left].append(a)
                        clusters[right].append(b)
                    if improved:
                        break
                if improved:
                    break
            if improved:
                break
        if not improved:
            break
    return clusters


def avoid_closed_days(clusters: list[list[Poi]], dates: list[date]) -> list[list[Poi]]:
    """把落在闭馆日的 POI 与其他天可交换的 POI 对调。

    例：故宫周一闭馆，如果被分到周一，就与周二一个非闭馆点交换。
    交换不可行时保留原状，由调度器跳过并给出 warning。
    """
    for index, cluster in enumerate(clusters):
        if index >= len(dates):
            break
        for poi in list(cluster):
            if not is_closed(poi, dates[index]):
                continue
            swapped = False
            for other_index, other_cluster in enumerate(clusters):
                if other_index == index:
                    continue
                for other in list(other_cluster):
                    if is_closed(poi, dates[other_index]):
                        continue
                    if is_closed(other, dates[index]):
                        continue
                    cluster.remove(poi)
                    other_cluster.remove(other)
                    cluster.append(other)
                    other_cluster.append(poi)
                    swapped = True
                    break
                if swapped:
                    break
    return clusters


def ensure_rain_indoor(
    clusters: list[list[Poi]],
    dates: list[date],
    weather_by_date: dict[date, DayWeather],
) -> list[list[Poi]]:
    """雨天日至少保证有 2 个室内候选，避免当天全是室外景点。

    日内调度只能决定顺序，决定不了「当天有哪些候选」；
    所以雨天约束必须在这里就进入分天结果。
    """
    for index, day in enumerate(dates):
        weather = weather_by_date.get(day)
        if not weather or not weather.is_rain:
            continue
        target = min(2, len(clusters[index]))
        indoor = [poi for poi in clusters[index] if poi.indoor]
        if len(indoor) >= target:
            continue

        reached = False
        for outdoor in [poi for poi in clusters[index] if not poi.indoor]:
            if outdoor not in clusters[index]:
                continue
            for other_index, other_cluster in enumerate(clusters):
                if other_index == index:
                    continue
                for candidate in [poi for poi in other_cluster if poi.indoor]:
                    if is_closed(candidate, day):
                        continue
                    if is_closed(outdoor, dates[other_index]):
                        continue
                    clusters[index] = [poi for poi in clusters[index] if poi is not outdoor]
                    other_cluster[:] = [poi for poi in other_cluster if poi is not candidate]
                    clusters[index].append(candidate)
                    other_cluster.append(outdoor)
                    indoor.append(candidate)
                    break
                if len(indoor) >= target:
                    reached = True
                    break
            if reached or len(indoor) >= target:
                break
    return clusters


def order_clusters_by_center(
    clusters: list[list[Poi]],
    *,
    center: GeoPoint,
) -> list[list[Poi]]:
    """把市中心片区放首日（到达后少折腾），远郊片区放中间日。"""
    non_empty = [cluster for cluster in clusters if cluster]
    empty = [cluster for cluster in clusters if not cluster]
    non_empty.sort(key=lambda cluster: haversine_km(centroid(cluster), center))
    return non_empty + empty


def schedule_day(
    *,
    day_date: date,
    window: DayWindow,
    pois: list[Poi],
    anchor: GeoPoint,
    request: TripRequest,
    weather: DayWeather | None,
    config: PlannerConfig,
) -> DayPlan:
    """在一天的时间窗内贪心插入景点与餐食。"""
    warnings: list[str] = []
    if not window.valid:
        warnings.append(f"{day_date} 可用时间窗不足（{hhmm(window.start)}–{hhmm(window.end)}），未安排行程。")
        return DayPlan(
            date=day_date,
            window_start=window.start,
            window_end=window.end,
            warnings=warnings,
        )

    rainy = bool(weather and weather.is_rain)
    remaining = [poi for poi in pois if not is_closed(poi, day_date)]
    for poi in pois:
        if is_closed(poi, day_date):
            warnings.append(f"{poi.name} 在 {day_date.strftime('%m-%d')} 闭馆，已跳过。")

    items: list[PlanItem] = []
    cursor = window.start
    current = anchor
    lunch_done = False
    dinner_done = False
    lunch_from = at(day_date, config.lunch_from)
    lunch_until = at(day_date, config.lunch_until)
    dinner_from = at(day_date, config.dinner_from)
    dinner_until = at(day_date, config.dinner_until)

    def add_meal(title: str, minutes: int, area: str | None, start: datetime | None = None) -> None:
        """插入一个餐食格；start 为空时从当前游标开始。"""
        nonlocal cursor
        begin = start or cursor
        end = begin + timedelta(minutes=minutes)
        items.append(
            PlanItem(
                kind="meal",
                title=title,
                area=area,
                start=begin,
                end=end,
                note="留出用餐时段，就近商圈自行选择，不含具体餐厅推荐。",
            )
        )
        cursor = max(cursor, end)

    # 取最近一个带片区的 item 作为用餐商圈；没有则退回住宿片区
    last_area = lambda: next((item.area for item in reversed(items) if item.area), request.hotel_area)

    while remaining:
        if not lunch_done:
            lunch_start = max(cursor, lunch_from)
            if (
                lunch_start < lunch_until
                and lunch_start <= cursor + timedelta(minutes=30)
                and window.end >= lunch_start + timedelta(minutes=config.lunch_minutes)
            ):
                area = last_area()
                add_meal(f"午餐 · {area or '就近商圈'}", config.lunch_minutes, area, start=lunch_start)
                lunch_done = True
                continue
            if cursor >= lunch_until:
                lunch_done = True

        if not dinner_done:
            dinner_start = max(cursor, dinner_from)
            if (
                dinner_start < dinner_until
                and dinner_start <= cursor + timedelta(minutes=30)
                and window.end >= dinner_start + timedelta(minutes=config.dinner_minutes)
            ):
                area = last_area()
                add_meal(f"晚餐 · {area or '就近商圈'}", config.dinner_minutes, area, start=dinner_start)
                dinner_done = True
                continue
            if cursor >= dinner_until:
                dinner_done = True

        best_poi: Poi | None = None
        best_score = float("inf")
        best_plan: tuple[datetime, datetime, int, float, str, float] | None = None

        for poi in remaining:
            # 计算从当前点到候选点的通行耗时与预计到达时刻
            travel = estimate_travel(current, poi.location)
            arrive = cursor + timedelta(minutes=travel.minutes)
            # 未开门则等待；等待超过阈值直接放弃，避免一天卡在一个点上
            open_dt = cursor if is_all_day(poi.open_time, poi.close_time) else at(day_date, poi.open_time)
            close_dt = close_at(day_date, poi.open_time, poi.close_time)
            start = max(arrive, open_dt)
            wait_minutes = int((start - arrive).total_seconds() // 60)
            if wait_minutes > config.max_wait_minutes:
                continue

            # 建议时长必须放得下，且不能超过闭馆时间/当日时间窗
            end = start + timedelta(minutes=poi.recommended_minutes)
            if end > close_dt or end > window.end:
                continue

            # 综合成本：通行 + 等待惩罚 - 景点优先级（必去/偏好/雨天室内）
            score = travel.minutes + wait_minutes * 0.6 - poi_priority(poi, request, rainy)
            if score < best_score:
                best_score = score
                best_poi = poi
                best_plan = (start, end, travel.minutes, travel.distance_km, travel.mode, travel.cost)

        if best_poi is None or best_plan is None:
            break

        start, end, minutes, distance, mode, travel_cost = best_plan
        items.append(
            PlanItem(
                kind="sight",
                title=best_poi.name,
                poi_id=best_poi.id,
                area=best_poi.area,
                start=start,
                end=end,
                travel_from_prev_minutes=minutes,
                travel_distance_km=distance,
                travel_mode=mode,
                travel_cost=travel_cost,
                ticket_price=best_poi.ticket_price,
                note=best_poi.description,
            )
        )
        cursor = end
        current = best_poi.location
        remaining.remove(best_poi)

    # 当天提前结束时，只在仍处于合理用餐窗口时补餐，避免 16:00 吃午饭这种怪事
    if items and not lunch_done:
        lunch_start = max(cursor, lunch_from)
        if lunch_start < lunch_until and window.end >= lunch_start + timedelta(minutes=config.lunch_minutes):
            area = last_area()
            add_meal(f"午餐 · {area or '就近商圈'}", config.lunch_minutes, area, start=lunch_start)
    if items and not dinner_done:
        dinner_start = max(cursor, dinner_from)
        if dinner_start + timedelta(minutes=config.dinner_minutes) <= window.end:
            area = last_area()
            gap = dinner_start - cursor
            if timedelta(minutes=30) < gap <= timedelta(hours=2):
                items.append(
                    PlanItem(
                        kind="rest",
                        title="自由活动 / 返回住宿片区",
                        area=area,
                        start=cursor,
                        end=dinner_start,
                        note="可回酒店休息，或在附近商圈自由活动。",
                    )
                )
            add_meal(f"晚餐 · {area or '就近商圈'}", config.dinner_minutes, area, start=dinner_start)

    unscheduled = [poi.name for poi in remaining if not is_closed(poi, day_date)]
    if unscheduled:
        warnings.append("当天时间不足，未安排：" + "、".join(unscheduled[:4]))

    total_travel = round(sum(item.travel_distance_km for item in items), 2)
    sight_minutes = sum(item.duration_minutes for item in items if item.kind == "sight")
    return DayPlan(
        date=day_date,
        window_start=window.start,
        window_end=window.end,
        items=items,
        total_travel_km=total_travel,
        total_sight_minutes=sight_minutes,
        warnings=warnings,
    )
