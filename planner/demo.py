# -*- Coding:UTF-8 -*- #
"""命令行演示：不依赖 LLM、不依赖外部 API，直接跑通一份完整行程。

用法：
    .venv/Scripts/python.exe -m planner.demo --city 北京 --days 3 --budget 3000
    .venv/Scripts/python.exe -m planner.demo --city 上海 --days 2 --json
    .venv/Scripts/python.exe -m planner.demo --city 成都 --days 3 --rain-day 2
"""
from __future__ import annotations

import argparse
import sys
from datetime import date, datetime, timedelta

from .engine import ItineraryPlanner
from .formatting import itinerary_to_json, itinerary_to_text
from .models import DayWeather, IntercityPlan, TripRequest


def _parse_dt(value: str | None) -> datetime | None:
    """解析命令行传入的“YYYY-MM-DD HH:MM”，空值返回 None。"""
    if not value:
        return None
    return datetime.strptime(value, "%Y-%m-%d %H:%M")


def build_parser() -> argparse.ArgumentParser:
    """构造演示脚本的命令行参数解析器。"""
    parser = argparse.ArgumentParser(description="SmartVoyage 行程规划引擎演示")
    parser.add_argument("--city", default="北京")
    parser.add_argument("--days", type=int, default=3)
    parser.add_argument("--start", default=date.today().isoformat())
    parser.add_argument("--budget", type=float, default=3000)
    parser.add_argument("--travelers", type=int, default=1)
    parser.add_argument("--prefer", nargs="*", default=["历史", "建筑"])
    parser.add_argument("--must", nargs="*", default=[])
    parser.add_argument("--pace", default="normal", choices=["relaxed", "normal", "packed"])
    parser.add_argument("--arrive", help="到达时刻，格式 2026-12-20 08:00")
    parser.add_argument("--depart", help="离开时刻，格式 2026-12-22 18:00")
    parser.add_argument("--rain-day", type=int, default=0, help="把第 N 天设为雨天（1 起）")
    parser.add_argument("--json", action="store_true", help="输出结构化 JSON")
    return parser


def main(argv: list[str] | None = None) -> int:
    """跑一份完整行程并打印文本或 JSON，返回进程退出码。"""
    # Windows 控制台默认 GBK，输出 ¥ / 中文标点时容易炸；显式切到 UTF-8
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    args = build_parser().parse_args(argv)
    start = date.fromisoformat(args.start)

    # 演示模式只构造一天雨天，用于观察室内优先与指标变化
    weather = []
    if 1 <= args.rain_day <= args.days:
        weather.append(
            DayWeather(
                date=start + timedelta(days=args.rain_day - 1),
                condition="小雨",
                is_rain=True,
                temp_high=12,
                temp_low=6,
                source="demo",
            )
        )

    arrival = _parse_dt(args.arrive)
    departure = _parse_dt(args.depart)
    intercity = IntercityPlan(
        mode="train" if arrival or departure else "none",
        summary="示例城际车次（真实场景由 12306 / 飞常准结果注入）" if arrival or departure else "",
        arrival_time=arrival,
        departure_time=departure,
        cost=0,
    )

    request = TripRequest(
        city=args.city,
        start_date=start,
        days=args.days,
        budget=args.budget,
        travelers=args.travelers,
        preferences=args.prefer,
        must_visit=args.must,
        pace=args.pace,
        arrival_time=arrival,
        departure_time=departure,
    )

    itinerary = ItineraryPlanner().plan(request, weather=weather, intercity=intercity)
    print(itinerary_to_json(itinerary) if args.json else itinerary_to_text(itinerary))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
