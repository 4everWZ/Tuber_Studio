"""Shared policies, authorization bridges, and native call capability checks for private calls."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, Literal, Protocol
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import Field, StrictBool, model_validator

from ...core.models import StrictModel, content_hash
from ...infra.inference.realtime_voice import private_service

CallType = Literal["companion", "reminder", "appointment", "followup", "urgent"]
CallMediaKind = Literal["audio", "camera", "screen"]
CallState = Literal["ringing", "active", "rejected", "missed", "ended", "cancelled"]
VisualSourceKind = Literal["camera", "screen"]
VisualCaptureState = Literal["off", "requesting", "live", "stopped", "denied", "disconnected", "error"]

STUDIO_CHANNEL = "studio"
NATIVE_CALL_CAPABILITIES = frozenset({"call", "native_call", "native_voice_call", "native_video_call"})


class PrivateCallPolicy(StrictModel):
    """Owner-authorized policy governing proactive incoming calls."""

    incoming_enabled: StrictBool = False
    allowed_channels: list[str] = Field(default_factory=lambda: [STUDIO_CHANNEL], max_length=16)
    allowed_types: list[CallType] = Field(
        default_factory=lambda: ["companion", "reminder", "appointment", "followup"]
    )
    quiet_hours_start: str = Field(default="", pattern=r"^$|^([01]\d|2[0-3]):[0-5]\d$")
    quiet_hours_end: str = Field(default="", pattern=r"^$|^([01]\d|2[0-3]):[0-5]\d$")
    quiet_hours_timezone: str = Field(default="Asia/Shanghai", min_length=1, max_length=64)
    allow_urgent_during_quiet_hours: StrictBool = False
    paused: StrictBool = False

    @model_validator(mode="after")
    def validate_schedule(self):
        if bool(self.quiet_hours_start) != bool(self.quiet_hours_end):
            raise ValueError("免打扰时段需同时填写开始和结束时间")
        if self.quiet_hours_start and self.quiet_hours_start == self.quiet_hours_end:
            raise ValueError("免打扰开始与结束时间不能相同")
        try:
            ZoneInfo(self.quiet_hours_timezone)
        except ZoneInfoNotFoundError as exc:
            raise ValueError("无效的免打扰时区") from exc
        cleaned_channels = [item.strip() for item in self.allowed_channels if isinstance(item, str) and item.strip()]
        self.allowed_channels = list(dict.fromkeys(cleaned_channels))
        self.allowed_types = list(dict.fromkeys(self.allowed_types))
        return self


class CallInitiationRequest(StrictModel):
    """Structured call request shared between contact planning (C), auth (D), and studio call handling (F)."""

    request_id: str = Field(min_length=1, max_length=128)
    reason: str = Field(min_length=1, max_length=500)
    related_item: dict[str, Any] | None = None
    preferred_session: str | None = Field(default=None, max_length=256)
    origin_session: str | None = Field(default=None, max_length=256)
    channel: str = Field(default=STUDIO_CHANNEL, min_length=1, max_length=64)
    call_type: CallType = "companion"
    requested_media: list[CallMediaKind] = Field(default_factory=lambda: ["audio"], min_length=1, max_length=3)
    ttl_seconds: int = Field(default=60, strict=True, ge=10, le=300)
    expires_at: float | None = Field(default=None, gt=0)
    topic: str = Field(default="", max_length=500)
    auth_version: str | None = Field(default=None, max_length=128)

    @model_validator(mode="after")
    def normalize_fields(self):
        self.request_id = self.request_id.strip()
        self.reason = self.reason.strip()
        self.channel = self.channel.strip()
        self.topic = self.topic.strip()
        if not self.request_id or not self.reason or not self.channel:
            raise ValueError("来电请求缺少必要字段")
        media = list(dict.fromkeys(self.requested_media))
        if "audio" not in media:
            media.insert(0, "audio")
        self.requested_media = media
        return self


class ContactDecision(StrictModel):
    """Result from C's contact planning policy."""

    allowed: bool
    reason: str = ""
    contact_state: str = "eligible"
    appointment_id: str | None = None
    dedupe_key: str | None = None


class CallAuthorizationDecision(StrictModel):
    """Result from D's identity, quiet-hours, type, and channel authorization check."""

    allowed: bool
    reason: str = ""
    auth_version: str = ""
    quiet_hours_blocked: bool = False
    type_allowed: bool = True
    channel_allowed: bool = True
    revoked: bool = False


class NativeCallCapability(StrictModel):
    """Result of checking whether a target channel has native call support."""

    supported: bool
    channel: str
    mode: Literal["studio_duplex", "native_channel", "unsupported"]
    reason: str = ""
    fallback_prohibited: bool = True
    join_link_sent: bool = False


class CallContactPolicy(Protocol):
    """Bridge protocol for C's proactive contact judgment."""

    def evaluate_call_contact(
        self,
        *,
        account_id: str,
        character_id: str,
        request: CallInitiationRequest,
        now: float,
    ) -> ContactDecision: ...


class CallAuthorizationPolicy(Protocol):
    """Bridge protocol for D's time-window, call-type, channel, and auth-version verification."""

    def current_auth_version(self, *, account_id: str, character_id: str) -> str: ...

    def authorize_call(
        self,
        *,
        account_id: str,
        character_id: str,
        channel: str,
        call_type: CallType,
        session_id: str | None,
        auth_version: str | None,
        now: float,
    ) -> CallAuthorizationDecision: ...


class DefaultCallContactPolicy:
    """Safe studio default contact evaluator until C's planner is attached."""

    def evaluate_call_contact(
        self,
        *,
        account_id: str,
        character_id: str,
        request: CallInitiationRequest,
        now: float,
    ) -> ContactDecision:
        del account_id, character_id, now
        if not request.reason.strip():
            return ContactDecision(allowed=False, reason="缺少联系原因", contact_state="invalid")
        return ContactDecision(
            allowed=True,
            reason="contact_eligible",
            contact_state="eligible",
            appointment_id=str(request.related_item.get("id")) if isinstance(request.related_item, dict) and request.related_item.get("id") else None,
            dedupe_key=request.request_id,
        )


def _minutes_of_day(hhmm: str) -> int:
    hour, minute = hhmm.split(":", 1)
    return int(hour) * 60 + int(minute)


def is_in_quiet_hours(policy: PrivateCallPolicy, now: float) -> bool:
    """Return True when `now` falls inside the configured quiet-hours window."""
    if not policy.quiet_hours_start or not policy.quiet_hours_end:
        return False
    try:
        tz = ZoneInfo(policy.quiet_hours_timezone)
    except ZoneInfoNotFoundError:
        tz = UTC
    local = datetime.fromtimestamp(now, tz=UTC).astimezone(tz)
    current_minutes = local.hour * 60 + local.minute
    start_minutes = _minutes_of_day(policy.quiet_hours_start)
    end_minutes = _minutes_of_day(policy.quiet_hours_end)
    if start_minutes < end_minutes:
        return start_minutes <= current_minutes < end_minutes
    return current_minutes >= start_minutes or current_minutes < end_minutes


def _channel_capabilities(plugin: Any) -> set[str]:
    caps: set[str] = set()
    meta = getattr(plugin, "meta", None)
    if meta is not None:
        caps.update(str(item) for item in (getattr(meta, "capabilities", None) or ()))
    profile_fn = getattr(plugin, "social_profile", None)
    if callable(profile_fn):
        try:
            profile = profile_fn()
            caps.update(str(item) for item in (getattr(profile, "capabilities", None) or ()))
        except Exception:
            pass
    return caps


def check_native_call_capability(
    runtime: Any,
    channel: str,
    requested_media: list[CallMediaKind] | tuple[CallMediaKind, ...] = ("audio",),
) -> NativeCallCapability:
    """Verify native call support without ever generating join links or chasing across platforms."""
    del requested_media
    if channel == STUDIO_CHANNEL:
        if private_service(runtime.settings) is None:
            return NativeCallCapability(
                supported=False,
                channel=channel,
                mode="unsupported",
                reason="studio_realtime_not_configured",
                fallback_prohibited=True,
                join_link_sent=False,
            )
        return NativeCallCapability(
            supported=True,
            channel=channel,
            mode="studio_duplex",
            reason="studio_duplex_ready",
            fallback_prohibited=True,
            join_link_sent=False,
        )

    hub = getattr(runtime, "plugins", None)
    registry = hub.get_registry("channel") if hub is not None and callable(getattr(hub, "get_registry", None)) else None
    plugin = registry.get(channel) if registry is not None and callable(getattr(registry, "get", None)) else None
    if plugin is None:
        return NativeCallCapability(
            supported=False,
            channel=channel,
            mode="unsupported",
            reason="native_call_capability_missing",
            fallback_prohibited=True,
            join_link_sent=False,
        )
    if callable(getattr(registry, "is_enabled", None)) and not registry.is_enabled(channel):
        return NativeCallCapability(
            supported=False,
            channel=channel,
            mode="unsupported",
            reason="channel_plugin_disabled",
            fallback_prohibited=True,
            join_link_sent=False,
        )
    health_fn = getattr(plugin, "health", None)
    if callable(health_fn):
        try:
            health = health_fn()
            if getattr(health, "status", "") in {"disabled", "offline", "revoked", "error"}:
                return NativeCallCapability(
                    supported=False,
                    channel=channel,
                    mode="unsupported",
                    reason="channel_unavailable",
                    fallback_prohibited=True,
                    join_link_sent=False,
                )
        except Exception:
            return NativeCallCapability(
                supported=False,
                channel=channel,
                mode="unsupported",
                reason="channel_health_error",
                fallback_prohibited=True,
                join_link_sent=False,
            )

    caps = _channel_capabilities(plugin)
    if not (caps & NATIVE_CALL_CAPABILITIES):
        return NativeCallCapability(
            supported=False,
            channel=channel,
            mode="unsupported",
            reason="native_call_capability_missing",
            fallback_prohibited=True,
            join_link_sent=False,
        )
    meta_caps = set(str(item) for item in (getattr(getattr(plugin, "meta", None), "capabilities", None) or ()))
    social = getattr(runtime, "social", None)
    if "social" in meta_caps and social is not None and callable(getattr(social, "owner_authorization", None)):
        try:
            auth = social.owner_authorization()
        except ValueError:
            auth = None
        grant = next((item for item in (auth.channels if auth is not None else ()) if item.channel == channel), None)
        if grant is None or not grant.connected or not grant.owner_uid or not grant.binding:
            return NativeCallCapability(
                supported=False,
                channel=channel,
                mode="unsupported",
                reason="channel_owner_not_verified",
                fallback_prohibited=True,
                join_link_sent=False,
            )
        if not grant.permissions.incoming_calls or not (set(grant.capabilities) & NATIVE_CALL_CAPABILITIES):
            return NativeCallCapability(
                supported=False,
                channel=channel,
                mode="unsupported",
                reason="native_call_capability_missing",
                fallback_prohibited=True,
                join_link_sent=False,
            )
    return NativeCallCapability(
        supported=True,
        channel=channel,
        mode="native_channel",
        reason="native_call_supported",
        fallback_prohibited=True,
        join_link_sent=False,
    )


def build_auth_version(account_id: str, character_id: str, policy_version: int) -> str:
    """Compute a deterministic authorization version stamp for scope + policy revision."""
    return content_hash(["private_call_auth_v1", account_id, character_id, int(policy_version)])[:24]
