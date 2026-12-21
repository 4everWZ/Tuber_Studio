"""Recurring local-time admission for autonomous work, regardless of channel."""

import time
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import Field, field_validator, model_validator

from ...core.models import StrictModel
from ...core.time import daily_window_bounds


class AutonomousWindow(StrictModel):
    enabled: bool = True
    start: str = Field(default="19:00", pattern=r"^(?:[01]\d|2[0-3]):[0-5]\d$")
    end: str = Field(default="21:00", pattern=r"^(?:[01]\d|2[0-3]):[0-5]\d$")
    timezone: str = "Asia/Taipei"

    @field_validator("timezone")
    @classmethod
    def validate_timezone(cls, value):
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError) as error:
            raise ValueError("无效的运营窗口时区") from error
        return value

    @model_validator(mode="after")
    def different_bounds(self):
        if self.start == self.end:
            raise ValueError("运营窗口起止时间不得相同")
        return self

    def admits_draft(self, created_at: float, *, now: float) -> bool:
        """A quota retry may not carry an unreviewed publication across a night."""
        if not self.enabled:
            return True
        _, start, _, _, _ = daily_window_bounds(now, self.start, self.end, self.timezone)
        return start is not None and start <= created_at <= now

    def status(self, *, now=None):
        now = time.time() if now is None else now
        key, _, end_at, next_start, _ = daily_window_bounds(now, self.start, self.end, self.timezone)
        return self.model_dump() | {
            "open": not self.enabled or bool(key),
            "next_transition_at": (end_at if key else next_start) if self.enabled else None,
        }
