"""Cross-entry bridge for proactive owner contact, verified owner utterances, and task scopes.

Owned by line C (`agent/heartbeat`). Exposes explicit, typed bridge entry points for:
- Chat (`agent/chat`): verified owner utterances and commitment registration
- Social (`agent/social`, line D): verified owner replies, preferred-channel lookup, delivery, and readback
- Goals/Tasks (`agent/goals`, `agent/tasks`): task-origin reports routed back to their origin session
- Calls (`agent/voice`, line F): call-declined state and media-level receipts
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from .contact_adapter import ChannelBridgeProtocol, SocialRuntimeAdapter
from .contact_models import (
    CommitmentCreate,
    CommitmentRecord,
    ContactChannelTarget,
    ContactDeliveryOutcome,
    ContactKind,
    ContactMediaKind,
    ContactReceiptRecord,
    ContactReceiptStatus,
    ContactRequestCreate,
    ContactRequestRecord,
    ContactRequestStatus,
    DeclinedChannelRecord,
    OwnerContactState,
    OwnerUtteranceResult,
    PreSendCheck,
    RouteResolution,
    ShareSource,
    TaskOriginScope,
    VerifiedOwnerUtterance,
)
from .contact_service import OwnerContactService
from .contact_store import OwnerContactStore

__all__ = [
    "ChannelBridgeProtocol",
    "CommitmentCreate",
    "CommitmentRecord",
    "ContactChannelTarget",
    "ContactDeliveryOutcome",
    "ContactKind",
    "ContactMediaKind",
    "ContactReceiptRecord",
    "ContactReceiptStatus",
    "ContactRequestCreate",
    "ContactRequestRecord",
    "ContactRequestStatus",
    "DeclinedChannelRecord",
    "OwnerContactService",
    "OwnerContactState",
    "OwnerContactStore",
    "OwnerUtteranceResult",
    "PreSendCheck",
    "RouteResolution",
    "ShareSource",
    "SocialRuntimeAdapter",
    "TaskOriginScope",
    "VerifiedOwnerUtterance",
    "get_cross_channel_owner_summary",
    "get_owner_contact_service",
    "ingest_verified_owner_utterance",
    "record_channel_declined",
    "record_channel_delivery_receipt",
    "register_owner_commitment",
    "report_task_to_owner",
    "resolve_owner_contact_route",
]


def get_owner_contact_service(runtime: Any) -> OwnerContactService:
    """Return the runtime's shared `OwnerContactService`, attaching one lazily if needed."""
    existing = getattr(runtime, "owner_contact", None)
    if isinstance(existing, OwnerContactService):
        return existing
    hb = getattr(runtime, "heartbeat", None)
    if hb is not None and isinstance(getattr(hb, "owner_contact", None), OwnerContactService):
        runtime.owner_contact = hb.owner_contact
        return hb.owner_contact
    svc = OwnerContactService(runtime, runtime.store, heartbeat=hb)
    runtime.owner_contact = svc
    if hb is not None:
        hb.owner_contact = svc
    return svc


def ingest_verified_owner_utterance(
    runtime: Any,
    utterance: VerifiedOwnerUtterance | dict[str, Any],
) -> OwnerUtteranceResult:
    """Bridge entry point for Chat and D (social) to deliver a verified direct owner utterance."""
    model = utterance if isinstance(utterance, VerifiedOwnerUtterance) else VerifiedOwnerUtterance.model_validate(utterance)
    return get_owner_contact_service(runtime).record_verified_owner_utterance(model)


def register_owner_commitment(
    runtime: Any,
    commitment: CommitmentCreate | dict[str, Any],
    *,
    now: float | None = None,
) -> CommitmentRecord:
    """Bridge entry point to persist a new cross-channel owner commitment."""
    return get_owner_contact_service(runtime).create_commitment(commitment, now=now)


def report_task_to_owner(
    runtime: Any,
    task_origin: TaskOriginScope | dict[str, Any],
    *,
    reason: str,
    summary: str,
    dedup_key: str,
    required_media: Sequence[ContactMediaKind] | None = None,
    valid_until: float | None = None,
    now: float | None = None,
) -> ContactRequestRecord:
    """Bridge entry point for Tasks/Goals to queue a task report routed to its original session."""
    origin = task_origin if isinstance(task_origin, TaskOriginScope) else TaskOriginScope.model_validate(task_origin)
    return get_owner_contact_service(runtime).enqueue_task_report(
        origin,
        reason=reason,
        summary=summary,
        dedup_key=dedup_key,
        required_media=required_media,
        valid_until=valid_until,
        now=now,
    )


def record_channel_delivery_receipt(
    runtime: Any,
    request_id: str,
    *,
    channel: str,
    media_kind: ContactMediaKind,
    status: ContactReceiptStatus,
    session_id: str = "",
    external_message_id: str = "",
    provider_receipt: str = "",
    binding: str = "",
    reason: str = "",
    now: float | None = None,
) -> ContactReceiptRecord:
    """Bridge entry point for D or F to record an individual text/meme/voice/call receipt."""
    return get_owner_contact_service(runtime).record_media_receipt(
        request_id,
        channel=channel,
        session_id=session_id,
        media_kind=media_kind,
        status=status,
        external_message_id=external_message_id,
        provider_receipt=provider_receipt,
        binding=binding,
        reason=reason,
        now=now,
    )


def record_channel_declined(
    runtime: Any,
    channel: str,
    *,
    reason: str = "号主拒接",
    until: float | None = None,
    binding: str = "",
    account_id: str | None = None,
    character_id: str | None = None,
    owner_id: str | None = None,
    now: float | None = None,
) -> OwnerContactState:
    """Bridge entry point for D or F to record that the owner declined contact on a channel."""
    return get_owner_contact_service(runtime).mark_channel_declined(
        channel,
        reason=reason,
        until=until,
        binding=binding,
        account_id=account_id,
        character_id=character_id,
        owner_id=owner_id,
        now=now,
    )


def resolve_owner_contact_route(
    runtime: Any,
    kind: ContactKind,
    *,
    task_origin: TaskOriginScope | None = None,
    explicit_channel: str = "",
    required_media: Sequence[ContactMediaKind] | None = None,
    now: float | None = None,
) -> RouteResolution:
    """Bridge entry point to inspect the currently approved route for a contact occasion."""
    return get_owner_contact_service(runtime).resolve_contact_route(
        kind,
        task_origin=task_origin,
        explicit_channel=explicit_channel,
        required_media=required_media,
        now=now,
    )


def get_cross_channel_owner_summary(
    runtime: Any,
    *,
    account_id: str | None = None,
    character_id: str | None = None,
    owner_id: str | None = None,
    target_channel: str = "",
    limit: int = 8,
) -> dict[str, Any]:
    """Bridge entry point returning only approved memory summaries, contact state, commitments, and task progress."""
    return get_owner_contact_service(runtime).shared_cross_channel_context(
        account_id=account_id,
        character_id=character_id,
        owner_id=owner_id,
        target_channel=target_channel,
        limit=limit,
    )
