"""Adapt structured chat scheduling intent to the operations domain contract."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ...core.control_plane import expand_dotted_dict
from ...operations.facade import OperationScheduleCreate, OperationScheduleUpdate


def _rule_fields(spec: dict, model: type) -> dict:
    return {key: val for key, val in spec.items() if val is not None and key in model.model_fields}


def create_schedule_payload(
    spec: dict[str, Any], *, now_dt: datetime, timezone: str,
    scope_discovery: bool = True, scope_inbox: bool = True,
) -> dict[str, Any] | None:
    payload = _rule_fields(spec, OperationScheduleCreate)
    kind = payload.get("kind")
    if not kind:
        if spec.get("local_date") or payload.get("start_local") or payload.get("start_at"):
            kind = "once_window"
        elif payload.get("duration_minutes") is not None:
            kind = "duration"
        elif payload.get("start_time") and payload.get("end_time"):
            kind = "daily_window"
        else:
            return None
    payload["kind"] = kind
    payload.setdefault("timezone", timezone)
    payload.setdefault("scope_discovery", scope_discovery)
    payload.setdefault("scope_inbox", scope_inbox)
    if kind == "duration":
        if not (minutes := payload.get("duration_minutes")):
            return None
        payload.setdefault("label", f"对话定时自主运营 {minutes} 分钟")
    elif kind == "once_window":
        start, end = payload.pop("start_time", None), payload.pop("end_time", None)
        if start and end:
            try:
                zone = ZoneInfo(payload["timezone"])
            except (ValueError, ZoneInfoNotFoundError) as error:
                raise ValueError("请选择有效的 IANA 时区") from error
            local = now_dt.astimezone(zone) if now_dt.tzinfo else now_dt.replace(tzinfo=zone)
            if spec.get("local_date"):
                day = date.fromisoformat(str(spec["local_date"]))
            else:
                day = local.date()
                if start <= end <= local.strftime("%H:%M"):
                    day += timedelta(days=1)
            end_day = day + timedelta(days=int(end < start))
            payload["start_local"] = f"{day} {start}"
            payload["end_local"] = f"{end_day} {end}"
        elif not (payload.get("start_at") or payload.get("start_local")):
            return None
        payload.setdefault("label", "对话定时自主运营")
    elif kind == "daily_window":
        if not payload.get("start_time") or not payload.get("end_time"):
            return None
        payload.setdefault("label", "对话每日定时运营")
    return payload


def schedule_changes(spec: dict) -> dict:
    patch = _rule_fields(spec, OperationScheduleUpdate)
    if not patch:
        raise ValueError("请说明要调整排班的哪一项")
    return patch


def bind_creation(spec: dict, now: datetime, schedule_ref: dict | None, ops: list) -> list:
    """Structured owner choices win over inferred values and duplicated compiler params."""
    bound = []
    for op in ops:
        if op.target != "schedules.create":
            for name in ("discovery", "inbox"):
                scope_key = f"scope_{name}"
                if op.target == f"pipelines.{name}_enabled" and scope_key in spec:
                    op = op.model_copy(update={"value": spec[scope_key]})
            bound.append(op)
            continue
        payload = (schedule_ref or {}) | (op.value or {}) | (op.params or {})
        selected = _rule_fields(spec, OperationScheduleCreate)
        if spec.get("kind") == "once_window" and spec.get("start_time") and spec.get("end_time"):
            selected.pop("start_time")
            selected.pop("end_time")
            converted = create_schedule_payload(spec, now_dt=now, timezone=payload.get("timezone") or str(now.tzinfo))
            selected.update(start_local=converted["start_local"], end_local=converted["end_local"])
        if "start_local" in selected:
            payload.pop("start_at", None)
        if "start_at" in selected:
            payload.pop("start_local", None)
        if {"end_local", "end_at", "duration_minutes"}.intersection(selected):
            for key in ("end_local", "end_at", "duration_minutes"):
                payload.pop(key, None)
        # The structured owner selection must also govern an inferred nested
        # override; the canonical rule promotes pipeline flags to scope fields.
        override = (payload | selected).get("session_override")
        if isinstance(override, dict):
            override = expand_dotted_dict(override)
            pipelines = override.get("pipelines")
            if isinstance(pipelines, dict):
                for name in ("discovery", "inbox"):
                    if f"scope_{name}" in selected and f"{name}_enabled" in pipelines:
                        pipelines[f"{name}_enabled"] = selected[f"scope_{name}"]
            selected["session_override"] = override
        bound.append(op.model_copy(update={"value": payload | selected, "params": {}}))
    return bound
