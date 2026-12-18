"""Persisted policy, occurrence identity and the single read model for all Studio surfaces."""

from __future__ import annotations

from datetime import date as Day
from typing import Annotated, Literal

from pydantic import Field, StrictBool, StrictInt, field_validator, model_validator

from ...core.activity import ActivityOffer
from ...core.control_plane import ControlFieldSpec
from ...core.models import StrictModel

Clock = Annotated[str, Field(pattern=r"^(?:[01]\d|2[0-3]):[0-5]\d$")]
Mode = Literal["off", "fixed", "auto"]
Weekday = Annotated[StrictInt, Field(ge=0, le=6)]


def minutes(clock: str) -> int:
    hour, minute = map(int, clock.split(":"))
    return hour * 60 + minute


class AgendaWindow(StrictModel):
    id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,64}$")
    label: str = Field(default="", max_length=80)
    activity: str = Field(pattern=r"^[a-z0-9_]{1,48}$")
    enabled: StrictBool = True
    start_time: Clock = "19:00"
    end_time: Clock = "20:00"
    weekdays: list[Weekday] = Field(default_factory=list, max_length=7)
    date: Day | None = Field(default=None, strict=False)

    @field_validator("date", mode="before")
    @classmethod
    def calendar_date(cls, value):
        if value is not None and not isinstance(value, Day):
            if (
                not isinstance(value, str)
                or len(value) != 10
                or Day.fromisoformat(value).isoformat() != value
            ):
                raise ValueError("单次场次请使用 YYYY-MM-DD 日期")
        return value

    @model_validator(mode="after")
    def validate_window(self):
        if self.start_time == self.end_time:
            raise ValueError("场次起止时刻不能相同")
        if self.date and self.weekdays:
            raise ValueError("单次场次不能同时选择星期")
        if len(set(self.weekdays)) != len(self.weekdays):
            raise ValueError("星期不能重复")
        if self.date and not 1 < self.date.year < 9999:
            raise ValueError("场次日期超出可用范围")
        self.weekdays = sorted(self.weekdays)
        return self

    @property
    def span(self) -> int:
        return (minutes(self.end_time) - minutes(self.start_time)) % 1440


def overlap(first: AgendaWindow, second: AgendaWindow) -> bool:
    # Compare start days and their neighbours. Every interval lasts under 24 hours.
    if second.date and not first.date:
        return overlap(second, first)
    if first.date and second.date:
        offsets = [(second.date - first.date).days]
    else:
        days = [first.date.weekday()] if first.date else (first.weekdays or range(7))
        offsets = [
            offset
            for day in days
            for offset in (-1, 0, 1)
            if not second.weekdays or (day + offset) % 7 in second.weekdays
        ]
    diff = minutes(second.start_time) - minutes(first.start_time)
    return any(-second.span < diff + 1440 * offset < first.span for offset in offsets)


class AgendaPolicy(StrictModel):
    enabled: StrictBool = False
    paused: StrictBool = False
    sleep_start: Clock = "23:30"
    wake_time: Clock = "08:00"
    late_minutes: StrictInt = Field(default=45, ge=0, le=180)
    late_nights_per_week: StrictInt = Field(default=1, ge=0, le=7)
    modes: dict[str, Mode] = Field(default_factory=dict)
    windows: list[AgendaWindow] = Field(default_factory=list)

    @model_validator(mode="after")
    def consistent(self):
        duration = (minutes(self.wake_time) - minutes(self.sleep_start)) % 1440
        if not duration or self.late_minutes >= duration:
            raise ValueError("起床与就寝时间不能相同，晚睡延长必须短于休息时段")
        if len({row.id for row in self.windows}) != len(self.windows):
            raise ValueError("场次编号不能重复")
        for i, row in enumerate(self.windows):
            for other in self.windows[:i]:
                if row.enabled and other.enabled and overlap(row, other):
                    raise ValueError("已开启的固定场次时间重叠，请检查星期和跨夜安排")
        return self


class AgendaConflict(ValueError):
    """The selection changed since Studio read it."""


class AgendaUpdate(StrictModel):
    revision: str
    policy: AgendaPolicy


class AgendaSkip(StrictModel):
    revision: str
    occurrence: str = Field(min_length=1, max_length=200)


class ActivityStatus(ActivityOffer):
    id: str
    name: str
    description: str
    mode: Mode


class WindowStatus(StrictModel):
    id: str
    activity: str
    label: str
    source: Literal["agenda", "operations", "live"]
    status: str
    start_at: float | None
    end_at: float | None
    occurrence: str
    reason: str = ""


class AgendaStatus(StrictModel):
    revision: str
    timezone: str
    now: float
    policy: AgendaPolicy
    fields: list[ControlFieldSpec]
    window_defaults: AgendaWindow
    activities: list[ActivityStatus]
    windows: list[WindowStatus]
    current: str
    reason: str
    sleeping: bool
    until: float | None
    inbox: bool
    discovery: bool
    operations_enabled: bool
    paused: bool
