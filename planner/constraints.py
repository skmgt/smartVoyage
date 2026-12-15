# -*- Coding:UTF-8 -*- #
"""规则化校验与指标计算。

这一层是「让 LLM 不许编」的兜底：
行程生成后逐条检查开放时间、闭馆日、时间窗、重叠、必去项、雨天室内匹配和预算。
指标全部可自动计算，后续跑 50 条测试需求即可聚合成评测报告。
"""
from __future__ import annotations

from datetime import date

from .models import BudgetBreakdown, DayPlan, DayWeather, PlanMetrics, TripRequest
from .poi_repo import PoiRepository
from .settings import PlannerConfig
from .timeutil import at, close_at, is_all_day


def evaluate(
    days: list[DayPlan],
    request: TripRequest,
    budget: BudgetBreakdown,
    weather_by_date: dict[date, DayWeather],
    config: PlannerConfig,
    repo: PoiRepository,
) -> PlanMetrics:
    """对生成的行程做规则校验并计算评测指标。

    统计口径：
    - open_time_conflicts：越出时间窗、item 重叠、闭馆日、未知 POI 都计入；
    - must_visit_missing：必去项按 id/名称匹配后仍未出现；
    - rain_day_outdoor_sights：雨天安排了多少个室外景点；
    - constraint_score：从 1.0 开始按上述问题扣分，0 表示完全不可用。
    """
    conflicts = 0
    total_sights = 0
    rain_outdoor = 0
    # 用 id 和小写名称同时记录，兼容 must_visit 的两种写法
    used_keys: set[str] = set()

    for day in days:
        sights = [item for item in day.items if item.kind == "sight"]
        total_sights += len(sights)

        # 1) 每一格都不能越出当天可用时间窗
        for item in day.items:
            if item.start < day.window_start or item.end > day.window_end:
                conflicts += 1

        # 2) 相邻 item 不允许时间重叠
        for previous, current in zip(day.items, day.items[1:]):
            if current.start < previous.end:
                conflicts += 1

        # 3) 景点还要满足闭馆日与开放时间；雨天室外景点单独计数
        weather = weather_by_date.get(day.date)
        for item in sights:
            used_keys.add((item.poi_id or "").lower())
            used_keys.add(item.title.strip().lower())

            poi = repo.get(item.poi_id) if item.poi_id else None
            if poi is None:
                conflicts += 1
                continue
            if day.date.weekday() in poi.closed_days:
                conflicts += 1
            if not is_all_day(poi.open_time, poi.close_time):
                open_dt = at(day.date, poi.open_time)
                close_dt = close_at(day.date, poi.open_time, poi.close_time)
                if item.start < open_dt or item.end > close_dt:
                    conflicts += 1
            if weather and weather.is_rain and not poi.indoor:
                rain_outdoor += 1

    missing = [
        must for must in request.must_visit
        if must.strip().lower() not in used_keys
    ]

    # 单日活动跨度超过 overload_minutes 视为过载；预算偏差用比例而非绝对值
    overload_days = sum(
        1 for day in days if day.active_minutes > config.overload_minutes
    )
    max_daily = max((day.active_minutes for day in days), default=0)
    budget_ratio = (
        round(budget.total / request.budget, 3)
        if request.budget and request.budget > 0
        else None
    )

    score = 1.0
    if request.must_visit:
        score -= 0.35 * len(missing) / len(request.must_visit)
    score -= min(0.3, 0.1 * conflicts)
    score -= min(0.2, 0.1 * overload_days)
    if request.budget and budget.delta > 0:
        score -= min(0.25, budget.delta / request.budget * 0.5)
    score -= min(0.1, 0.03 * rain_outdoor)
    if total_sights == 0:
        score = 0.0
    score = round(max(0.0, min(1.0, score)), 3)

    return PlanMetrics(
        total_sights=total_sights,
        open_time_conflicts=conflicts,
        must_visit_missing=missing,
        total_travel_km=round(sum(day.total_travel_km for day in days), 2),
        max_daily_minutes=max_daily,
        overload_days=overload_days,
        budget_total=budget.total,
        budget_delta=budget.delta,
        budget_ratio=budget_ratio,
        rain_day_outdoor_sights=rain_outdoor,
        constraint_score=score,
    )


def collect_warnings(
    days: list[DayPlan],
    metrics: PlanMetrics,
    budget: BudgetBreakdown,
) -> list[str]:
    """把每天的问题汇总到行程级，前端只需要展示一个 warnings 列表。"""
    warnings: list[str] = []
    for day in days:
        warnings.extend(day.warnings)
    if metrics.must_visit_missing:
        warnings.append("必去项未能全部安排：" + "、".join(metrics.must_visit_missing))
    if budget.budget and budget.delta > 0:
        warnings.append(f"估算总花费超出预算 ¥{budget.delta:.0f}。")
    if metrics.total_sights == 0:
        warnings.append("没有排入任何景点，请放宽日期、预算或偏好。")
    return list(dict.fromkeys(warnings))
