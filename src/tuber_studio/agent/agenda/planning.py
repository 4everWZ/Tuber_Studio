"""Local calendar projection. All bounds are half-open and anchored to the start day."""

from datetime import datetime, time, timedelta
from enum import StrEnum
from zoneinfo import ZoneInfo

from ...core.activity import ActivityContext
from ...core.time import daily_window_bounds
from .models import AgendaPolicy, AgendaWindow, WindowStatus


class Phase(StrEnum):
    DISABLED = "已停用"
    ENDED = "已结束"
    RELEASED = "已让出"
    OPEN = "场次内"
    UPCOMING = "待开始"
    RUNNING = "执行中"


def project(row: AgendaWindow, ctx: ActivityContext, excluded: dict) -> WindowStatus:
    zone = ZoneInfo(ctx.timezone)
    if row.date:
        start = datetime.combine(row.date, time.fromisoformat(row.start_time), zone).timestamp()
        end_day = row.date + timedelta(days=int(row.end_time < row.start_time))
        end = datetime.combine(end_day, time.fromisoformat(row.end_time), zone).timestamp()
    else:
        _, a, b, c, d = daily_window_bounds(ctx.now, row.start_time, row.end_time, ctx.timezone, row.weekdays)
        start, end = (a, b) if a is not None else (c, d)
    key = f"{row.id}:{datetime.fromtimestamp(start, zone).date()}" if start is not None else ""
    reason = excluded.get(key, {}).get("reason", "")
    if not row.enabled:
        state = Phase.DISABLED
    elif end is None or end <= ctx.now:
        state = Phase.ENDED
    elif reason:
        state = Phase.RELEASED
    else:
        state = Phase.OPEN if start <= ctx.now else Phase.UPCOMING
    return WindowStatus(
        id=row.id,
        activity=row.activity,
        label=row.label,
        source="agenda",
        start_at=start,
        end_at=end,
        occurrence=key if state in {Phase.OPEN, Phase.UPCOMING} else "",
        status=state,
        reason=reason,
    )


def legacy_windows(clock, source: str, activity: str, now: float, *, inbox: str):
    if not clock:
        return
    for row in clock.list(now=now, include_finished=False):
        if not row["enabled"]:
            continue
        active = row["status"] == "active"
        yield WindowStatus(
            id=row["id"],
            activity=inbox if inbox and row.get("scope_discovery") is False else activity,
            label=row.get("label") or "",
            source=source,
            status=Phase.RUNNING if active else Phase.UPCOMING,
            occurrence="",
            start_at=row.get("start_at" if active else "next_start_at"),
            end_at=row.get("end_at" if active else "next_end_at"),
            reason=row.get("last_error") or "",
        )


def rest_bounds(policy: AgendaPolicy, ctx: ActivityContext):
    key, start, end, upcoming, _ = daily_window_bounds(
        ctx.now, policy.sleep_start, policy.wake_time, ctx.timezone
    )
    return key, start, end if key else upcoming


def continuation(policy, ctx, ledger, offers, previous, *, fixed):
    """Only extend a stage already in progress. Never start work during a grace period."""
    key, start, until = rest_bounds(policy, ctx)
    if not key or fixed or not policy.late_minutes or not policy.late_nights_per_week:
        return "", until
    stop = min(until, start + policy.late_minutes * 60)
    if ctx.now >= stop:
        return "", until
    day = datetime.fromisoformat(key).date()
    week = (day - timedelta(days=day.weekday())).isoformat()
    if ledger.get("week") != week:
        ledger.update(week=week, nights={})
    nights = ledger["nights"] = dict(ledger["nights"])
    row = offers.get(previous)
    if not row or not row.active or row.manual or row.mode != "auto" or not row.available:
        return "", until
    if key not in nights and len(nights) < policy.late_nights_per_week:
        nights[key] = previous
    return (previous, stop) if nights.get(key) == previous else ("", until)
