"""Canonical input, editing and window calculations for operating schedules."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Annotated, Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import Field, StrictBool, field_validator, model_validator

from ...core.models import StrictModel
from ...core.time import daily_window_bounds, parse_local_datetime
from .closeouts import OperationCloseoutConfig
from .overrides import restore_operation_override, validate_operation_override


class OperationScheduleOptions(StrictModel):
    """Run and expiry options shared by the scheduler and structured chat intents."""

    scope_discovery: StrictBool = True
    scope_inbox: StrictBool = True
    stop_on_end: StrictBool = Field(
        default=True,
        description="到期后自动停止运营。明确要求结束后恢复基础设置、继续运营时填 false。",
    )
    label: str = Field(default="", max_length=120)
    duration_minutes: int | None = Field(default=None, ge=1, le=1440, strict=True)
    start_at: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    end_at: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    start_local: str | None = Field(default=None, max_length=32)
    end_local: str | None = Field(default=None, max_length=32)
    start_time: str | None = Field(default=None, pattern=r"^(?:[01]\d|2[0-3]):[0-5]\d$")
    end_time: str | None = Field(default=None, pattern=r"^(?:[01]\d|2[0-3]):[0-5]\d$")
    weekdays: list[Annotated[int, Field(strict=True, ge=0, le=6)]] = Field(default_factory=list, max_length=7)
    timezone: str | None = Field(default=None, min_length=1, max_length=80)
    closeout: OperationCloseoutConfig = Field(default_factory=OperationCloseoutConfig)
    session_override: dict[str, Any] | None = None

    @field_validator("session_override")
    @classmethod
    def check_session_override(cls, value: dict[str, Any] | None) -> dict[str, Any] | None:
        if value is None:
            return None
        return validate_operation_override(value)



class OperationScheduleCreate(OperationScheduleOptions):
    """Complete rule used both on creation and after applying a partial edit."""

    kind: Literal["duration", "once_window", "daily_window"]

    @model_validator(mode="after")
    def validate_schedule(self):
        self.label = " ".join(self.label.split())
        if isinstance(self.session_override, dict):
            pipelines = self.session_override.get("pipelines")
            if isinstance(pipelines, dict):
                if "discovery_enabled" in pipelines:
                    self.scope_discovery = bool(pipelines["discovery_enabled"])
                if "inbox_enabled" in pipelines:
                    self.scope_inbox = bool(pipelines["inbox_enabled"])
        if not self.scope_discovery and not self.scope_inbox:
            raise ValueError("至少需要勾选主动探索（Discovery）或消息响应（Inbox）其中一项")
        if self.timezone is not None:
            self.timezone = self.timezone.strip()
            try:
                ZoneInfo(self.timezone)
            except (ValueError, ZoneInfoNotFoundError) as error:
                raise ValueError("请选择有效的 IANA 时区") from error
        self.weekdays = sorted(set(self.weekdays))
        if self.kind != "daily_window" and (self.weekdays or self.start_time or self.end_time):
            raise ValueError("星期与重复时刻仅适用于每日定时")
        if self.kind != "once_window" and any(
            v is not None for v in (self.start_at, self.end_at, self.start_local, self.end_local)
        ):
            raise ValueError("明确的起止日期仅适用于单次时间段")
        if self.kind == "daily_window" and self.duration_minutes is not None:
            raise ValueError("每日定时请填写起止时刻，不能另设持续分钟数")
        if self.start_at is not None and self.start_local:
            raise ValueError("开始时间只能选择时间戳或本地时间其中一种")
        if sum(v is not None for v in (self.end_at, self.end_local, self.duration_minutes)) > 1:
            raise ValueError("结束时间与持续分钟数只能选择一种")

        if self.kind == "duration":
            if self.duration_minutes is None:
                raise ValueError("按时长开启须填写持续分钟数（1–1440 分钟）")
        elif self.kind == "once_window":
            if self.start_at is None and not self.start_local:
                raise ValueError("单次时间段须填写开始时间")
            if self.end_at is None and not self.end_local and self.duration_minutes is None:
                raise ValueError("单次时间段须填写结束时间或持续分钟数")
        elif self.kind == "daily_window":
            if not self.start_time or not self.end_time:
                raise ValueError("每日定时须填写开始与结束时刻（HH:MM）")
            if self.start_time == self.end_time:
                raise ValueError("每日定时的开始与结束时刻不能相同")
        return self


class OperationScheduleUpdate(OperationScheduleOptions):
    """Apply only explicitly supplied values. Keep the original kind and time anchor."""

    enabled: StrictBool | None = None
    action: Literal["cancel"] | None = None
    scope_discovery: StrictBool | None = None
    scope_inbox: StrictBool | None = None
    label: str | None = Field(default=None, max_length=120)
    stop_on_end: StrictBool | None = None
    closeout: OperationCloseoutConfig | None = None


def merge_rule(
    row: dict, changes: OperationScheduleUpdate, closeout: OperationCloseoutConfig
) -> OperationScheduleCreate:
    """Reconstruct the original input, excluding computed dates and durations."""
    patch = changes.model_dump(exclude_none=True, exclude_unset=True, exclude={"action", "enabled"})
    if "closeout" in patch and row["status"] not in {"scheduled", "paused"}:
        raise ValueError("只能修改待开始或暂停计划的收尾设置")
    data = {
        "kind": row["kind"], "label": row["label"], "timezone": row["timezone"],
        "scope_discovery": bool(row["scope_discovery"]), "scope_inbox": bool(row["scope_inbox"]),
        "stop_on_end": bool(row.get("stop_on_end", 1)), "closeout": closeout,
        "session_override": restore_operation_override(row.get("session_override")),
    }
    if row["kind"] == "daily_window":
        data.update(start_time=row["start_time"], end_time=row["end_time"], weekdays=json.loads(row["weekdays"]))
    elif row["kind"] == "duration":
        data["duration_minutes"] = row["duration_minutes"]
    else:
        if "start_local" not in patch:
            data["start_at"] = row["start_at"]
        if not {"end_local", "duration_minutes"}.intersection(patch):
            data["end_at"] = row["end_at"]
    # Older overrides can carry pipeline options. A later explicit scope edit
    # must supersede those without dropping unrelated temporary quotas.
    if "session_override" not in patch:
        override = data["session_override"]
        pipelines = override.get("pipelines", {})
        for name in ("discovery", "inbox"):
            if f"scope_{name}" in patch:
                pipelines.pop(f"{name}_enabled", None)
        if not pipelines:
            override.pop("pipelines", None)
    return OperationScheduleCreate.model_validate(data | patch)


@dataclass(frozen=True)
class ScheduleWindow:
    start: float | None
    end: float | None
    minutes: int | None
    active: bool
    key: str = ""


def resolve_window(
    rule: OperationScheduleCreate, timezone: str, now: float, *, anchor: float | None = None,
    require_future: bool = True,
) -> ScheduleWindow:
    if rule.kind == "daily_window":
        key, start, end, _, _ = daily_window_bounds(
            now, rule.start_time, rule.end_time, timezone, rule.weekdays
        )
        return ScheduleWindow(start, end, None, bool(key), key or "")
    if rule.kind == "duration":
        start = now if anchor is None else anchor
    else:
        start = rule.start_at or parse_local_datetime(rule.start_local or "", timezone)
    end = rule.end_at
    if end is None:
        end = (parse_local_datetime(rule.end_local, timezone) if rule.end_local
               else start + (rule.duration_minutes or 0) * 60)
    if end <= start:
        raise ValueError("结束时间必须晚于开始时间")
    if not 60 <= end - start <= 1440 * 60:
        raise ValueError("单次时间段长度须在 1 分钟至 24 小时之间")
    if require_future and end <= now:
        raise ValueError("时间段结束时间已过，请选择未来的时间段")
    return ScheduleWindow(start, end, round((end - start) / 60), start <= now < end)
