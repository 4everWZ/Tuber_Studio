"""Validated Pydantic schemas for live broadcast schedules."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import Field, field_validator, model_validator

from ..core.models import StrictModel
from .override_rules import validate_session_override


@dataclass(frozen=True)
class LiveScheduleWindow:
    start: float | None
    end: float | None
    duration: int | None
    base_duration: int
    active: bool
    key: str


class LiveScheduleCreate(StrictModel):
    """Validated payload for creating a timed or recurring live stream schedule."""

    kind: Literal["duration", "once_window", "daily_window"]
    label: str = Field(default="", max_length=120)
    duration_minutes: int | None = Field(default=None, ge=1, le=1440, strict=True)
    start_at: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    end_at: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    start_local: str | None = Field(default=None, max_length=32)
    end_local: str | None = Field(default=None, max_length=32)
    start_time: str | None = Field(default=None, pattern=r"^(?:[01]\d|2[0-3]):[0-5]\d$")
    end_time: str | None = Field(default=None, pattern=r"^(?:[01]\d|2[0-3]):[0-5]\d$")
    weekdays: list[int] = Field(default_factory=list, max_length=7)
    timezone: str | None = Field(default=None, min_length=1, max_length=80)
    base_duration_minutes: int | None = Field(default=None, ge=1, le=1440, strict=True)
    max_overtime_minutes: int = Field(default=120, ge=0, le=720, strict=True)
    extension_step_minutes: int = Field(default=15, ge=1, le=120, strict=True)
    auto_pause_operations: bool = True
    session_override: dict[str, Any] | None = None

    @field_validator("session_override")
    @classmethod
    def check_session_override(cls, value: dict[str, Any] | None) -> dict[str, Any] | None:
        if value is None:
            return None
        return validate_session_override(value)

    @model_validator(mode="after")
    def validate_schedule(self):
        self.label = " ".join(self.label.split())
        if self.timezone is not None:
            self.timezone = self.timezone.strip()
            try:
                ZoneInfo(self.timezone)
            except (ValueError, ZoneInfoNotFoundError) as error:
                raise ValueError("请选择有效的 IANA 时区") from error
        cleaned_days: list[int] = []
        for day in self.weekdays:
            if type(day) is not int or not 0 <= day <= 6:
                raise ValueError("星期范围须在 0（周一）到 6（周日）之间")
            if day not in cleaned_days:
                cleaned_days.append(day)
        self.weekdays = sorted(cleaned_days)

        if self.kind == "duration":
            if self.duration_minutes is None:
                raise ValueError("按时长开播须填写持续分钟数（1–1440 分钟）")
        elif self.kind == "once_window":
            if self.start_at is None and not self.start_local:
                raise ValueError("单次直播时间段须填写开始时间")
            if self.end_at is None and not self.end_local and self.duration_minutes is None:
                raise ValueError("单次直播时间段须填写结束时间或持续分钟数")
        elif self.kind == "daily_window":
            for src_attr, dst_attr in (("start_local", "start_time"), ("end_local", "end_time")):
                if not getattr(self, dst_attr) and getattr(self, src_attr):
                    raw_val = str(getattr(self, src_attr)).strip()
                    if len(raw_val) == 5 and ":" in raw_val:
                        setattr(self, dst_attr, raw_val)
                    elif " " in raw_val or "T" in raw_val:
                        tail = raw_val.replace("T", " ").split()[-1][:5]
                        setattr(self, dst_attr, tail)
            if not self.start_time or not self.end_time:
                raise ValueError("每日定时开播须填写开始与结束时刻（HH:MM）")
            if not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", self.start_time) or not re.fullmatch(
                r"(?:[01]\d|2[0-3]):[0-5]\d", self.end_time
            ):
                raise ValueError("每日定时开播时刻须为 HH:MM 格式")
            if self.start_time == self.end_time:
                raise ValueError("每日定时开播的开始与结束时刻不能相同")
        return self


class LiveScheduleUpdate(StrictModel):
    """Validated payload for updating, pausing/enabling, or cancelling a live schedule."""

    enabled: bool | None = Field(default=None, strict=True)
    action: Literal["cancel"] | None = None
    label: str | None = Field(default=None, max_length=120)
    auto_pause_operations: bool | None = Field(default=None, strict=True)
    max_overtime_minutes: int | None = Field(default=None, ge=0, le=720, strict=True)
    extension_step_minutes: int | None = Field(default=None, ge=1, le=120, strict=True)
    session_override: dict[str, Any] | None = None

    @field_validator("session_override")
    @classmethod
    def check_session_override(cls, value: dict[str, Any] | None) -> dict[str, Any] | None:
        if value is None:
            return None
        return validate_session_override(value)
