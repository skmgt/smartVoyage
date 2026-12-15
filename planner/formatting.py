# -*- Coding:UTF-8 -*- #
"""把结构化行程渲染成人类可读文本。

注意：这不是让 LLM 自由发挥，而是模板化渲染。
真正给用户的自然语言说明可以再让 LLM 润色，但必须基于这份已校验的结构。
"""
from __future__ import annotations

import json

from .models import Itinerary

_WEEKDAYS = "一二三四五六日"
_MODE = {"walk": "步行", "transit": "公交/地铁", "taxi": "打车"}


def itinerary_to_json(itinerary: Itinerary) -> str:
    """把行程序列化成缩进 2 的 JSON，便于命令行调试与接口返回。"""
    return json.dumps(itinerary.to_dict(), ensure_ascii=False, indent=2)


def itinerary_to_text(itinerary: Itinerary) -> str:
    """模板化渲染行程文本。

    不使用 LLM，保证输出与 Itinerary 中的数字完全一致；
    如果需要更自然的语气，可在下游对这段文本再做一次润色。
    """
    request = itinerary.request
    lines = [
        f"{itinerary.city} {itinerary.days} 天行程",
        f"{itinerary.start_date} ~ {itinerary.end_date}　"
        f"{request.travelers} 人　节奏：{request.pace}　版本：v{itinerary.version}",
    ]
    if itinerary.intercity.summary:
        lines.append(f"城际交通：{itinerary.intercity.summary}")

    for index, day in enumerate(itinerary.days_plan, 1):
        lines.append(
            f"\nDay {index}　{day.date}　周{_WEEKDAYS[day.date.weekday()]}　"
            f"可用 {day.window_start:%H:%M}–{day.window_end:%H:%M}"
        )
        if not day.items:
            lines.append("  （无安排）")
        for item in day.items:
            travel = ""
            if item.kind == "sight" and item.travel_from_prev_minutes:
                travel = (
                    f"　← {_MODE.get(item.travel_mode or '', '通行')} "
                    f"{item.travel_from_prev_minutes} 分钟 / {item.travel_distance_km} km"
                )
            price = f"　门票 ¥{item.ticket_price:.0f}" if item.ticket_price else ""
            lines.append(
                f"  {item.start:%H:%M}–{item.end:%H:%M}　{item.title}{price}{travel}"
            )
        if day.total_travel_km:
            lines.append(f"  当日通行约 {day.total_travel_km} km")

    budget = itinerary.budget
    lines.extend(
        [
            "\n预算估算",
            f"  门票 ¥{budget.tickets:.0f}　城际 ¥{budget.intercity:.0f}　"
            f"住宿 ¥{budget.lodging:.0f}　餐饮 ¥{budget.meals:.0f}　"
            f"市内交通 ¥{budget.local_transport:.0f}",
            f"  合计 ¥{budget.total:.0f}（人均 ¥{budget.per_person:.0f}）",
        ]
    )
    if budget.budget:
        sign = "超出" if budget.delta > 0 else "余量"
        lines.append(f"  预算 ¥{budget.budget:.0f}，{sign} ¥{abs(budget.delta):.0f}")
    if budget.lodging_note:
        lines.append(f"  住宿建议：{budget.lodging_note}")

    metrics = itinerary.metrics
    lines.extend(
        [
            "\n约束校验",
            f"  景点 {metrics.total_sights} 个　时间冲突 {metrics.open_time_conflicts} 个　"
            f"总通行 {metrics.total_travel_km} km　最长单日 {metrics.max_daily_minutes} 分钟",
            f"  约束满足评分 {metrics.constraint_score:.2f}",
        ]
    )
    if metrics.must_visit_missing:
        lines.append("  未安排必去项：" + "、".join(metrics.must_visit_missing))

    if itinerary.warnings:
        lines.append("\n提示")
        for warning in itinerary.warnings:
            lines.append(f"  - {warning}")

    if itinerary.data_note:
        lines.append(f"\n数据说明：{itinerary.data_note}")
    return "\n".join(lines)
