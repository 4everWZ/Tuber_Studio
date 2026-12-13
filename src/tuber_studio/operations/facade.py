"""Single public boundary (`L3 operations -> agent/app`) hiding kernel, channel, discovery, and inbox internals."""

from __future__ import annotations

import json
import time

from ..core.control_plane import ControlScope
from ..persona.assets.illustration_policy import IllustrationPolicy
from .activity import acknowledge_issues, activity, clear_issues, history, issue_history
from .channels.attachments.attachments import (
    checked_image,
    comment_payload,
    image_scope,
    row_ref,
)
from .channels.attachments.attachments import (
    decision as image_decision,
)
from .channels.comments.timeline import (
    COMMENT_ID,
    VIDEO_ID,
    comment_href,
    comment_thread,
    ensure_comment_timeline,
    resource_key,
)
from .channels.direct_messages import MessagePolicy
from .channels.dynamics import DynamicsPolicy
from .control_specs import OPERATIONS_INTERNAL_ONLY_FIELDS, OperationsControlProvider
from .inbox.activity_feed import (
    ActivityFeedCollector,
    messages_center_view,
    resolve_activity_route,
)
from .kernel.caption_corrections import CORRECTED_VIDEOS, corrected_caption
from .kernel.control import OperationsPolicy, canonical_intent
from .kernel.feedback import FeedbackPublication
from .kernel.follow_drafts import (
    approve_follow_draft,
    create_follow_draft,
    list_follow_drafts,
    reject_follow_draft,
)
from .kernel.models import BrowsingPolicy
from .kernel.overrides import (
    OPERATION_T2_TARGETS,
    OperationOverrideLayer,
    is_operation_t2_key,
    validate_operation_override,
)
from .kernel.quotas import day_window
from .kernel.schedules import OperationScheduleCreate, OperationScheduleUpdate
from .pulse import heartbeat_pulse_snapshot, select_video_candidates


def operation_control_provider() -> OperationsControlProvider:
    """Return the L3 operations Control Plane provider instance."""
    return OperationsControlProvider()


def operations_facade(runtime) -> OperationsFacade:
    """Construct an OperationsFacade bound to a Runtime's store and browsing service."""
    return OperationsFacade(runtime.store, runtime.browsing)


def history_scope(browsing) -> tuple[str, str, int]:
    """Return `(account_id, character_id, character_version)` for the active browsing service."""
    return browsing.discovery.history_scope()


def business_timezone(browsing) -> str:
    """Return the configured business timezone name for operations."""
    if browsing is None:
        return "Asia/Taipei"
    return browsing.policy().get("business_timezone", "Asia/Taipei")


def material_excerpt_state(browsing, account_id: str, character_id: str, bvid: str) -> tuple[dict | None, dict | None]:
    """Return `(progress, watch_evidence)` for a video without exposing repository internals."""
    scope = {"account_id": account_id, "character_id": character_id}
    return browsing.repo.content_progress(scope, bvid), browsing.repo.watch_evidence(scope, bvid)


def control_policy(service) -> dict:
    """Return current kernel OperationsControl policy dictionary."""
    host = _operations_host(service)
    return host.policy() if host is not None else {}


def control_starting(browsing) -> bool:
    """Return True while autonomous operations startup preflight is in flight."""
    return bool(browsing.operations.starting)


def get_attempt(service, token: str):
    """Look up a write reservation attempt by root/retry token."""
    return service.operations.get_attempt(token)


def reconcile_attempt(service, token: str, *, account_id: str, binding: dict, receipt: dict):
    """Settle an uncertain write attempt receipt via OperationsControl."""
    return service.operations.reconcile_attempt(token, account_id=account_id, binding=binding, receipt=receipt)


def create_feedback_publication(service) -> FeedbackPublication:
    """Create a FeedbackPublication coordinator bound to `service.runtime` and `service.operations`."""
    return FeedbackPublication(service.runtime, service.store, service.operations)


def comment_draft_source(comments, identity):
    return comments._draft_source(identity)


def comment_publication_binding(comments, row, account_id, character):
    return comments._publication_binding(row, account_id, character)


def dm_draft_source(store, identity):
    return store.one("SELECT * FROM dm_drafts WHERE id=?", (identity,))


def dm_message_source(messages, source_kind, source_id, character):
    return messages._source(source_kind, source_id, character)


def dm_publication_binding(messages, row, source, account_id, character):
    return messages._publication_binding(row, source, account_id, character)


def dm_reply_window(messages, row, source):
    return messages._reply_window(row, source)


def dm_outgoing_payload(messages, row, character):
    return messages._outgoing(row, character)


async def reconcile_channel_draft(service, identity, *, guard=None):
    return await service._reconcile(identity, guard=guard)


def dynamic_valid_sources(dynamics, row):
    return dynamics._valid_sources(row)


def dynamic_character(dynamics):
    return dynamics._character()


def dynamic_publication_binding(dynamics, row, account_id, character):
    return dynamics._publication_binding(row, account_id, character)


def dynamic_outgoing_payload(dynamics, row, character):
    return dynamics._outgoing(row, character)


def get_dynamic_post(dynamics, post_id):
    return dynamics._post(post_id)


def dynamic_publication_images(dynamics, row):
    return dynamics._publication_images(row)


def find_dynamic_edit(dynamics, request_id):
    return dynamics._find_edit(request_id)


async def reconcile_dynamic_post(dynamics, post_id, *, guard=None):
    return await dynamics._reconcile(post_id, guard=guard)


def illustration_for_row(runtime, catalog, channel: str, row: dict, *, artifact_id: str):
    """Verify & return scoped illustration asset bytes without leaking attachment helpers."""
    ref = image_decision(runtime, channel, row, row_ref(row))
    if not ref or ref.get("artifact_id") != artifact_id:
        return None
    return checked_image(catalog, ref, row["character_id"], runtime=runtime, scope=image_scope(channel, row))


class OperationsFacade:
    """High-level operations API for L3 `agent/` and L4 `app/` entry points (#13 §3B)."""

    def __init__(self, store, service, comments=None, messages=None, dynamics=None, account=None):
        self.store = store
        self.service = service
        self.comments = comments or service.comments
        self.messages = messages or service.messages
        self.dynamics = dynamics or service.dynamics
        self.account = account or service.bilibili_account

    async def open(self) -> None:
        await self.service.open()

    async def close(self) -> None:
        await self.service.close()

    def status(self) -> dict:
        return self.service.status()

    def _use_override(self, scope: ControlScope | None) -> bool:
        if scope == "persistent":
            return False
        if scope == "session":
            return True
        return self.service.overrides.active() is not None

    def control_provider(self) -> OperationsControlProvider:
        return OperationsControlProvider()

    def active_overrides(self) -> dict:
        return self.service.overrides.summary()

    def clear_overrides(self) -> dict:
        summary = self.service.overrides.clear()
        self.service.sync_comment_transport()
        self.service.changed.set()
        self.service.interactions_changed.set()
        self.service.sends.changed.set()
        return summary

    def comment_transport(self) -> str:
        return self.service.comment_transport()

    def configure_comment_transport(self, transport: str, *, scope: ControlScope | None = None) -> str:
        return self.service.set_comment_transport(transport, scope=scope)

    def configure_illustrations(self, patch: dict, *, scope: ControlScope | None = None) -> dict:
        return self.service.set_illustration_policy(patch, scope=scope)

    async def configure_control(self, patch: dict, *, scope: ControlScope | None = None) -> dict:
        if self._use_override(scope):
            ov_keys = {k: v for k, v in patch.items() if k not in {"enabled", "emergency"}}
            life_keys = {k: v for k, v in patch.items() if k in {"enabled", "emergency"}}
            if life_keys and scope == "session":
                raise ValueError("启停与急停状态不支持临时覆盖")
            if ov_keys:
                self.service.overrides.apply_session_patch({f"quotas.{k}": v for k, v in ov_keys.items()})
                self.service.changed.set()
                self.service.interactions_changed.set()
                self.service.sends.changed.set()
            if life_keys:
                self.service.operations.configure(
                    life_keys, account_id=self.service.account, character=self.service.runtime.character
                )
            return self.status()
        self.service.operations.configure(
            patch,
            account_id=self.service.account,
            character=self.service.runtime.character,
        )
        return self.status()

    async def configure_discovery(self, patch: dict, *, scope: ControlScope | None = None) -> dict:
        return await self.service.configure(patch, scope=scope)

    async def configure_inbox(self, patch: dict, *, scope: ControlScope | None = None) -> dict:
        return await self.service.configure(patch, scope=scope)

    async def configure_messages(self, patch: dict, *, scope: ControlScope | None = None) -> dict:
        if self._use_override(scope):
            base = self.messages.base_policy()
            ov_patch = {f"messages.{k}": v for k, v in patch.items() if not is_operation_t2_key(k)}
            t2_patch = {
                k: v for k, v in patch.items() if is_operation_t2_key(k) and (scope == "session" or v != base.get(k))
            }
            if t2_patch and scope == "session":
                raise ValueError("私信自动发送属于高风险开关，不支持临时覆盖")
            if ov_patch:
                self.service.overrides.apply_session_patch(ov_patch)
                self.messages.changed.set()
            if t2_patch:
                await self.messages.configure(base | t2_patch)
            return self.messages.policy()
        return await self.messages.configure(self.messages.base_policy() | patch)

    async def configure_dynamics(self, patch: dict, *, scope: ControlScope | None = None) -> dict:
        if self._use_override(scope):
            base = self.dynamics.base_policy()
            ov_patch = {f"dynamics.{k}": v for k, v in patch.items() if not is_operation_t2_key(k)}
            t2_patch = {
                k: v for k, v in patch.items() if is_operation_t2_key(k) and (scope == "session" or v != base.get(k))
            }
            if t2_patch and scope == "session":
                raise ValueError("动态自动发布属于高风险开关，不支持临时覆盖")
            if ov_patch:
                self.service.overrides.apply_session_patch(ov_patch)
                self.dynamics.changed.set()
            if t2_patch:
                await self.dynamics.set_policy(t2_patch)
            return self.dynamics.policy()
        return await self.dynamics.set_policy(patch)

    async def set_discovery_enabled(self, enabled: bool) -> dict:
        return await self.service.set_discovery_enabled(enabled)

    async def set_inbox_enabled(self, enabled: bool) -> dict:
        return await self.service.set_inbox_enabled(enabled)

    async def start_review_session(self, *, resume_session_id: str | None = None) -> dict:
        return await self.service.start_review_session(resume_session_id=resume_session_id)

    async def stop(self, *, emergency: bool = False) -> dict:
        return await self.service.stop(emergency=emergency)

    def reset_emergency(self) -> dict:
        self.service.operations.configure({"emergency": False})
        return self.status()

    async def preflight(self, *, for_automation: bool = True) -> dict:
        return await self.service.preflight(for_automation=for_automation)

    def claims(self) -> list[dict]:
        return self.service.operations.claims.list_claims()

    def browsing_policy(self) -> dict:
        return self.service.policy()

    def operation_timezone(self) -> str:
        return business_timezone(self.service)

    def discovery_history_scope(self) -> tuple[str, str, int]:
        return self.service.discovery.history_scope()

    async def restore_history_scope(self):
        return await self.service.discovery.restore_history_scope()

    def recent_activity(self, *, day=None, kind="all", comment_filter="all", source="all", page=1, page_size=10, paginate=True):
        return activity(
            self.service,
            day=day,
            kind=kind,
            comment_filter=comment_filter,
            source=source,
            page=page,
            page_size=page_size,
            paginate=paginate,
        )

    def recent_history(self, *, day=None, page=1, page_size=10):
        return history(self.service, day=day, page=page, page_size=page_size)

    def acknowledge_issues(self, observations: list[dict]) -> dict:
        acknowledge_issues(self.service, observations)
        return self.service.discovery.status()

    def clear_issues(self) -> dict:
        clear_issues(self.service)
        return self.service.discovery.status()

    def issue_history(self, issues: list[dict]) -> list[dict]:
        return issue_history(self.service, issues)

    async def queue_full_video(self, request_id, character, selection):
        return await self.service.queue_full_video(request_id, character, selection)

    async def update_full_video(self, request_id, *, resume: bool):
        return await self.service.update_full_video(request_id, resume=resume)

    def get_full_video_status(self, round_id):
        row = self.service.repo.round(round_id)
        return self.service.full_video_status(row) if row else None

    def get_round(self, round_id):
        return self.service.repo.round(round_id)

    async def run_preview_browse(self, **kwargs):
        return await self.service.run(**kwargs)

    async def read_video_metadata(self, bvid: str):
        return await self.service._read(self.service.adapter.video_metadata, bvid)

    def visual_provider_capabilities(self) -> dict:
        provider = self.service.visual_provider
        return {"available": provider is not None, "timestamp": time.time()}

    def list_schedules(self, *, include_finished: bool = True) -> list[dict]:
        return list_operation_schedules(self.service, include_finished=include_finished)

    def active_schedule(self) -> dict | None:
        return active_operation_schedule(self.service)

    async def create_schedule(self, payload: dict | OperationScheduleCreate) -> dict:
        return await create_operation_schedule(self.service, payload)

    async def update_schedule(self, schedule_id: str, payload: dict | OperationScheduleUpdate) -> dict:
        return await update_operation_schedule(self.service, schedule_id, payload)

    async def delete_schedule(self, schedule_id: str) -> dict:
        return await delete_operation_schedule(self.service, schedule_id)


def operation_status_snapshot(browsing) -> dict:
    """Compact status helper used across operator chat & agent context layers."""
    return {
        "policy": control_policy(browsing),
        "state": browsing.control_state(),
        "discovery_enabled": browsing.discovery.enabled,
        "inbox_enabled": browsing.inbox_enabled(),
        "read_gate": browsing.read_gate.status(browsing.account or ""),
        "claims": browsing.operations.claims.list_claims(),
    }


def decode_target_json(raw) -> dict:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw:
        return json.loads(raw)
    return {}


def _raw_browsing(target):
    return getattr(target, "browsing", target)


def _raw_dynamics(target):
    return getattr(target, "dynamics", target)


def _raw_comments(target):
    return getattr(target, "comments", target)


async def restore_history_scope(browsing) -> tuple:
    raw = _raw_browsing(browsing)
    return await raw.discovery.restore_history_scope()


def browsing_policy(browsing) -> dict:
    return _raw_browsing(browsing).policy()


def browsing_status(browsing) -> dict:
    return _raw_browsing(browsing).status()


def browsing_round(browsing, round_id: str):
    return _raw_browsing(browsing).repo.round(round_id)


def requested_preview_row(browsing, request_id: str, character: dict, selection: dict, account_id: str | None):
    return _raw_browsing(browsing).repo.requested_preview(request_id, character, selection, account_id)


async def queue_full_video(browsing, request_id: str, character: dict, selection: dict):
    return await _raw_browsing(browsing).queue_full_video(request_id, character, selection)


async def update_full_video(browsing, request_id: str, *, resume: bool):
    return await _raw_browsing(browsing).update_full_video(request_id, resume=resume)


def full_video_status(browsing, row):
    return _raw_browsing(browsing).full_video_status(row)


async def run_preview_browse(browsing, **kwargs):
    return await _raw_browsing(browsing).run(**kwargs)


async def read_video_metadata(browsing, bvid: str):
    raw = _raw_browsing(browsing)
    return await raw._read(raw.adapter.video_metadata, bvid)


def video_clip_adapter(browsing):
    adapter = getattr(_raw_browsing(browsing), "adapter", None)
    return adapter if adapter is not None and hasattr(adapter, "video_stream_clip") else None


def browsing_visual_provider(browsing, runtime=None):
    raw = _raw_browsing(browsing)
    evidence = getattr(raw, "evidence", None)
    if evidence is not None and getattr(evidence, "visual", None) is not None:
        return evidence.visual
    return getattr(runtime, "visual_provider", None) if runtime is not None else None


async def configure_browsing(browsing, patch: dict, *, scope: ControlScope | None = None):
    return await _raw_browsing(browsing).configure(patch, scope=scope)


async def configure_messages(browsing, patch: dict, *, scope: ControlScope | None = None):
    raw = _raw_browsing(browsing)
    return await OperationsFacade(raw.store, raw).configure_messages(patch, scope=scope)


async def set_browsing_enabled(browsing, enabled: bool, *, guard=None):
    return await _raw_browsing(browsing).set_enabled(enabled, guard=guard)


async def stop_browsing(browsing):
    return await _raw_browsing(browsing).stop()


def active_operation_schedule(browsing) -> dict | None:
    """Return the active timed or recurring operation schedule, if any."""
    sched = getattr(_raw_browsing(browsing), "schedules", None)
    return sched.active() if sched is not None else None


def list_operation_schedules(browsing, *, include_finished: bool = True) -> list[dict]:
    """Return operation schedules ordered active -> scheduled -> recent finished."""
    sched = getattr(_raw_browsing(browsing), "schedules", None)
    return sched.list(include_finished=include_finished) if sched is not None else []


async def create_operation_schedule(browsing, payload: dict | OperationScheduleCreate) -> dict:
    """Create and persist a timed or recurring operation schedule."""
    return await _raw_browsing(browsing).schedules.create(payload)


async def update_operation_schedule(browsing, schedule_id: str, payload: dict | OperationScheduleUpdate) -> dict:
    """Pause, resume, cancel, or rename an operation schedule."""
    return await _raw_browsing(browsing).schedules.update(schedule_id, payload)


async def delete_operation_schedule(browsing, schedule_id: str) -> dict:
    """Delete an operation schedule and stop runtime if it was the last active one."""
    return await _raw_browsing(browsing).schedules.delete(schedule_id)


def dynamic_sources(dynamics, *, bound_ids=(), query=None) -> list:
    return _raw_dynamics(dynamics)._sources(bound_ids=bound_ids, query=query)


async def create_operator_dynamic_draft(dynamics, character, request_id: str, topic: str, *, account=None):
    return await _raw_dynamics(dynamics).create_operator_draft(character, request_id, topic, account=account)


async def propose_dynamic_edit(dynamics, character, request_id: str, post_id: str, message: str):
    return await _raw_dynamics(dynamics).propose_dynamic_edit(character, request_id, post_id, message)


def get_dynamic_edit(dynamics, request_id: str, account: str | None, character_id: str):
    return _raw_dynamics(dynamics).dynamic_edit(request_id, account, character_id)


async def set_dynamics_policy(dynamics, patch: dict):
    return await _raw_dynamics(dynamics).set_policy(patch)


def comment_context_scope(comments, video_id: str, thread_id: str) -> str:
    return _raw_comments(comments).account_context_scope(video_id, thread_id)


async def rebuild_comment_context(comments, video_id: str, thread_id: str):
    return await _raw_comments(comments).rebuild_context(video_id, thread_id)


def comments_display_account_id(comments) -> str | None:
    raw = _raw_comments(comments)
    messages = getattr(raw, "direct_messages", None)
    return messages.display_account_id() if messages else raw.account.display_account_id()


def _facade_table_exists(store, table: str) -> bool:
    if store is None:
        return False
    return (
        store.one("SELECT 1 FROM sqlite_master WHERE type IN ('table','view') AND name=?", (table,))
        is not None
    )


def _operations_host(target):
    if target is None:
        return None
    raw = _raw_browsing(target)
    return getattr(raw, "operations", raw)


def reserve_write_attempt(
    target,
    *,
    account_id: str,
    character: dict,
    intent: str,
    channel: str,
    recipient: str = "",
    automatic: bool = False,
    limits: dict | None = None,
    epoch: int | None = None,
    binding: dict | None = None,
    content_hash: str | None = None,
    revision_ticket: str | None = None,
    retry_rejected_token: str | None = None,
    admission_hook=None,
    scheduled_guard=None,
) -> str:
    """Reserve an idempotent platform write attempt through OperationsControl."""
    ops = _operations_host(target)
    if ops is None or not hasattr(ops, "reserve"):
        raise ValueError("OperationsControl 未就绪，无法预约平台投稿")
    effective_character = character
    if revision_ticket is None and retry_rejected_token and hasattr(ops, "issue_revision_ticket"):
        previous = ops.get_attempt(retry_rejected_token) if hasattr(ops, "get_attempt") else None
        if previous is not None and previous.get("resolved_status") == "rejected":
            revision_ticket = ops.issue_revision_ticket(
                retry_rejected_token,
                binding=binding,
                content_hash=content_hash,
                automatic=automatic,
                epoch=epoch,
            )
            if not automatic:
                effective_character = {
                    "id": previous["character_id"],
                    "version": previous["character_version"],
                }
    return ops.reserve(
        account_id,
        effective_character,
        intent,
        channel,
        recipient=recipient,
        automatic=automatic,
        limits=limits,
        epoch=epoch,
        binding=binding,
        revision_ticket=revision_ticket,
        content_hash=content_hash,
        admission_hook=admission_hook,
        scheduled_guard=scheduled_guard,
    )


def finish_write_attempt(
    target,
    token: str,
    status: str,
    *,
    receipt: dict | None = None,
    error: str | None = None,
) -> None:
    """Settle a reserved platform write attempt through OperationsControl."""
    ops = _operations_host(target)
    if ops is None or not hasattr(ops, "finish"):
        raise ValueError("OperationsControl 未就绪，无法结算投稿回执")
    ops.finish(token, status, receipt=receipt, error=error)


def find_write_attempt_by_intent(target, *, account_id: str, character_id: str, intent: str) -> dict | None:
    """Look up the latest write attempt matching `(account_id, character_id, intent)`."""
    ops = _operations_host(target)
    store = getattr(ops, "store", None) or getattr(_raw_browsing(target), "store", None)
    if not _facade_table_exists(store, "operation_write_attempts"):
        return None
    row = store.one(
        "SELECT token, status, resolved_status, receipt, error, started_at FROM operation_write_attempts "
        "WHERE account_id=? AND character_id=? AND intent=? ORDER BY started_at DESC LIMIT 1",
        (str(account_id or ""), str(character_id or ""), intent),
    )
    if row is None:
        return None
    if isinstance(row.get("receipt"), str):
        row["receipt"] = decode_target_json(row["receipt"])
    return row


__all__ = [
    "BrowsingPolicy",
    "COMMENT_ID",
    "CORRECTED_VIDEOS",
    "DynamicsPolicy",
    "FeedbackPublication",
    "IllustrationPolicy",
    "ActivityFeedCollector",
    "MessagePolicy",
    "OPERATIONS_INTERNAL_ONLY_FIELDS",
    "OPERATION_T2_TARGETS",
    "OperationOverrideLayer",
    "OperationScheduleCreate",
    "OperationScheduleUpdate",
    "OperationsControlProvider",
    "OperationsFacade",
    "OperationsPolicy",
    "VIDEO_ID",
    "acknowledge_issues",
    "active_operation_schedule",
    "activity",
    "approve_follow_draft",
    "create_follow_draft",
    "list_follow_drafts",
    "messages_center_view",
    "reject_follow_draft",
    "resolve_activity_route",
    "browsing_policy",
    "browsing_round",
    "browsing_status",
    "browsing_visual_provider",
    "business_timezone",
    "canonical_intent",
    "clear_issues",
    "comment_context_scope",
    "comment_draft_source",
    "comment_href",
    "comment_payload",
    "comment_publication_binding",
    "comment_thread",
    "comments_display_account_id",
    "configure_browsing",
    "configure_messages",
    "control_policy",
    "control_starting",
    "corrected_caption",
    "create_feedback_publication",
    "create_operation_schedule",
    "create_operator_dynamic_draft",
    "day_window",
    "decode_target_json",
    "delete_operation_schedule",
    "dm_draft_source",
    "dm_message_source",
    "dm_outgoing_payload",
    "dm_publication_binding",
    "dm_reply_window",
    "dynamic_character",
    "dynamic_outgoing_payload",
    "dynamic_publication_binding",
    "dynamic_publication_images",
    "dynamic_sources",
    "dynamic_valid_sources",
    "ensure_comment_timeline",
    "find_dynamic_edit",
    "find_write_attempt_by_intent",
    "finish_write_attempt",
    "full_video_status",
    "get_attempt",
    "get_dynamic_edit",
    "get_dynamic_post",
    "heartbeat_pulse_snapshot",
    "history",
    "history_scope",
    "illustration_for_row",
    "issue_history",
    "list_operation_schedules",
    "material_excerpt_state",
    "operation_control_provider",
    "operation_status_snapshot",
    "operations_facade",
    "propose_dynamic_edit",
    "queue_full_video",
    "read_video_metadata",
    "rebuild_comment_context",
    "reconcile_attempt",
    "reconcile_channel_draft",
    "reconcile_dynamic_post",
    "requested_preview_row",
    "reserve_write_attempt",
    "resource_key",
    "restore_history_scope",
    "run_preview_browse",
    "select_video_candidates",
    "set_browsing_enabled",
    "set_dynamics_policy",
    "stop_browsing",
    "update_full_video",
    "update_operation_schedule",
    "validate_operation_override",
    "video_clip_adapter",
]
