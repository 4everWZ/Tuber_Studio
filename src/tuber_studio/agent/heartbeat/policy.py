"""Validated persistent policy for Always-On Heartbeat and proactive owner contact."""

from __future__ import annotations

from pydantic import Field, field_validator

from ...core.models import StrictModel
from .state import validate_hhmm

HEARTBEAT_POLICY_KEY = "agent_heartbeat_policy"


class HeartbeatPolicy(StrictModel):
    """Runtime policy governing always-on ticks, curiosity research, quiet hours, and owner contact."""

    enabled: bool = True
    tick_interval_seconds: float = Field(default=300.0, ge=1.0, le=86400.0)
    pulse_cooldown_seconds: float = Field(default=10800.0, ge=0.0, le=86400.0)
    event_cooldown_seconds: float = Field(default=900.0, ge=0.0, le=86400.0)
    max_pulses_per_day: int = Field(default=3, ge=0, le=200)
    max_unreplied_pulses: int = Field(default=1, ge=0, le=50)
    hot_topic_dedup_seconds: float = Field(default=604800.0, ge=0.0, le=2592000.0)
    quiet_hours_start: str = "23:00"
    quiet_hours_end: str = "08:30"
    curiosity_research_enabled: bool = True
    curiosity_max_queries_per_tick: int = Field(default=2, ge=0, le=5)
    surface_to_chat: bool = True
    liveness_stall_minutes: int = Field(default=30, ge=0, le=1440)
    daily_digest_enabled: bool = True
    daily_digest_time: str = "09:00"
    proactive_contact_enabled: bool = True
    preferred_contact_channel: str = Field(default="", max_length=64)
    daily_share_backoff_base_seconds: float = Field(default=10800.0, ge=0.0, le=604800.0)
    daily_share_fresh_max_attempts: int = Field(default=1, ge=0, le=20)
    commitment_followup_interval_seconds: float = Field(default=3600.0, ge=60.0, le=604800.0)
    commitment_max_reminders: int = Field(default=3, ge=0, le=50)
    contact_request_ttl_seconds: float = Field(default=86400.0, ge=60.0, le=604800.0)

    @field_validator("quiet_hours_start", "quiet_hours_end", "daily_digest_time")
    @classmethod
    def _validate_quiet_clock(cls, value: str) -> str:
        return validate_hhmm(value)

    @field_validator("preferred_contact_channel")
    @classmethod
    def _clean_preferred_channel(cls, value: str) -> str:
        return str(value or "").strip()
