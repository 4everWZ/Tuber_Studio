"""Domain orchestration service for proactive owner contact, commitments, and receipt lifecycle."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable, Sequence
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from ...core.models import content_hash
from ...core.time import day_bounds
from ...persona.memory.activity_gaps import LONG_GAP_SECONDS
from .contact_adapter import ChannelBridgeProtocol, SocialRuntimeAdapter
from .contact_models import (
    CommitmentCreate,
    CommitmentRecord,
    CommitmentStatus,
    ContactChannelTarget,
    ContactDeliveryOutcome,
    ContactKind,
    ContactMediaKind,
    ContactReceiptRecord,
    ContactReceiptStatus,
    ContactRequestCreate,
    ContactRequestRecord,
    DeclinedChannelRecord,
    OwnerContactState,
    OwnerUtteranceResult,
    PreSendCheck,
    RouteResolution,
    ShareSource,
    TaskOriginScope,
    VerifiedOwnerUtterance,
)
from .contact_rules import (
    compute_willingness,
    detect_utterance_intent,
    evaluate_daily_share,
    explicitly_references_commitment,
    is_control_or_approval_text,
    resolve_route,
    safe_summary,
)
from .contact_store import OwnerContactStore
from .state import is_in_quiet_hours


class OwnerContactService:
    """Decides whether, when, and where to proactively contact the owner across Chat and social channels."""

    def __init__(
        self,
        runtime: Any,
        store: Any,
        *,
        heartbeat: Any | None = None,
        clock: Callable[[], float] | None = None,
        channel_bridge: ChannelBridgeProtocol | None = None,
    ) -> None:
        self.runtime = runtime
        self.store = store
        self.heartbeat = heartbeat
        self._clock = clock or time.time
        self.contact_store = OwnerContactStore(store)
        self._default_bridge = SocialRuntimeAdapter(runtime, heartbeat=heartbeat, clock=self._clock)
        self._channel_bridge: ChannelBridgeProtocol | None = channel_bridge
        self._dispatch_lock = asyncio.Lock()

    def register_channel_bridge(self, bridge: ChannelBridgeProtocol | None) -> None:
        """Register an explicit channel bridge (e.g., from D or F) or clear to use the default adapter."""
        self._channel_bridge = bridge

    def _bridge(self) -> ChannelBridgeProtocol:
        return self._channel_bridge if self._channel_bridge is not None else self._default_bridge

    def _heartbeat(self) -> Any:
        return self.heartbeat or getattr(self.runtime, "heartbeat", None)

    def _policy(self) -> Any:
        hb = self._heartbeat()
        if hb is not None and callable(getattr(hb, "policy", None)):
            return hb.policy()
        from .policy import HeartbeatPolicy

        return HeartbeatPolicy()

    @staticmethod
    def _missed_followup(commitment, now):
        return (commitment.expires_at is None and commitment.next_followup_at is not None
                and now - commitment.next_followup_at >= LONG_GAP_SECONDS)

    def _hold_missed_followup(self, commitment, now):
        if not self.contact_store.hold_missed_followup(commitment, now=now):
            return False
        for request in self.contact_store.list_requests(related_commitment_id=commitment.id, statuses=("planned", "queued")):
            if not self._has_uncertain_receipt(request):
                self.cancel_request(request.id, reason="错过原约定提醒时机，等待重新核对", now=now)
        return True

    def _business_tz(self) -> str:
        hb = self._heartbeat()
        if hb is not None and callable(getattr(hb, "_business_tz", None)):
            return str(hb._business_tz())
        return "Asia/Taipei"

    def _current_scope(
        self, *, account_id: str | None = None, character_id: str | None = None, owner_id: str | None = None,
    ) -> tuple[str, str, str]:
        char_id = str(
            character_id
            if character_id is not None
            else ((getattr(self.runtime, "character", None) or {}).get("id") or "")
        )
        ident = getattr(getattr(self.runtime, "tasks", None), "identity", None)
        acct_id = account_id
        if acct_id is None:
            if callable(ident):
                try:
                    acct_id = str(ident()[0] or "")
                except Exception:
                    acct_id = None
            if acct_id is None:
                account_svc = getattr(self.runtime, "account", None)
                if account_svc is not None and callable(getattr(account_svc, "display_account_id", None)):
                    acct_id = str(account_svc.display_account_id() or "")
                else:
                    acct_id = str(getattr(getattr(self.runtime, "browsing", None), "account", "") or "")
        own_id = owner_id
        if own_id is None:
            own_id = str(getattr(ident, "principal", "") or "")
        return str(acct_id or ""), char_id, str(own_id or "")

    def _targets_by_channel(self, *, account_id: str, character_id: str, owner_id: str) -> dict[str, ContactChannelTarget]:
        targets = self._bridge().query_owner_targets(account_id=account_id, character_id=character_id, owner_id=owner_id)
        return {t.channel: t for t in targets}

    def state(self, *, account_id: str | None = None, character_id: str | None = None, owner_id: str | None = None) -> OwnerContactState:
        aid, cid, oid = self._current_scope(account_id=account_id, character_id=character_id, owner_id=owner_id)
        return self.contact_store.load_state(aid, cid, oid)

    def preferred_channel(
        self, *, account_id: str | None = None, character_id: str | None = None, owner_id: str | None = None,
    ) -> str:
        aid, cid, oid = self._current_scope(account_id=account_id, character_id=character_id, owner_id=owner_id)
        return str(self._bridge().preferred_channel(account_id=aid, character_id=cid, owner_id=oid) or "").strip()

    def mark_channel_declined(
        self, channel: str, *, reason: str = "号主拒接或暂不接收该渠道联系", until: float | None = None,
        binding: str = "", account_id: str | None = None, character_id: str | None = None,
        owner_id: str | None = None, now: float | None = None,
    ) -> OwnerContactState:
        current = float(self._clock()) if now is None else float(now)
        aid, cid, oid = self._current_scope(account_id=account_id, character_id=character_id, owner_id=owner_id)
        st = self.contact_store.load_state(aid, cid, oid)
        declined = dict(st.declined_channels)
        declined[channel] = DeclinedChannelRecord(
            channel=channel, reason=str(reason or "")[:300], until=until, binding=binding, updated_at=current,
        )
        return self.contact_store.save_state(st.model_copy(update={"declined_channels": declined}), now=current)

    def clear_channel_declined(
        self, channel: str, *, account_id: str | None = None, character_id: str | None = None,
        owner_id: str | None = None, now: float | None = None,
    ) -> OwnerContactState:
        current = float(self._clock()) if now is None else float(now)
        aid, cid, oid = self._current_scope(account_id=account_id, character_id=character_id, owner_id=owner_id)
        st = self.contact_store.load_state(aid, cid, oid)
        declined = dict(st.declined_channels)
        declined.pop(channel, None)
        return self.contact_store.save_state(st.model_copy(update={"declined_channels": declined}), now=current)

    def resolve_contact_route(
        self, kind: ContactKind, *, task_origin: TaskOriginScope | None = None, explicit_channel: str = "",
        required_media: Sequence[ContactMediaKind] | None = None, account_id: str | None = None,
        character_id: str | None = None, owner_id: str | None = None, now: float | None = None,
    ) -> RouteResolution:
        current = float(self._clock()) if now is None else float(now)
        aid, cid, oid = self._current_scope(account_id=account_id, character_id=character_id, owner_id=owner_id)
        return resolve_route(
            kind=kind, state=self.contact_store.load_state(aid, cid, oid), policy=self._policy(),
            targets=self._targets_by_channel(account_id=aid, character_id=cid, owner_id=oid),
            bridge_preferred=self._bridge().preferred_channel(account_id=aid, character_id=cid, owner_id=oid) or "",
            task_origin=task_origin, explicit_channel=explicit_channel, required_media=required_media, now=current,
        )

    def create_commitment(self, data: CommitmentCreate | dict[str, Any], *, now: float | None = None) -> CommitmentRecord:
        current = float(self._clock()) if now is None else float(now)
        raw = data.model_dump() if isinstance(data, CommitmentCreate) else dict(data)
        aid, cid, oid = self._current_scope(
            account_id=raw.get("account_id") if "account_id" in raw else None,
            character_id=raw.get("character_id") if "character_id" in raw else None,
            owner_id=raw.get("owner_id") if "owner_id" in raw else None,
        )
        raw |= {"account_id": aid, "character_id": cid, "owner_id": oid}
        if raw.get("summary"):
            raw["summary"] = safe_summary(str(raw["summary"]), max_len=400)
        policy = self._policy()
        return self.contact_store.create_commitment(
            CommitmentCreate.model_validate(raw),
            default_interval_seconds=float(getattr(policy, "commitment_followup_interval_seconds", 3600.0)),
            default_max_reminders=int(getattr(policy, "commitment_max_reminders", 3)),
            now=current,
        )

    def list_commitments(
        self, *, account_id: str | None = None, character_id: str | None = None, owner_id: str | None = None,
        statuses: Sequence[CommitmentStatus] | None = None, limit: int = 50,
    ) -> list[CommitmentRecord]:
        aid, cid, oid = self._current_scope(account_id=account_id, character_id=character_id, owner_id=owner_id)
        return self.contact_store.list_commitments(account_id=aid, character_id=cid, owner_id=oid, statuses=statuses, limit=limit)

    def reassessment_context(self, account_id, character_id, owner_id):
        """Owner-only projection of missed reminders awaiting a new arrangement."""
        return [{"id": item.id, "title": safe_summary(item.title, max_len=120),
                 "summary": safe_summary(item.summary, max_len=240), "due_at": item.due_at}
                for item in self.list_commitments(account_id=account_id, character_id=character_id,
                                                  owner_id=owner_id, statuses=("paused",), limit=8)
                if item.metadata.get("followup_reassessment")]

    def get_commitment(self, commitment_id: str) -> CommitmentRecord | None:
        return self.contact_store.get_commitment(commitment_id)

    def cancel_commitment(self, commitment_id: str, *, reason: str = "已取消", now: float | None = None) -> CommitmentRecord:
        current = float(self._clock()) if now is None else float(now)
        updated = self.contact_store.update_commitment(
            commitment_id, {"status": "cancelled", "cancelled_reason": str(reason or "")[:300], "next_followup_at": None}, now=current,
        )
        for req in self.contact_store.list_requests(related_commitment_id=commitment_id, statuses=("planned", "queued")):
            self.contact_store.update_request(
                req.id, {"status": "cancelled", "cancelled_at": current, "unavailable_reason": "commitment_cancelled"}, now=current,
            )
        return updated

    def confirm_commitment(self, commitment_id: str, utterance: VerifiedOwnerUtterance) -> CommitmentRecord:
        if (
            not utterance.verified
            or not utterance.is_direct_owner
            or utterance.quoted
            or utterance.forwarded
            or utterance.is_approval_response
            or is_control_or_approval_text(utterance.text)
        ):
            raise ValueError("仅已核验的号主直接发言可确认约定完成")
        current = float(utterance.at)
        updated = self.contact_store.update_commitment(
            commitment_id,
            {
                "status": "completed", "confirmed_by_utterance_id": utterance.utterance_id,
                "confirmed_channel": utterance.channel, "confirmed_at": current, "next_followup_at": None,
            },
            now=current,
        )
        for req in self.contact_store.list_requests(related_commitment_id=commitment_id):
            if req.status in {"planned", "queued"}:
                self.contact_store.update_request(
                    req.id, {"status": "cancelled", "cancelled_at": current, "unavailable_reason": "commitment_completed"}, now=current,
                )
            elif req.status in {"accepted", "delivered", "owner_replied"} and req.completed_at is None:
                self.contact_store.update_request(req.id, {"status": "completed", "completed_at": current}, now=current)
        return updated

    def record_verified_owner_utterance(self, utterance: VerifiedOwnerUtterance) -> OwnerUtteranceResult:
        """Process one verified direct owner utterance from Chat or a bound social channel."""
        if (
            not utterance.verified
            or not utterance.is_direct_owner
            or utterance.quoted
            or utterance.forwarded
            or utterance.is_approval_response
            or float(utterance.at) <= 0.0
        ):
            return OwnerUtteranceResult(accepted=False, reason="仅接受已核验的号主直接私聊发言")
        cleaned_text = str(utterance.text or "").strip()
        if is_control_or_approval_text(cleaned_text):
            return OwnerUtteranceResult(accepted=False, reason="审批或核验口令不作为日常回复或约定确认")
        cur_aid, cur_cid, cur_oid = self._current_scope()
        if utterance.character_id and cur_cid and utterance.character_id != cur_cid:
            return OwnerUtteranceResult(accepted=False, reason="跨角色发言不可写入当前角色联系状态")
        if utterance.account_id and cur_aid and utterance.account_id != cur_aid:
            return OwnerUtteranceResult(accepted=False, reason="账号作用域不匹配")
        if utterance.owner_id and cur_oid and utterance.owner_id != cur_oid:
            return OwnerUtteranceResult(accepted=False, reason="号主作用域不匹配")
        aid, cid, oid = cur_aid, cur_cid, cur_oid
        targets = self._targets_by_channel(account_id=aid, character_id=cid, owner_id=oid)
        if utterance.channel != "chat":
            target = targets.get(utterance.channel)
            if target is None or not target.owner_binding:
                return OwnerUtteranceResult(accepted=False, reason="发言渠道未完成号主身份核验")
            if not utterance.owner_binding or target.owner_binding != utterance.owner_binding:
                return OwnerUtteranceResult(accepted=False, reason="发言渠道的号主绑定已过期或换绑")
            if target.authority_epoch and utterance.authority_epoch and target.authority_epoch != utterance.authority_epoch:
                return OwnerUtteranceResult(accepted=False, reason="发言渠道授权版本已变化")

        if not cleaned_text and utterance.confirmation_action == "none" and not utterance.referenced_commitment_ids:
            return OwnerUtteranceResult(accepted=False, reason="空发言不更新联系状态")

        at = float(utterance.at)
        st = self.contact_store.load_state(aid, cid, oid)
        declined_channel: str | None = None
        declined_map = dict(st.declined_channels)
        if utterance.confirmation_action == "decline_channel":
            declined_channel = utterance.channel
            declined_map[utterance.channel] = DeclinedChannelRecord(
                channel=utterance.channel, reason=cleaned_text[:200] or "号主拒绝此渠道联系",
                until=utterance.snooze_until, binding=utterance.owner_binding, updated_at=at,
            )

        restored = bool(cleaned_text or utterance.confirmation_action != "decline_channel")
        saved_state = self.contact_store.save_state(
            st.model_copy(
                update={
                    "unreplied_daily_shares": 0 if restored else st.unreplied_daily_shares,
                    "fresh_share_attempts_since_reply": 0 if restored else st.fresh_share_attempts_since_reply,
                    "daily_willingness": 1.0 if restored else st.daily_willingness,
                    "last_owner_reply_at": max(st.last_owner_reply_at or 0.0, at) if restored else st.last_owner_reply_at,
                    "last_owner_reply_channel": utterance.channel if restored else st.last_owner_reply_channel,
                    "last_owner_reply_id": utterance.utterance_id if restored else st.last_owner_reply_id,
                    "declined_channels": declined_map,
                }
            ),
            now=at,
        )
        if restored:
            self.contact_store.mark_requests_replied(
                account_id=aid, character_id=cid, owner_id=oid, utterance_id=utterance.utterance_id, at=at,
            )

        open_commitments = self.contact_store.list_commitments(
            account_id=aid, character_id=cid, owner_id=oid, statuses=("active", "reminded", "paused"),
        )
        confirmed_ids, cancelled_ids, snoozed_ids, ambiguous_ids = self._apply_utterance_to_commitments(
            utterance, cleaned_text, open_commitments, at=at,
        )
        return OwnerUtteranceResult(
            accepted=True, daily_willingness_restored=restored, confirmed_commitment_ids=confirmed_ids,
            cancelled_commitment_ids=cancelled_ids, snoozed_commitment_ids=snoozed_ids,
            ambiguous_commitment_ids=ambiguous_ids, declined_channel=declined_channel, state=saved_state,
        )

    def _apply_utterance_to_commitments(
        self, utterance: VerifiedOwnerUtterance, cleaned_text: str, open_commitments: list[CommitmentRecord], *, at: float,
    ) -> tuple[list[str], list[str], list[str], list[str]]:
        confirmed_ids: list[str] = []
        cancelled_ids: list[str] = []
        snoozed_ids: list[str] = []
        ambiguous_ids: list[str] = []
        if utterance.referenced_commitment_ids:
            action = utterance.confirmation_action if utterance.confirmation_action != "none" else "confirm"
            by_id = {c.id: c for c in open_commitments}
            for target_id in utterance.referenced_commitment_ids:
                item = by_id.get(target_id)
                if item is None:
                    continue
                if action == "confirm":
                    self.confirm_commitment(item.id, utterance)
                    confirmed_ids.append(item.id)
                elif action == "cancel":
                    self.cancel_commitment(item.id, reason=cleaned_text[:200] or "号主取消约定", now=at)
                    cancelled_ids.append(item.id)
                elif action == "snooze":
                    next_at = float(utterance.snooze_until) if utterance.snooze_until is not None else (at + item.followup_interval_seconds)
                    metadata = {key: value for key, value in item.metadata.items() if key != "followup_reassessment"}
                    self.contact_store.update_commitment(item.id, {"next_followup_at": next_at, "status": "active", "metadata": metadata}, now=at)
                    snoozed_ids.append(item.id)
            return confirmed_ids, cancelled_ids, snoozed_ids, ambiguous_ids

        intent = (
            utterance.confirmation_action
            if utterance.confirmation_action in {"confirm", "cancel"}
            else detect_utterance_intent(cleaned_text)
        )
        if intent in {"confirm", "cancel"} and open_commitments:
            matched = [c for c in open_commitments if explicitly_references_commitment(cleaned_text, c)]
            if matched:
                for item in matched:
                    if intent == "confirm":
                        self.confirm_commitment(item.id, utterance)
                        confirmed_ids.append(item.id)
                    else:
                        self.cancel_commitment(item.id, reason=cleaned_text[:200] or "号主取消约定", now=at)
                        cancelled_ids.append(item.id)
            else:
                ambiguous_ids = [c.id for c in open_commitments]
        return confirmed_ids, cancelled_ids, snoozed_ids, ambiguous_ids

    def evaluate_daily_share_gate(
        self, *, share_source: ShareSource = "experience", account_id: str | None = None,
        character_id: str | None = None, owner_id: str | None = None, now: float | None = None,
    ) -> tuple[bool, str]:
        current = float(self._clock()) if now is None else float(now)
        operations = getattr(self.runtime, "operations", None)
        if callable(getattr(operations, "autonomous_window_open", None)) and (
            not operations.accepting_work or not operations.autonomous_window_open(now=current)
        ):
            return False, "autonomous_window_closed"
        aid, cid, oid = self._current_scope(account_id=account_id, character_id=character_id, owner_id=owner_id)
        tz = self._business_tz()
        bounds = day_bounds(tz, datetime.fromtimestamp(current, ZoneInfo(tz)).date())
        sent_today = self.contact_store.count_sent_today(
            account_id=aid, character_id=cid, owner_id=oid,
            start_at=bounds["start_at"], next_at=bounds["next_at"], kinds=("daily_share",),
        )
        return evaluate_daily_share(
            share_source=share_source, state=self.contact_store.load_state(aid, cid, oid),
            policy=self._policy(), tz_name=tz, sent_today=sent_today, now=current,
        )

    def plan_contact_request(
        self, *, kind: ContactKind, reason: str, summary: str, dedup_key: str, share_source: ShareSource = "",
        related_commitment_id: str | None = None, related_goal_id: str | None = None, related_task_id: str | None = None,
        task_origin: TaskOriginScope | None = None, explicit_channel: str = "",
        required_media: Sequence[ContactMediaKind] | None = None, valid_until: float | None = None,
        account_id: str | None = None, character_id: str | None = None, owner_id: str | None = None,
        now: float | None = None,
    ) -> ContactRequestRecord:
        current = float(self._clock()) if now is None else float(now)
        aid, cid, oid = self._current_scope(account_id=account_id, character_id=character_id, owner_id=owner_id)
        policy = self._policy()
        deadline = float(valid_until) if valid_until is not None else (current + float(getattr(policy, "contact_request_ttl_seconds", 86400.0)))
        media = list(required_media or ["text"])
        route = self.resolve_contact_route(
            kind, task_origin=task_origin, explicit_channel=explicit_channel, required_media=media,
            account_id=aid, character_id=cid, owner_id=oid, now=current,
        )
        req = self.contact_store.create_request(
            ContactRequestCreate(
                account_id=aid, character_id=cid, owner_id=oid, kind=kind, share_source=share_source,
                reason=safe_summary(reason, max_len=300) or "主动联系",
                summary=safe_summary(summary, max_len=600) or safe_summary(reason, max_len=600),
                related_commitment_id=related_commitment_id, related_goal_id=related_goal_id, related_task_id=related_task_id,
                task_origin=task_origin, target_channel=route.channel, target_session_id=route.session_id,
                routing_mode=route.routing_mode, required_media=media, dedup_key=dedup_key, valid_until=deadline,
                expected_binding=route.target.owner_binding if route.target else (task_origin.owner_binding if task_origin else ""),
                expected_authority_epoch=route.target.authority_epoch if route.target else (task_origin.authority_epoch if task_origin else ""),
            ),
            now=current,
        )
        if not route.ok and req.status == "planned":
            req = self.contact_store.update_request(req.id, {"status": route.status, "unavailable_reason": route.reason}, now=current)
        return req

    def cancel_request(self, request_id: str, *, reason: str = "临发送取消", now: float | None = None) -> ContactRequestRecord:
        current = float(self._clock()) if now is None else float(now)
        req = self.contact_store.get_request(request_id)
        if req is None:
            raise LookupError(f"找不到联系请求: {request_id}")
        if req.status in {"accepted", "delivered", "owner_replied", "completed"}:
            return req
        return self.contact_store.update_request(
            request_id, {"status": "cancelled", "cancelled_at": current, "unavailable_reason": str(reason or "")[:300]}, now=current,
        )

    def _has_uncertain_receipt(self, request: ContactRequestRecord) -> bool:
        if request.status == "uncertain" or any(r.status == "uncertain" for r in self.contact_store.list_receipts(request_id=request.id)):
            return True
        if request.related_commitment_id:
            return any(
                prior.id != request.id
                for prior in self.contact_store.list_requests(related_commitment_id=request.related_commitment_id, statuses=("uncertain",))
            )
        return False

    def recheck_before_send(self, request_id: str, *, now: float | None = None) -> PreSendCheck:
        """Verify latest replies, commitment state, binding, authority, and cancellation immediately before send."""
        current = float(self._clock()) if now is None else float(now)
        req = self.contact_store.get_request(request_id)
        if req is None:
            return PreSendCheck(allowed=False, status="cancelled", reason="联系请求不存在")
        if req.status == "cancelled":
            return PreSendCheck(allowed=False, status="cancelled", reason=req.unavailable_reason or "联系请求已取消")
        if req.status in {"accepted", "delivered", "owner_replied", "completed"}:
            return PreSendCheck(allowed=False, status="cancelled", reason="联系请求已处理")
        if current > req.valid_until:
            return PreSendCheck(allowed=False, status="expired", reason="联系请求已超过有效时间")
        if self._has_uncertain_receipt(req):
            return PreSendCheck(allowed=False, status="recheck_required", reason="存在待核对回执，需先核对原回执")
        siblings = self.contact_store.list_requests(
            account_id=req.account_id,
            character_id=req.character_id,
            owner_id=req.owner_id,
            statuses=("dispatched", "accepted", "delivered", "owner_replied", "completed", "uncertain"),
            limit=200,
        )
        if any(other.id != req.id and other.dedup_key == req.dedup_key for other in siblings):
            return PreSendCheck(allowed=False, status="cancelled", reason="同一事项已在其他渠道受理或送达，禁止重复发送")

        ops = getattr(self.runtime, "operations", None)
        if ops is not None and callable(getattr(ops, "policy", None)) and ops.policy().get("emergency") and req.kind != "urgent_fault":
            return PreSendCheck(allowed=False, status="unavailable", reason="紧急停止中，暂不发起主动联系")
        if req.kind in {"daily_share", "urgent_fault"} and callable(getattr(ops, "autonomous_window_open", None)) and (
            not ops.accepting_work or not ops.autonomous_window_open(now=current)
        ):
            return PreSendCheck(allowed=False, status="cancelled", reason="自主运营窗口关闭，取消旧主动联系")
        if self.store.get("browsing_review_session", {}).get("state") in {"starting", "running"}:
            return PreSendCheck(allowed=False, status="unavailable", reason="验收期间不对外发起主动联系")

        policy = self._policy()
        if not policy.enabled:
            return PreSendCheck(allowed=False, status="unavailable", reason="常驻心跳已关闭")
        if req.kind != "urgent_fault" and is_in_quiet_hours(current, self._business_tz(), policy.quiet_hours_start, policy.quiet_hours_end):
            return PreSendCheck(allowed=False, status="unavailable", reason="当前处于勿扰时段")

        if req.related_commitment_id:
            comm = self.contact_store.get_commitment(req.related_commitment_id)
            if comm is None or comm.status in {"completed", "cancelled", "expired", "paused"}:
                return PreSendCheck(allowed=False, status="cancelled", reason="对应约定已结束或暂停")
            if comm.expires_at is not None and current >= comm.expires_at:
                return PreSendCheck(allowed=False, status="expired", reason="对应约定已到期")
            if self._missed_followup(comm, current):
                return PreSendCheck(allowed=False, status="cancelled", reason="错过原约定提醒时机，等待重新核对")

        st = self.contact_store.load_state(req.account_id, req.character_id, req.owner_id)
        if req.kind == "daily_share" and st.last_owner_reply_at is not None and st.last_owner_reply_at > req.created_at:
            return PreSendCheck(allowed=False, status="cancelled", reason="号主刚刚已回复，取消旧的日常分享")

        explicit_ch = req.target_channel if req.routing_mode == "explicit" else ""
        route = self.resolve_contact_route(
            req.kind, task_origin=req.task_origin, explicit_channel=explicit_ch, required_media=req.required_media,
            account_id=req.account_id, character_id=req.character_id, owner_id=req.owner_id, now=current,
        )
        if not route.ok or route.target is None:
            return PreSendCheck(allowed=False, status=route.status, reason=route.reason)
        if req.target_channel and route.channel != req.target_channel and req.routing_mode != "urgent_broadcast":
            return PreSendCheck(allowed=False, status="cancelled", reason="首选渠道已变更，需重新规划发送")
        if req.expected_binding and route.target.owner_binding != req.expected_binding:
            return PreSendCheck(allowed=False, status="cancelled", reason="号主渠道绑定已变更（换绑），取消旧发送")
        if req.expected_authority_epoch and route.target.authority_epoch and route.target.authority_epoch != req.expected_authority_epoch:
            return PreSendCheck(allowed=False, status="cancelled", reason="渠道授权版本已变化，取消旧发送")
        return PreSendCheck(allowed=True, status="ready", target=route.target)

    async def dispatch_request(self, request_id: str, *, now: float | None = None) -> ContactRequestRecord:
        async with self._dispatch_lock:
            current = float(self._clock()) if now is None else float(now)
            req = self.contact_store.get_request(request_id)
            if req is None:
                raise LookupError(f"找不到联系请求: {request_id}")
            check = self.recheck_before_send(request_id, now=current)
            if not check.allowed:
                if check.status == "recheck_required":
                    return req
                updates: dict[str, Any] = {"status": check.status, "unavailable_reason": check.reason}
                if check.status == "cancelled":
                    updates["cancelled_at"] = current
                return self.contact_store.update_request(request_id, updates, now=current)
            assert check.target is not None
            target = check.target
            self.contact_store.update_request(
                request_id,
                {"status": "dispatched", "target_channel": target.channel, "target_session_id": target.session_id or req.target_session_id},
                now=current,
            )
            try:
                outcome = await self._bridge().dispatch_contact(self.contact_store.get_request(request_id) or req, target)
            except Exception as exc:
                outcome = ContactDeliveryOutcome(status="uncertain", reason=f"投递异常待核对: {type(exc).__name__}")
            return self._apply_delivery_outcome(req, target, outcome, now=current)

    def _apply_delivery_outcome(
        self, req: ContactRequestRecord, target: ContactChannelTarget, outcome: ContactDeliveryOutcome, *, now: float,
    ) -> ContactRequestRecord:
        parts = list(outcome.receipts) if outcome.receipts else [
            {"media_kind": outcome.media_kind, "status": outcome.status, "external_message_id": outcome.external_message_id,
             "provider_receipt": outcome.provider_receipt, "reason": outcome.reason}
        ]
        for part in parts:
            st: ContactReceiptStatus = part.get("status") or outcome.status
            self.contact_store.add_receipt(
                request_id=req.id, channel=target.channel, session_id=target.session_id or req.target_session_id,
                media_kind=part.get("media_kind") or outcome.media_kind,
                external_message_id=str(part.get("external_message_id") or ""),
                provider_receipt=str(part.get("provider_receipt") or ""),
                binding=target.owner_binding, status=st, reason=str(part.get("reason") or ""),
                accepted_at=now if st in {"accepted", "delivered", "verified"} else None,
                delivered_at=now if st in {"delivered", "verified"} else None, now=now,
            )

        if outcome.status in {"delivered", "verified"}:
            req_updates: dict[str, Any] = {"status": "delivered", "accepted_at": now, "delivered_at": now, "unavailable_reason": None}
        elif outcome.status == "accepted":
            req_updates = {"status": "accepted", "accepted_at": now, "unavailable_reason": None}
        elif outcome.status == "uncertain":
            req_updates = {"status": "uncertain", "unavailable_reason": outcome.reason or "发送结果待核对"}
        elif outcome.status == "declined":
            req_updates = {"status": "declined", "unavailable_reason": outcome.reason or "号主拒接"}
            self.mark_channel_declined(
                target.channel, reason=outcome.reason or "号主拒接", binding=target.owner_binding,
                account_id=req.account_id, character_id=req.character_id, owner_id=req.owner_id, now=now,
            )
        elif outcome.status == "cancelled":
            req_updates = {"status": "cancelled", "cancelled_at": now, "unavailable_reason": outcome.reason}
        else:
            req_updates = {"status": "unavailable", "unavailable_reason": outcome.reason or "渠道不可用或已拒绝"}

        updated_req = self.contact_store.update_request(req.id, req_updates, now=now)
        self._after_delivery_state_transition(updated_req, outcome.status, now=now)
        return updated_req

    def _after_delivery_state_transition(self, req: ContactRequestRecord, outcome_status: ContactReceiptStatus, *, now: float) -> None:
        if outcome_status not in {"accepted", "delivered", "verified"}:
            return
        if req.kind == "daily_share":
            st = self.contact_store.load_state(req.account_id, req.character_id, req.owner_id)
            unreplied = st.unreplied_daily_shares + 1
            self.contact_store.save_state(
                st.model_copy(
                    update={
                        "unreplied_daily_shares": unreplied,
                        "fresh_share_attempts_since_reply": st.fresh_share_attempts_since_reply + (1 if req.share_source == "fresh_news" else 0),
                        "daily_willingness": compute_willingness(unreplied),
                        "last_daily_share_at": now,
                    }
                ),
                now=now,
            )
        elif req.kind == "commitment_followup" and req.related_commitment_id:
            comm = self.contact_store.get_commitment(req.related_commitment_id)
            if comm is not None and comm.status == "paused" and comm.metadata.get("followup_reassessment"):
                self.contact_store.update_commitment(comm.id, {"reminder_count": comm.reminder_count + 1}, now=now)
                return
            if comm is not None and comm.status in {"active", "reminded"}:
                next_count = comm.reminder_count + 1
                reached_cap = comm.max_reminders > 0 and next_count >= comm.max_reminders
                next_due = None if reached_cap else (now + comm.followup_interval_seconds)
                if next_due is not None and comm.expires_at is not None and next_due >= comm.expires_at:
                    next_due = None
                self.contact_store.update_commitment(
                    comm.id, {"status": "reminded", "reminder_count": next_count, "next_followup_at": next_due}, now=now,
                )

    def record_media_receipt(
        self, request_id: str, *, channel: str, session_id: str = "", media_kind: ContactMediaKind,
        status: ContactReceiptStatus, external_message_id: str = "", provider_receipt: str = "",
        binding: str = "", reason: str = "", now: float | None = None,
    ) -> ContactReceiptRecord:
        current = float(self._clock()) if now is None else float(now)
        req = self.contact_store.get_request(request_id)
        if req is None:
            raise LookupError(f"找不到联系请求: {request_id}")
        receipt = self.contact_store.add_receipt(
            request_id=request_id, channel=channel, session_id=session_id or req.target_session_id,
            media_kind=media_kind, external_message_id=external_message_id, provider_receipt=provider_receipt,
            binding=binding or req.expected_binding, status=status, reason=reason,
            accepted_at=current if status in {"accepted", "delivered", "verified"} else None,
            delivered_at=current if status in {"delivered", "verified"} else None, now=current,
        )
        if status == "declined":
            self.mark_channel_declined(
                channel, reason=reason or "号主拒接", binding=binding or req.expected_binding,
                account_id=req.account_id, character_id=req.character_id, owner_id=req.owner_id, now=current,
            )
            self.contact_store.update_request(request_id, {"status": "declined", "unavailable_reason": reason}, now=current)
        elif status in {"delivered", "verified"} and req.delivered_at is None:
            self.contact_store.update_request(
                request_id, {"status": "delivered", "accepted_at": req.accepted_at or current, "delivered_at": current}, now=current,
            )
        elif status == "accepted" and req.accepted_at is None:
            self.contact_store.update_request(request_id, {"status": "accepted", "accepted_at": current}, now=current)
        return receipt

    async def recheck_uncertain_requests(
        self, *, account_id: str | None = None, character_id: str | None = None,
        owner_id: str | None = None, now: float | None = None,
    ) -> list[ContactRequestRecord]:
        current = float(self._clock()) if now is None else float(now)
        aid, cid, oid = self._current_scope(account_id=account_id, character_id=character_id, owner_id=owner_id)
        targets = self._targets_by_channel(account_id=aid, character_id=cid, owner_id=oid)
        reconciled: list[ContactRequestRecord] = []
        for req in self.contact_store.list_requests(account_id=aid, character_id=cid, owner_id=oid, statuses=("uncertain",)):
            receipts = self.contact_store.list_receipts(request_id=req.id, statuses=("uncertain", "accepted"))
            if not receipts:
                continue
            resolved_status: ContactReceiptStatus = "uncertain"
            last_reason = ""
            for rc in receipts:
                outcome = await self._bridge().recheck_receipt(rc, targets.get(rc.channel))
                last_reason = outcome.reason or last_reason
                self.contact_store.update_receipt(
                    rc.id,
                    {
                        "status": outcome.status, "provider_receipt": outcome.provider_receipt or rc.provider_receipt,
                        "reason": outcome.reason or rc.reason, "rechecked_at": current,
                        "accepted_at": rc.accepted_at or (current if outcome.status in {"accepted", "delivered", "verified"} else None),
                        "delivered_at": rc.delivered_at or (current if outcome.status in {"delivered", "verified"} else None),
                    },
                    now=current,
                )
                if outcome.status in {"verified", "delivered"}:
                    resolved_status = outcome.status
                elif outcome.status == "rejected" and resolved_status == "uncertain":
                    resolved_status = "rejected"
            if resolved_status in {"verified", "delivered"}:
                updated = self.contact_store.update_request(
                    req.id,
                    {"status": "delivered", "accepted_at": req.accepted_at or current, "delivered_at": current, "unavailable_reason": None},
                    now=current,
                )
                self._after_delivery_state_transition(updated, resolved_status, now=current)
                reconciled.append(updated)
            elif resolved_status == "rejected":
                reconciled.append(
                    self.contact_store.update_request(
                        req.id, {"status": "unavailable", "unavailable_reason": last_reason or "回执核对确认未送达"}, now=current,
                    )
                )
        return reconciled

    def _authorized_memory_summaries(self, *, account_id: str, target_channel: str) -> list[dict[str, str]]:
        if not target_channel or target_channel == "chat":
            return []
        sharing = getattr(self.runtime, "private_sharing", None)
        social = getattr(self.runtime, "social", None)
        if sharing is None or social is None:
            return []
        char = getattr(self.runtime, "character", None) or {}
        try:
            auth = social.owner_authorization(char)
        except ValueError:
            return []
        grant = next((c for c in auth.channels if c.channel == target_channel), None)
        if grant is None or not grant.connected or not grant.owner_uid or not grant.binding:
            return []
        try:
            options = sharing.options(char, account_id)
        except Exception:
            return []
        if not options.enabled or not options.grants:
            return []
        allowed_ids = {
            g.memory_id for g in options.grants
            if g.platform == grant.platform and g.uid == grant.owner_uid
        }
        if not allowed_ids:
            return []
        return [
            {"id": item.id, "summary": safe_summary(item.content, max_len=160)}
            for item in options.memories
            if item.id in allowed_ids
        ]

    def shared_cross_channel_context(
        self, *, account_id: str | None = None, character_id: str | None = None, owner_id: str | None = None,
        target_channel: str = "", limit: int = 8,
    ) -> dict[str, Any]:
        aid, cid, oid = self._current_scope(account_id=account_id, character_id=character_id, owner_id=owner_id)
        commitments = [
            {
                "id": c.id, "title": safe_summary(c.title, max_len=120), "summary": safe_summary(c.summary, max_len=240),
                "status": c.status, "due_at": c.due_at, "expires_at": c.expires_at,
                **({"followup_reassessment": c.metadata["followup_reassessment"]}
                   if c.status == "paused" and c.metadata.get("followup_reassessment") else {}),
                "reminder_count": c.reminder_count, "max_reminders": c.max_reminders, "origin_channel": c.origin_channel,
            }
            for c in self.contact_store.list_commitments(
                account_id=aid, character_id=cid, owner_id=oid, statuses=("active", "reminded", "paused"), limit=limit,
            )
            if c.status != "paused" or c.metadata.get("followup_reassessment")
        ]
        task_progress = [
            {
                "request_id": r.id, "task_id": r.related_task_id, "goal_id": r.related_goal_id,
                "summary": safe_summary(r.task_origin.approved_summary if r.task_origin and r.task_origin.approved_summary else r.summary, max_len=240),
                "progress_status": r.task_origin.progress_status if r.task_origin else r.status,
                "origin_channel": r.task_origin.origin_channel if r.task_origin else r.target_channel,
                "status": r.status,
            }
            for r in self.contact_store.list_requests(
                account_id=aid, character_id=cid, owner_id=oid, kind="task_report", limit=limit,
            )
        ]
        st = self.contact_store.load_state(aid, cid, oid)
        pref = self._bridge().preferred_channel(account_id=aid, character_id=cid, owner_id=oid) or ""
        return {
            "preferred_channel": pref,
            "contact_state": {
                "unreplied_daily_shares": st.unreplied_daily_shares,
                "daily_willingness": st.daily_willingness,
                "last_owner_reply_at": st.last_owner_reply_at,
                "last_owner_reply_channel": st.last_owner_reply_channel,
                "declined_channels": sorted(st.declined_channels),
            },
            "authorized_memory_summaries": self._authorized_memory_summaries(
                account_id=aid, target_channel=target_channel,
            ),
            "commitments": commitments,
            "task_progress": task_progress,
        }

    def enqueue_task_report(
        self, task_origin: TaskOriginScope, *, reason: str, summary: str, dedup_key: str,
        required_media: Sequence[ContactMediaKind] | None = None, valid_until: float | None = None,
        now: float | None = None,
    ) -> ContactRequestRecord:
        return self.plan_contact_request(
            kind="task_report", reason=reason, summary=summary, dedup_key=dedup_key,
            related_goal_id=task_origin.goal_id or None, related_task_id=task_origin.task_id or None,
            task_origin=task_origin, required_media=required_media or ["text"], valid_until=valid_until,
            account_id=task_origin.account_id or None, character_id=task_origin.character_id or None,
            owner_id=task_origin.owner_id or None, now=now,
        )

    async def send_daily_share(
        self, *, share_source: ShareSource, reason: str, summary: str, dedup_key: str,
        required_media: Sequence[ContactMediaKind] | None = None, explicit_channel: str = "",
        account_id: str | None = None, character_id: str | None = None, owner_id: str | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        current = float(self._clock()) if now is None else float(now)
        aid, cid, oid = self._current_scope(account_id=account_id, character_id=character_id, owner_id=owner_id)
        allowed, gate_reason = self.evaluate_daily_share_gate(
            share_source=share_source, account_id=aid, character_id=cid, owner_id=oid, now=current,
        )
        if not allowed:
            return {"ok": False, "gated": gate_reason, "request": None}
        req = self.plan_contact_request(
            kind="daily_share", share_source=share_source, reason=reason, summary=summary, dedup_key=dedup_key,
            explicit_channel=explicit_channel, required_media=required_media or ["text"],
            account_id=aid, character_id=cid, owner_id=oid, now=current,
        )
        if req.status != "planned":
            return {"ok": False, "gated": req.status, "reason": req.unavailable_reason, "request": req}
        dispatched = await self.dispatch_request(req.id, now=current)
        return {
            "ok": dispatched.status in {"accepted", "delivered"},
            "gated": None if dispatched.status in {"accepted", "delivered"} else dispatched.status,
            "reason": dispatched.unavailable_reason,
            "request": dispatched,
        }

    async def tick_owner_contacts(
        self, *, now: float | None = None, account_id: str | None = None, character_id: str | None = None,
        owner_id: str | None = None, daily_share_candidates: Sequence[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        current = float(self._clock()) if now is None else float(now)
        aid, cid, oid = self._current_scope(account_id=account_id, character_id=character_id, owner_id=owner_id)
        policy = self._policy()
        expired_commitments: list[str] = []
        reassessment_needed: list[str] = []
        for comm in self.contact_store.list_commitments(account_id=aid, character_id=cid, owner_id=oid, statuses=("active", "reminded")):
            if comm.expires_at is not None and current >= comm.expires_at:
                self.contact_store.update_commitment(comm.id, {"status": "expired", "next_followup_at": None}, now=current)
                expired_commitments.append(comm.id)
            elif self._missed_followup(comm, current):
                if self._hold_missed_followup(comm, current):
                    reassessment_needed.append(comm.id)

        rechecked = await self.recheck_uncertain_requests(account_id=aid, character_id=cid, owner_id=oid, now=current)

        for pending_req in self.contact_store.list_requests(account_id=aid, character_id=cid, owner_id=oid, statuses=("planned", "queued")):
            if current > pending_req.valid_until:
                self.contact_store.update_request(pending_req.id, {"status": "expired", "unavailable_reason": "超过有效时间"}, now=current)

        if not policy.enabled or not getattr(policy, "proactive_contact_enabled", True):
            return {"rechecked": [r.id for r in rechecked], "expired_commitments": expired_commitments,
                    "reassessment_needed": reassessment_needed, "dispatched": [], "skipped": "disabled"}

        dispatched: list[ContactRequestRecord] = []
        in_quiet = is_in_quiet_hours(current, self._business_tz(), policy.quiet_hours_start, policy.quiet_hours_end)

        if not in_quiet:
            for comm in self.contact_store.list_commitments(account_id=aid, character_id=cid, owner_id=oid, statuses=("active", "reminded")):
                if comm.next_followup_at is None or comm.next_followup_at > current:
                    continue
                if comm.max_reminders > 0 and comm.reminder_count >= comm.max_reminders:
                    continue
                if self.contact_store.list_requests(related_commitment_id=comm.id, statuses=("uncertain",)):
                    continue
                dedup = f"commitment:{comm.id}:r{comm.reminder_count + 1}"
                req = self.plan_contact_request(
                    kind="commitment_followup", reason=f"约定提醒：{comm.title}",
                    summary=f"提醒一下我们的约定「{comm.title}」：{comm.summary}", dedup_key=dedup,
                    related_commitment_id=comm.id, related_goal_id=comm.goal_id, related_task_id=comm.task_id,
                    required_media=comm.required_media, valid_until=comm.expires_at,
                    account_id=aid, character_id=cid, owner_id=oid, now=current,
                )
                dispatched.append(await self.dispatch_request(req.id, now=current) if req.status == "planned" else req)

            for queued_req in self.contact_store.list_requests(
                account_id=aid, character_id=cid, owner_id=oid, kind="task_report", statuses=("planned", "queued"),
            ):
                dispatched.append(await self.dispatch_request(queued_req.id, now=current))

        for cand in daily_share_candidates or ():
            source: ShareSource = str(cand.get("share_source") or "experience")  # type: ignore[assignment]
            reason = str(cand.get("reason") or "日常分享")
            summary = str(cand.get("summary") or "")
            if not summary.strip():
                continue
            dedup = str(cand.get("dedup_key") or f"daily_share:{content_hash([source, reason, summary])[:12]}")
            out = await self.send_daily_share(
                share_source=source, reason=reason, summary=summary, dedup_key=dedup,
                required_media=cand.get("required_media") or ["text"],
                account_id=aid, character_id=cid, owner_id=oid, now=current,
            )
            if out.get("request") is not None:
                dispatched.append(out["request"])
            if out.get("ok"):
                break

        return {
            "rechecked": [r.id for r in rechecked],
            "expired_commitments": expired_commitments,
            "reassessment_needed": reassessment_needed,
            "dispatched": [{"id": r.id, "kind": r.kind, "channel": r.target_channel, "status": r.status} for r in dispatched],
            "skipped": None,
        }

    def status_summary(
        self, *, account_id: str | None = None, character_id: str | None = None, owner_id: str | None = None,
    ) -> dict[str, Any]:
        aid, cid, oid = self._current_scope(account_id=account_id, character_id=character_id, owner_id=owner_id)
        st = self.contact_store.load_state(aid, cid, oid)
        open_commitments = self.contact_store.list_commitments(account_id=aid, character_id=cid, owner_id=oid, statuses=("active", "reminded"))
        reassessment = self.contact_store.list_commitments(account_id=aid, character_id=cid, owner_id=oid, statuses=("paused",))
        uncertain = self.contact_store.list_requests(account_id=aid, character_id=cid, owner_id=oid, statuses=("uncertain",))
        return {
            "preferred_channel": self._bridge().preferred_channel(account_id=aid, character_id=cid, owner_id=oid) or "",
            "unreplied_daily_shares": st.unreplied_daily_shares,
            "fresh_share_attempts_since_reply": st.fresh_share_attempts_since_reply,
            "daily_willingness": st.daily_willingness,
            "last_owner_reply_at": st.last_owner_reply_at,
            "last_owner_reply_channel": st.last_owner_reply_channel,
            "declined_channels": sorted(st.declined_channels),
            "active_commitments": len(open_commitments),
            "commitments_requiring_reassessment": sum(bool(item.metadata.get("followup_reassessment")) for item in reassessment),
            "uncertain_requests": len(uncertain),
        }
