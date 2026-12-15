# -*- Coding:UTF-8 -*- #
"""时间解析与取整工具。

规划器内部统一用 naive datetime，所有边界都来自本地日期 + HH:MM。
"""
from __future__ import annotations

from datetime import date, datetime, time, timedelta


def parse_hhmm(value: str) -> time:
    """"08:30" -> time(8, 30)；允许 "24:00" 表示当天结束。"""
    hour_text, minute_text = (value or "").strip().split(":")
    hour, minute = int(hour_text), int(minute_text)
    if hour == 24 and minute == 0:
        return time(0, 0)
    return time(hour, minute)


def at(day: date, hhmm: str) -> datetime:
    """把“日期 + HH:MM”组合成 naive datetime。"""
    return datetime.combine(day, parse_hhmm(hhmm))


def is_all_day(open_time: str, close_time: str) -> bool:
    """00:00–00:00 约定为全天开放，调度时不做开门等待与闭馆检查。"""
    return parse_hhmm(open_time) == time(0, 0) and parse_hhmm(close_time) == time(0, 0)


def close_at(day: date, poi_open: str, poi_close: str) -> datetime:
    """闭馆时间。close <= open 视为跨夜（如夜市 18:00-23:30 不跨夜，18:00-02:00 跨夜）。"""
    open_dt = at(day, poi_open)
    close_dt = at(day, poi_close)
    if is_all_day(poi_open, poi_close):
        return open_dt + timedelta(days=1)
    if close_dt <= open_dt:
        close_dt += timedelta(days=1)
    return close_dt


def ceil_to(day: date, hhmm: str, step_minutes: int = 15) -> datetime:
    """向上取整到 step 分钟，避免 09:07 这种排班。"""
    base = at(day, hhmm)
    return ceil_dt(base, step_minutes)


def floor_dt(value: datetime, step_minutes: int = 15) -> datetime:
    """向下取整到 step 分钟，同时清掉秒和微秒，便于生成整点排班。"""
    discarded = value.minute % step_minutes
    return value - timedelta(minutes=discarded, seconds=value.second, microseconds=value.microsecond)


def ceil_dt(value: datetime, step_minutes: int = 15) -> datetime:
    """向上取整到 step 分钟；已经是整点则保持不变。"""
    floored = floor_dt(value, step_minutes)
    return floored if floored == value else floored + timedelta(minutes=step_minutes)


def hhmm(value: datetime) -> str:
    """格式化为 HH:MM，用于日志与 warning 文案。"""
    return value.strftime("%H:%M")


def date_range(start: date, days: int) -> list[date]:
    """生成从 start 开始、长度为 days 的连续日期列表。"""
    return [date.fromordinal(start.toordinal() + offset) for offset in range(days)]
