# -*- Coding:UTF-8 -*- #
"""预算估算与调整建议。

输出必须是「可解释的分项」，而不是一个总数：
用户问「为什么超预算」时，要能指出是住宿、门票还是城际交通。
"""
from __future__ import annotations

from collections import Counter
from math import ceil

from .models import BudgetBreakdown, DayPlan, IntercityPlan, TripRequest
from .settings import PlannerConfig


def build_budget(
    days: list[DayPlan],
    request: TripRequest,
    intercity: IntercityPlan,
    config: PlannerConfig,
) -> BudgetBreakdown:
    """按行程实际内容估算预算，并给出可解释的调整建议。

    口径：
    - 门票/城际按人数乘；
    - 住宿按“间/晚”估算，2 人一间；
    - 餐饮按“人/天”；
    - 市内交通按车/次估算，不乘人数。
    """
    # 从所有 DayPlan 中摊平出景点格，门票只统计真正排进行程的景点
    sights = [item for day in days for item in day.items if item.kind == "sight"]
    tickets = sum(item.ticket_price for item in sights) * request.travelers

    # N 天行程通常住 N-1 晚；2 人一间，向上取整
    nights = max(0, request.days - 1)
    rooms = max(1, ceil(request.travelers / 2))
    lodging = config.lodging_tiers[request.lodging_level] * nights * rooms
    meals = config.meal_tiers[request.meal_level] * request.days * request.travelers
    # 市内交通按「一车/一次」估算，不再乘人数；公交场景会有少量高估，可接受
    local_transport = sum(item.travel_cost for day in days for item in day.items)
    intercity_cost = intercity.cost * request.travelers

    total = tickets + lodging + meals + local_transport + intercity_cost
    per_person = total / request.travelers
    # delta > 0 表示超出预算；未填预算时为 0
    delta = round(total - request.budget, 2) if request.budget else 0

    # 用景点出现最多的片区推荐住宿区域，解释“为什么住这里”
    area_counter = Counter(item.area for item in sights if item.area)
    lodging_area = area_counter.most_common(1)[0][0] if area_counter else request.hotel_area
    lodging_note = (
        f"建议住在 {lodging_area} 附近：多数景点集中在该片区，可减少每日通勤。"
        if lodging_area
        else "未能从行程中推断住宿片区，建议住在地铁换乘方便的中心区域。"
    )

    suggestions: list[str] = []
    if request.budget:
        if delta > 0:
            suggestions.append(f"当前估算超出预算 ¥{delta:.0f}，可优先调整住宿档位或减少付费景点。")
        else:
            suggestions.append(f"估算在预算内，余量约 ¥{-delta:.0f}。")

    if request.lodging_level != "budget" and nights > 0:
        cheaper = config.lodging_tiers["budget"]
        saving = (config.lodging_tiers[request.lodging_level] - cheaper) * nights * rooms
        suggestions.append(f"住宿降为经济档（约 ¥{cheaper:.0f}/间/晚）可省约 ¥{saving:.0f}。")

    if request.meal_level != "budget":
        cheaper = config.meal_tiers["budget"]
        saving = (config.meal_tiers[request.meal_level] - cheaper) * request.days * request.travelers
        suggestions.append(f"餐饮降为简餐档（约 ¥{cheaper:.0f}/人/天）可省约 ¥{saving:.0f}。")

    if tickets > 0 and total > 0 and tickets / total >= 0.25:
        suggestions.append(f"门票支出 ¥{tickets:.0f}，占比较高，可替换 1–2 个付费景点为免费街区/公园。")

    if nights == 0:
        suggestions.append("当天往返，未计入住宿费用。")

    return BudgetBreakdown(
        tickets=round(tickets, 2),
        intercity=round(intercity_cost, 2),
        lodging=round(lodging, 2),
        meals=round(meals, 2),
        local_transport=round(local_transport, 2),
        total=round(total, 2),
        per_person=round(per_person, 2),
        budget=request.budget,
        delta=delta,
        lodging_area=lodging_area,
        lodging_note=lodging_note,
        suggestions=suggestions,
    )
