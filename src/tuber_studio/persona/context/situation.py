"""Shared read-only civil time and calendar evidence for role-facing surfaces."""
from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from ...core.store import dump
from ...core.time import safe_zone
from .temporal import format_volatile_clock


def read_situation(plugins: Any, timezone: str, *, now: datetime | None = None) -> dict[str, Any]:
    """Read one clock and the existing authorized calendar registry; do not create an event."""
    clock = now if now is not None else datetime.now(UTC)
    zone, resolved = safe_zone(timezone)
    get_registry = getattr(plugins, "get_registry", None)
    registry = get_registry("observation") if callable(get_registry) else None
    reader = getattr(registry, "calendar", None)
    opportunities = reader(clock, resolved) if callable(reader) else []
    return {
        "clock": format_volatile_clock(resolved, clock),
        "date": clock.astimezone(zone).date().isoformat(),
        "timezone": resolved,
        "calendar_opportunities": opportunities,
    }


def situation_text(situation: dict[str, Any]) -> str:
    """The actor may take inspiration; a calendar entry is not a witnessed event or action."""
    opportunities = situation.get("calendar_opportunities") or []
    if not opportunities:
        return ""
    return "当前日历机会（可自由取用，不是已发生经历或必须问候/发帖的指令）：" + dump(opportunities)
