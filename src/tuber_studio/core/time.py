"""Shared business-day, temporal formatting, and schedule timezone helpers."""

import datetime as dt
import math
import time
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

WEEKDAY_LABELS = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")
COARSE_PERIOD_BANDS: tuple[tuple[int, int, str, str], ...] = (
    (5, 9, "早上", "morning"),
    (9, 12, "上午", "morning"),
    (12, 14, "中午", "afternoon"),
    (14, 17, "下午", "afternoon"),
    (17, 19, "傍晚", "evening"),
    (19, 23, "晚上", "evening"),
    (23, 24, "深夜", "night"),
    (0, 5, "深夜", "night"),
)


def safe_zone(tz_name: str | None) -> tuple[Any, str]:
    """Resolve an IANA timezone safely, falling back to Asia/Taipei or UTC."""
    name = str(tz_name or "Asia/Taipei").strip() or "Asia/Taipei"
    try:
        return ZoneInfo(name), name
    except Exception:
        try:
            return ZoneInfo("Asia/Taipei"), "Asia/Taipei"
        except Exception:
            return dt.UTC, "UTC"


def coarse_period_for_hour(hour: int) -> tuple[str, str]:
    """Return ``(coarse_period_label, beat_key)`` without minute-level granularity."""
    normalized = int(hour) % 24
    for start_h, end_h, label, beat_key in COARSE_PERIOD_BANDS:
        if start_h <= normalized < end_h:
            return label, beat_key
    return "深夜", "night"


def _parse_unix_ts(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, dt.datetime):
        ts = value.timestamp()
    else:
        try:
            ts = float(value)
        except (TypeError, ValueError):
            return None
    return ts if math.isfinite(ts) and ts > 0 else None


def format_relative_elapsed(
    ts: float | int | dt.datetime | None,
    *,
    now: float | dt.datetime | None = None,
    tz_name: str = "Asia/Taipei",
    include_hm: bool = True,
) -> str:
    """Format a unix timestamp as concise Chinese relative elapsed time."""
    target_ts = _parse_unix_ts(ts)
    if target_ts is None:
        return ""
    zone, _ = safe_zone(tz_name)
    if isinstance(now, dt.datetime):
        now_ts = now.timestamp()
    elif now is not None:
        parsed_now = _parse_unix_ts(now)
        if parsed_now is None:
            return ""
        now_ts = parsed_now
    else:
        now_ts = dt.datetime.now(zone).timestamp()

    delta = now_ts - target_ts
    if delta < -60:
        return ""
    delta = max(0.0, delta)
    if delta < 120:
        return "刚刚"
    if delta < 3600:
        return f"{int(delta // 60)}分钟前"
    if delta < 86400:
        hours = int(delta // 3600)
        minutes = int((delta % 3600) // 60)
        if hours < 6 and minutes > 0:
            return f"{hours}小时{minutes}分钟前"
        return f"{hours}小时前"
    local_dt = dt.datetime.fromtimestamp(target_ts, tz=zone)
    days = int(delta // 86400)
    if days < 7:
        hours = int((delta % 86400) // 3600)
        hour_part = f"{hours}小时" if hours > 0 else ""
        date_fmt = "%Y-%m-%d %H:%M" if include_hm else "%Y-%m-%d"
        return f"{days}天{hour_part}前（{local_dt.strftime(date_fmt)}）"
    return f"{days}天前（{local_dt.strftime('%Y-%m-%d')}）"


def day_window(timezone: str = "Asia/Taipei", now: float | None = None) -> dict[str, object]:
    """Return ISO date and epoch [start_at, next_at) bounds for one timezone day."""
    current = time.time() if now is None else now
    local = dt.datetime.fromtimestamp(current, ZoneInfo(timezone))
    start = dt.datetime.combine(local.date(), dt.time(), tzinfo=local.tzinfo)
    following = dt.datetime.combine(local.date() + dt.timedelta(days=1), dt.time(), tzinfo=local.tzinfo)
    return {"day": local.date().isoformat(), "start_at": start.timestamp(), "next_at": following.timestamp()}


def day_bounds(timezone: str = "Asia/Taipei", day: dt.date | None = None) -> dict[str, object]:
    """Return [start_at, next_at) bounds for an explicit date or today in timezone."""
    zone = ZoneInfo(timezone)
    target = day or dt.datetime.now(zone).date()
    return day_window(timezone, dt.datetime.combine(target, dt.time(), tzinfo=zone).timestamp())


def parse_local_datetime(value: str, timezone: str) -> float:
    text = value.strip()
    if not text:
        raise ValueError("请填写有效的时间")
    normalized = text.replace(" ", "T")
    try:
        parsed = dt.datetime.fromisoformat(normalized)
    except ValueError as error:
        raise ValueError("时间格式须为 YYYY-MM-DD HH:MM") from error
    if parsed.tzinfo is not None:
        return parsed.timestamp()
    zone = ZoneInfo(timezone)
    local = parsed.replace(tzinfo=zone, fold=0)
    if dt.datetime.fromtimestamp(local.timestamp(), zone).replace(tzinfo=None) != parsed.replace(tzinfo=None):
        raise ValueError("该本地时间在时区切换中不存在")
    return local.timestamp()


def format_local_datetime(timestamp: float | None, timezone: str) -> str | None:
    if timestamp is None:
        return None
    try:
        zone = ZoneInfo(timezone)
    except (ValueError, ZoneInfoNotFoundError):
        zone = ZoneInfo("Asia/Taipei")
    return dt.datetime.fromtimestamp(float(timestamp), zone).strftime("%Y-%m-%d %H:%M")


def daily_window_bounds(
    now: float,
    start_time: str,
    end_time: str,
    timezone: str,
    weekdays: list[int] | tuple[int, ...] = (),
) -> tuple[str | None, float | None, float | None, float | None, float | None]:
    """Return `(active_run_key, active_start, active_end, next_start, next_end)` for a daily window."""
    zone = ZoneInfo(timezone)
    sh, sm = map(int, start_time.split(":"))
    eh, em = map(int, end_time.split(":"))
    overnight = (eh, em) < (sh, sm)
    today = dt.datetime.fromtimestamp(now, zone).date()
    allowed = set(weekdays)

    def _window_for_anchor(anchor: dt.date) -> tuple[float, float] | None:
        if allowed and anchor.weekday() not in allowed:
            return None
        end_day = anchor + dt.timedelta(days=1 if overnight else 0)
        start_wall = dt.datetime(anchor.year, anchor.month, anchor.day, sh, sm)
        end_wall = dt.datetime(end_day.year, end_day.month, end_day.day, eh, em)
        start_ts = start_wall.replace(tzinfo=zone, fold=0).timestamp()
        end_ts = end_wall.replace(tzinfo=zone, fold=0).timestamp()
        if end_ts <= start_ts:
            return None
        return start_ts, end_ts

    active_key = None
    active_start = None
    active_end = None
    for delta in (-1, 0):
        anchor = today + dt.timedelta(days=delta)
        bounds = _window_for_anchor(anchor)
        if bounds and bounds[0] <= now < bounds[1]:
            active_key = anchor.isoformat()
            active_start, active_end = bounds
            break

    next_start = None
    next_end = None
    for delta in range(0, 15):
        anchor = today + dt.timedelta(days=delta)
        bounds = _window_for_anchor(anchor)
        if bounds and bounds[0] > now:
            next_start, next_end = bounds
            break

    return active_key, active_start, active_end, next_start, next_end
