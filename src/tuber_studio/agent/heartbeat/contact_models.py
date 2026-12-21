"""Strict Pydantic contracts for proactive owner contact, commitments, and cross-channel routing."""

from __future__ import annotations

import json
import time
from typing import Any, Literal
from uuid import uuid4

from pydantic import Field, field_validator

from ...core.models import StrictModel

ContactKind = Literal["daily_share", "commitment_followup", "task_report", "urgent_fault"]
ShareSource = Literal["", "experience", "emotion", "missing_owner", "fresh_news"]
ContactMediaKind = Literal["text", "meme", "voice", "call", "video_call"]
ContactRoutingMode = Literal["preferred", "origin_session", "urgent_broadcast", "explicit"]

CommitmentStatus = Literal["active", "reminded", "completed", "cancelled", "expired", "paused"]
ContactRequestStatus = Literal[
    "planned",
    "queued",
    "dispatched",
    "accepted",
    "delivered",
    "uncertain",
    "unavailable",
    "declined",
    "cancelled",
    "expired",
    "owner_replied",
    "completed",
]
ContactReceiptStatus = Literal[
    "pending",
    "accepted",
    "delivered",
    "verified",
    "uncertain",
    "rejected",
    "unavailable",
    "declined",
    "cancelled",
]
UtteranceConfirmationAction = Literal["none", "confirm", "cancel", "snooze", "decline_channel"]

_MAX_META_BYTES = 16_000


def _bounded_dict(value: dict[str, Any], field_name: str) -> dict[str, Any]:
    encoded = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    if len(encoded.encode("utf-8")) > _MAX_META_BYTES:
        raise ValueError(f"{field_name} 超出大小限制")
    return value


class VerifiedOwnerUtterance(StrictModel):
    """Server-verified direct owner utterance entering from Chat or an authenticated channel."""

    utterance_id: str = Field(min_length=1, max_length=160)
    account_id: str = Field(default="", max_length=100)
    character_id: str = Field(default="", max_length=100)
    owner_id: str = Field(default="", max_length=120)
    channel: str = Field(min_length=1, max_length=64)
    session_id: str = Field(default="", max_length=160)
    text: str = Field(default="", max_length=4000)
    at: float = Field(default_factory=time.time)
    owner_binding: str = Field(default="", max_length=160)
    authority_epoch: str = Field(default="", max_length=160)
    verified: bool = True
    is_direct_owner: bool = True
    quoted: bool = False
    forwarded: bool = False
    is_approval_response: bool = False
    referenced_commitment_ids: list[str] = Field(default_factory=list, max_length=20)
    confirmation_action: UtteranceConfirmationAction = "none"
    snooze_until: float | None = Field(default=None, ge=0.0)


class ContactChannelTarget(StrictModel):
    """Resolved contact endpoint reported by D (social), Chat, or F (workshop call)."""

    channel: str = Field(min_length=1, max_length=64)
    platform: str = Field(default="", max_length=64)
    session_id: str = Field(default="", max_length=160)
    owner_binding: str = Field(default="", max_length=160)
    authority_epoch: str = Field(default="", max_length=160)
    capabilities: list[str] = Field(default_factory=list, max_length=32)
    available: bool = True
    preferred: bool = False
    declined: bool = False
    unavailable_reason: str = Field(default="", max_length=300)
    grant: Any = None


class TaskOriginScope(StrictModel):
    """Origin session and approved summary for a delegated task or goal followup."""

    task_id: str = Field(default="", max_length=160)
    goal_id: str = Field(default="", max_length=160)
    account_id: str = Field(default="", max_length=100)
    character_id: str = Field(default="", max_length=100)
    owner_id: str = Field(default="", max_length=120)
    origin_channel: str = Field(default="chat", min_length=1, max_length=64)
    origin_session_id: str = Field(default="", max_length=160)
    owner_binding: str = Field(default="", max_length=160)
    authority_epoch: str = Field(default="", max_length=160)
    approved_summary: str = Field(default="", max_length=400)
    progress_status: str = Field(default="", max_length=64)


class DeclinedChannelRecord(StrictModel):
    """Explicit declined / do-not-call state for a single owner contact channel."""

    channel: str = Field(min_length=1, max_length=64)
    reason: str = Field(default="", max_length=300)
    until: float | None = Field(default=None, ge=0.0)
    binding: str = Field(default="", max_length=160)
    updated_at: float = Field(default_factory=time.time)


class OwnerContactState(StrictModel):
    """Persisted per-owner contact willingness, backoff, and declined state.

    Preferred channel authority lives solely in `social.policy` and its temporary overrides.
    """

    account_id: str = Field(default="", max_length=100)
    character_id: str = Field(default="", max_length=100)
    owner_id: str = Field(default="", max_length=120)
    unreplied_daily_shares: int = Field(default=0, ge=0)
    fresh_share_attempts_since_reply: int = Field(default=0, ge=0)
    daily_willingness: float = Field(default=1.0, ge=0.0, le=1.0)
    last_daily_share_at: float | None = None
    last_owner_reply_at: float | None = None
    last_owner_reply_channel: str = Field(default="", max_length=64)
    last_owner_reply_id: str = Field(default="", max_length=160)
    declined_channels: dict[str, DeclinedChannelRecord] = Field(default_factory=dict)
    updated_at: float = Field(default_factory=time.time)


class CommitmentCreate(StrictModel):
    """Validated payload to register a durable cross-channel owner commitment."""

    commitment_id: str | None = Field(default=None, min_length=1, max_length=120)
    account_id: str = Field(default="", max_length=100)
    character_id: str = Field(default="", max_length=100)
    owner_id: str = Field(default="", max_length=120)
    title: str = Field(min_length=1, max_length=160)
    summary: str = Field(default="", max_length=400)
    origin_channel: str = Field(default="chat", min_length=1, max_length=64)
    origin_session_id: str = Field(default="", max_length=160)
    origin_utterance_id: str = Field(default="", max_length=160)
    goal_id: str | None = Field(default=None, max_length=120)
    task_id: str | None = Field(default=None, max_length=120)
    dedup_key: str | None = Field(default=None, max_length=240)
    due_at: float | None = Field(default=None, ge=0.0)
    expires_at: float | None = Field(default=None, ge=0.0)
    followup_interval_seconds: float | None = Field(default=None, ge=60.0, le=604800.0)
    max_reminders: int | None = Field(default=None, ge=0, le=50)
    stop_condition: str = Field(default="owner_confirmed", max_length=160)
    required_media: list[ContactMediaKind] = Field(default_factory=lambda: ["text"], min_length=1, max_length=4)
    metadata: dict[str, Any] = Field(default_factory=dict)

    @field_validator("title")
    @classmethod
    def _clean_title(cls, value: str) -> str:
        cleaned = " ".join(value.split()).strip()
        if not cleaned:
            raise ValueError("约定标题不能为空")
        return cleaned

    @field_validator("metadata")
    @classmethod
    def _check_metadata(cls, value: dict[str, Any]) -> dict[str, Any]:
        return _bounded_dict(value, "commitment.metadata")


class CommitmentRecord(StrictModel):
    """Canonical persisted owner commitment with independent due, followup, and stop rules."""

    id: str = Field(min_length=1, max_length=120)
    account_id: str = Field(default="", max_length=100)
    character_id: str = Field(default="", max_length=100)
    owner_id: str = Field(default="", max_length=120)
    title: str = Field(min_length=1, max_length=160)
    summary: str = Field(default="", max_length=400)
    origin_channel: str = Field(default="chat", max_length=64)
    origin_session_id: str = Field(default="", max_length=160)
    origin_utterance_id: str = Field(default="", max_length=160)
    goal_id: str | None = None
    task_id: str | None = None
    dedup_key: str | None = None
    status: CommitmentStatus = "active"
    due_at: float | None = None
    expires_at: float | None = None
    next_followup_at: float | None = None
    followup_interval_seconds: float = Field(default=3600.0, ge=60.0)
    max_reminders: int = Field(default=3, ge=0)
    reminder_count: int = Field(default=0, ge=0)
    stop_condition: str = Field(default="owner_confirmed", max_length=160)
    confirmed_by_utterance_id: str | None = None
    confirmed_channel: str | None = None
    confirmed_at: float | None = None
    cancelled_reason: str | None = None
    required_media: list[ContactMediaKind] = Field(default_factory=lambda: ["text"])
    metadata: dict[str, Any] = Field(default_factory=dict)
    created_at: float
    updated_at: float


class ContactRequestCreate(StrictModel):
    """Input to plan a single proactive contact occasion."""

    request_id: str | None = Field(default=None, min_length=1, max_length=120)
    account_id: str = Field(default="", max_length=100)
    character_id: str = Field(default="", max_length=100)
    owner_id: str = Field(default="", max_length=120)
    kind: ContactKind
    share_source: ShareSource = ""
    reason: str = Field(min_length=1, max_length=300)
    summary: str = Field(min_length=1, max_length=600)
    related_commitment_id: str | None = Field(default=None, max_length=120)
    related_goal_id: str | None = Field(default=None, max_length=120)
    related_task_id: str | None = Field(default=None, max_length=120)
    task_origin: TaskOriginScope | None = None
    target_channel: str = Field(default="", max_length=64)
    target_session_id: str = Field(default="", max_length=160)
    routing_mode: ContactRoutingMode = "preferred"
    required_media: list[ContactMediaKind] = Field(default_factory=lambda: ["text"], min_length=1, max_length=4)
    dedup_key: str = Field(min_length=1, max_length=240)
    valid_until: float = Field(ge=0.0)
    expected_binding: str = Field(default="", max_length=160)
    expected_authority_epoch: str = Field(default="", max_length=160)


class ContactRequestRecord(StrictModel):
    """Persisted single contact occasion separated from individual channel/media receipts."""

    id: str = Field(default_factory=lambda: uuid4().hex, min_length=1, max_length=120)
    account_id: str = Field(default="", max_length=100)
    character_id: str = Field(default="", max_length=100)
    owner_id: str = Field(default="", max_length=120)
    kind: ContactKind
    share_source: ShareSource = ""
    reason: str = Field(min_length=1, max_length=300)
    summary: str = Field(min_length=1, max_length=600)
    related_commitment_id: str | None = None
    related_goal_id: str | None = None
    related_task_id: str | None = None
    task_origin: TaskOriginScope | None = None
    target_channel: str = Field(default="", max_length=64)
    target_session_id: str = Field(default="", max_length=160)
    routing_mode: ContactRoutingMode = "preferred"
    required_media: list[ContactMediaKind] = Field(default_factory=lambda: ["text"])
    dedup_key: str = Field(min_length=1, max_length=240)
    valid_until: float
    expected_binding: str = Field(default="", max_length=160)
    expected_authority_epoch: str = Field(default="", max_length=160)
    status: ContactRequestStatus = "planned"
    accepted_at: float | None = None
    delivered_at: float | None = None
    owner_replied_at: float | None = None
    owner_reply_utterance_id: str | None = None
    completed_at: float | None = None
    cancelled_at: float | None = None
    unavailable_reason: str | None = None
    created_at: float
    updated_at: float


class ContactReceiptRecord(StrictModel):
    """Per-channel, per-media receipt (text / meme / voice / call) attached to one contact request."""

    id: str = Field(default_factory=lambda: uuid4().hex, min_length=1, max_length=120)
    request_id: str = Field(min_length=1, max_length=120)
    channel: str = Field(min_length=1, max_length=64)
    session_id: str = Field(default="", max_length=160)
    media_kind: ContactMediaKind = "text"
    external_message_id: str = Field(default="", max_length=160)
    provider_receipt: str = Field(default="", max_length=240)
    binding: str = Field(default="", max_length=160)
    status: ContactReceiptStatus = "pending"
    reason: str = Field(default="", max_length=300)
    accepted_at: float | None = None
    delivered_at: float | None = None
    rechecked_at: float | None = None
    created_at: float
    updated_at: float


class ContactDeliveryOutcome(StrictModel):
    """Structured outcome returned by D (social) or F (call) when executing or rechecking contact."""

    status: ContactReceiptStatus
    external_message_id: str = Field(default="", max_length=160)
    provider_receipt: str = Field(default="", max_length=240)
    media_kind: ContactMediaKind = "text"
    reason: str = Field(default="", max_length=300)
    receipts: list[dict[str, Any]] = Field(default_factory=list, max_length=10)


class RouteResolution(StrictModel):
    """Result of resolving which channel and session should receive a contact occasion."""

    ok: bool
    routing_mode: ContactRoutingMode
    channel: str = ""
    session_id: str = ""
    target: ContactChannelTarget | None = None
    status: Literal["ready", "unavailable", "declined"] = "ready"
    reason: str = ""


class PreSendCheck(StrictModel):
    """Pre-send verification outcome checking reply freshness, binding, permissions, and cancellation."""

    allowed: bool
    status: Literal["ready", "cancelled", "expired", "unavailable", "declined", "recheck_required"] = "ready"
    reason: str = ""
    target: ContactChannelTarget | None = None


class OwnerUtteranceResult(StrictModel):
    """Outcome of ingesting a verified owner utterance across Chat or a bound social channel."""

    accepted: bool
    reason: str = ""
    daily_willingness_restored: bool = False
    confirmed_commitment_ids: list[str] = Field(default_factory=list)
    cancelled_commitment_ids: list[str] = Field(default_factory=list)
    snoozed_commitment_ids: list[str] = Field(default_factory=list)
    ambiguous_commitment_ids: list[str] = Field(default_factory=list)
    declined_channel: str | None = None
    state: OwnerContactState | None = None
