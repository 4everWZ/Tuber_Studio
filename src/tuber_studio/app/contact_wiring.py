"""L4 wiring bridging OwnerContactService (C), SocialService (D), and PrivateCallManager (F)."""

from __future__ import annotations

import logging
import time
from typing import Any

from ..agent.heartbeat.contact_models import (
    ContactChannelTarget,
    ContactDeliveryOutcome,
    ContactReceiptRecord,
    ContactRequestRecord,
    VerifiedOwnerUtterance,
)
from ..agent.heartbeat.contact_rules import is_channel_declined, is_control_or_approval_text
from ..agent.social.models import Update
from ..agent.voice.calls import MediaStateUpdate, PrivateCallManager
from ..agent.voice.control_specs import (
    private_call_policy,
    private_call_policy_version,
    save_private_call_policy,
)
from ..agent.voice.policy import (
    STUDIO_CHANNEL,
    CallAuthorizationDecision,
    CallInitiationRequest,
    CallType,
    ContactDecision,
    PrivateCallPolicy,
    check_native_call_capability,
    is_in_quiet_hours,
)
from ..core.models import content_hash
from ..core.social import VerifiedDirectMessageEvent

logger = logging.getLogger(__name__)

CALL_DECLINE_COOLDOWN_SECONDS = 3600.0
MAX_VERIFIED_DM_AGE_SECONDS = 1800.0


def _social_auth(runtime: Any) -> Any | None:
    social = getattr(runtime, "social", None)
    if social is None or not callable(getattr(social, "owner_authorization", None)):
        return None
    try:
        return social.owner_authorization()
    except ValueError:
        return None


def _is_social_channel(runtime: Any, channel: str) -> bool:
    hub = getattr(runtime, "plugins", None)
    registry = hub.get_registry("channel") if hub is not None and callable(getattr(hub, "get_registry", None)) else None
    plugin = registry.get(channel) if registry is not None and callable(getattr(registry, "get", None)) else None
    meta = getattr(plugin, "meta", None)
    if meta is not None and "social" in (getattr(meta, "capabilities", None) or ()):
        return True
    auth = _social_auth(runtime)
    return bool(auth is not None and any(item.channel == channel for item in auth.channels))


def sync_studio_incoming_calls_to_social(runtime: Any, enabled: bool) -> None:
    """Keep SocialPolicy.studio_incoming_calls synchronized when PrivateCallPolicy changes."""
    social = getattr(runtime, "social", None)
    if social is None:
        return
    try:
        current = social.policy()
        if bool(current.studio_incoming_calls) == bool(enabled):
            return
        updated = current.model_copy(update={"studio_incoming_calls": bool(enabled)})
        social.save_policy(Update(revision=social.revision(), policy=updated))
    except ValueError:
        logger.debug("Skipped syncing studio_incoming_calls to social before identity was ready", exc_info=True)


def sync_studio_incoming_calls_from_social(runtime: Any, enabled: bool) -> None:
    """Keep PrivateCallPolicy.incoming_enabled synchronized when SocialPolicy changes."""
    store = getattr(runtime, "store", None)
    if store is None:
        return
    current = private_call_policy(store)
    if bool(current.incoming_enabled) != bool(enabled):
        save_private_call_policy(store, {"incoming_enabled": bool(enabled)})
    call_manager = getattr(runtime, "private_call", None)
    if call_manager is not None and callable(getattr(call_manager, "reconcile", None)):
        call_manager.reconcile()


def reconcile_private_calls(runtime: Any) -> None:
    """Reconcile active/ringing calls immediately after social policy, override, or binding changes."""
    call_manager = getattr(runtime, "private_call", None)
    if call_manager is not None and callable(getattr(call_manager, "reconcile", None)):
        call_manager.reconcile()


class RealCallContactPolicy:
    """Bridges PrivateCallManager (F) with OwnerContactService (C) for decline feedback & anti-redial."""

    def __init__(self, runtime: Any, *, decline_cooldown_seconds: float = CALL_DECLINE_COOLDOWN_SECONDS) -> None:
        self.runtime = runtime
        self.decline_cooldown_seconds = float(decline_cooldown_seconds)

    def _current_binding(self, channel: str) -> str:
        if channel == STUDIO_CHANNEL:
            ident = getattr(getattr(self.runtime, "tasks", None), "identity", None)
            return f"studio:{getattr(ident, 'principal', '')}" if ident is not None else "studio"
        auth = _social_auth(self.runtime)
        if auth is None:
            return ""
        grant = next((item for item in auth.channels if item.channel == channel), None)
        return grant.binding if grant is not None else ""

    def _contact_request_id(self, call_view: dict[str, Any]) -> str | None:
        req_id = str(call_view.get("request_id") or "")
        if req_id.startswith("contact:"):
            return req_id.removeprefix("contact:")
        related = call_view.get("related_item")
        if isinstance(related, dict) and related.get("contact_request_id"):
            return str(related["contact_request_id"])
        return None

    def evaluate_call_contact(
        self,
        *,
        account_id: str,
        character_id: str,
        request: CallInitiationRequest,
        now: float,
    ) -> ContactDecision:
        if not request.reason.strip():
            return ContactDecision(allowed=False, reason="缺少联系原因", contact_state="invalid")
        store = getattr(self.runtime, "store", None)
        if store is not None and store.get("browsing_review_session", {}).get("state") in {"starting", "running"}:
            return ContactDecision(allowed=False, reason="验收期间不发起主动来电", contact_state="review_paused")

        owner_contact = getattr(self.runtime, "owner_contact", None)
        if owner_contact is not None:
            state = owner_contact.state(account_id=account_id, character_id=character_id)
            binding = self._current_binding(request.channel)
            target = ContactChannelTarget(
                channel=request.channel,
                platform=request.channel,
                owner_binding=binding,
                available=True,
            )
            declined, decl_reason = is_channel_declined(state, request.channel, target, now)
            if declined:
                return ContactDecision(
                    allowed=False,
                    reason=decl_reason or "号主已拒接来电，冷却中暂不再拨",
                    contact_state="declined",
                )
            related = request.related_item if isinstance(request.related_item, dict) else {}
            commitment_id = str(related.get("commitment_id") or related.get("id") or "").strip()
            if commitment_id:
                comm = owner_contact.get_commitment(commitment_id)
                if comm is not None and comm.status in {"completed", "cancelled", "expired", "paused"}:
                    return ContactDecision(
                        allowed=False,
                        reason="对应约定已结束或暂停，无需再拨",
                        contact_state="completed",
                        appointment_id=commitment_id,
                    )

        appointment_id = (
            str(request.related_item.get("id"))
            if isinstance(request.related_item, dict) and request.related_item.get("id")
            else None
        )
        return ContactDecision(
            allowed=True,
            reason="contact_eligible",
            contact_state="eligible",
            appointment_id=appointment_id,
            dedupe_key=request.request_id,
        )

    def on_call_rejected(self, call_view: dict[str, Any], *, reason: str = "", now: float | None = None) -> None:
        owner_contact = getattr(self.runtime, "owner_contact", None)
        if owner_contact is None:
            return
        ts = float(call_view.get("updated_at") or time.time()) if now is None else float(now)
        channel = str(call_view.get("channel") or STUDIO_CHANNEL)
        binding = self._current_binding(channel)
        owner_contact.mark_channel_declined(
            channel,
            reason=reason or "号主拒接来电，冷却中不再连拨",
            until=ts + self.decline_cooldown_seconds,
            binding=binding,
            account_id=str(call_view.get("account_id") or ""),
            character_id=str(call_view.get("character_id") or ""),
            now=ts,
        )
        contact_req_id = self._contact_request_id(call_view)
        if contact_req_id and owner_contact.contact_store.get_request(contact_req_id) is not None:
            owner_contact.record_media_receipt(
                contact_req_id,
                channel=channel,
                session_id=str(call_view.get("preferred_session") or call_view.get("origin_session") or ""),
                media_kind="call",
                status="declined",
                external_message_id=str(call_view.get("call_id") or ""),
                binding=binding,
                reason=reason or "号主拒接来电",
                now=ts,
            )

    def on_call_answered(self, call_view: dict[str, Any], *, now: float | None = None) -> None:
        owner_contact = getattr(self.runtime, "owner_contact", None)
        if owner_contact is None:
            return
        ts = float(call_view.get("updated_at") or time.time()) if now is None else float(now)
        channel = str(call_view.get("channel") or STUDIO_CHANNEL)
        owner_contact.clear_channel_declined(
            channel,
            account_id=str(call_view.get("account_id") or ""),
            character_id=str(call_view.get("character_id") or ""),
            now=ts,
        )
        contact_req_id = self._contact_request_id(call_view)
        if contact_req_id and owner_contact.contact_store.get_request(contact_req_id) is not None:
            owner_contact.record_media_receipt(
                contact_req_id,
                channel=channel,
                session_id=str(call_view.get("preferred_session") or call_view.get("origin_session") or ""),
                media_kind="call",
                status="delivered",
                external_message_id=str(call_view.get("call_id") or ""),
                binding=self._current_binding(channel),
                reason="号主已接听",
                now=ts,
            )


class RealCallAuthorizationPolicy:
    """Unifies PrivateCallPolicy with SocialService owner authorization, overrides, and sharing revisions."""

    def __init__(self, runtime: Any) -> None:
        self.runtime = runtime
        self.store = runtime.store

    def current_auth_version(self, *, account_id: str, character_id: str) -> str:
        policy_ver = private_call_policy_version(self.store)
        social_rev = ""
        override_stamp: list[tuple[str, str, float]] = []
        social = getattr(self.runtime, "social", None)
        if social is not None:
            try:
                social_rev = str(social.revision())
                override_stamp = [
                    (ov.id, ov.channel, float(ov.expires_at))
                    for ov in social.list_overrides()
                ]
            except ValueError:
                social_rev = ""
        sharing_rev = ""
        sharing = getattr(self.runtime, "private_sharing", None)
        if sharing is not None and account_id:
            try:
                char = getattr(self.runtime, "character", None) or {}
                sharing_rev = str(sharing.options(char, account_id).revision)
            except Exception:
                sharing_rev = ""
        return content_hash(
            ["private_call_auth_v2", account_id, character_id, int(policy_ver), social_rev, override_stamp, sharing_rev]
        )[:24]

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
    ) -> CallAuthorizationDecision:
        current_version = self.current_auth_version(account_id=account_id, character_id=character_id)
        ops = getattr(self.runtime, "operations", None)
        if ops is not None and callable(getattr(ops, "policy", None)) and ops.policy().get("emergency"):
            return CallAuthorizationDecision(
                allowed=False,
                reason="emergency_stop",
                auth_version=current_version,
                revoked=True,
            )
        if auth_version is not None and auth_version != current_version:
            return CallAuthorizationDecision(
                allowed=False,
                reason="authorization_version_changed",
                auth_version=current_version,
                revoked=True,
            )

        policy = private_call_policy(self.store)
        if policy.paused:
            return CallAuthorizationDecision(
                allowed=False,
                reason="call_policy_paused",
                auth_version=current_version,
                revoked=True,
            )

        auth = _social_auth(self.runtime)
        if channel == STUDIO_CHANNEL:
            studio_enabled = bool(auth.studio_incoming_calls) if auth is not None else bool(policy.incoming_enabled)
            if not studio_enabled:
                return CallAuthorizationDecision(
                    allowed=False,
                    reason="incoming_calls_disabled",
                    auth_version=current_version,
                )
        else:
            if not policy.incoming_enabled:
                return CallAuthorizationDecision(
                    allowed=False,
                    reason="incoming_calls_disabled",
                    auth_version=current_version,
                )

        if channel not in policy.allowed_channels:
            return CallAuthorizationDecision(
                allowed=False,
                reason="channel_not_authorized",
                auth_version=current_version,
                channel_allowed=False,
            )

        if channel != STUDIO_CHANNEL and _is_social_channel(self.runtime, channel):
            grant = next((item for item in (auth.channels if auth is not None else ()) if item.channel == channel), None)
            if grant is None or not grant.enabled or not grant.connected or not grant.owner_uid or not grant.binding:
                return CallAuthorizationDecision(
                    allowed=False,
                    reason="channel_owner_not_verified",
                    auth_version=current_version,
                    channel_allowed=False,
                    revoked=True,
                )
            if not grant.permissions.incoming_calls:
                return CallAuthorizationDecision(
                    allowed=False,
                    reason="channel_incoming_calls_not_authorized",
                    auth_version=current_version,
                    channel_allowed=False,
                )
            if session_id and grant.thread_id and session_id != grant.thread_id:
                return CallAuthorizationDecision(
                    allowed=False,
                    reason="session_mismatch",
                    auth_version=current_version,
                    channel_allowed=False,
                    revoked=True,
                )

        if call_type not in policy.allowed_types:
            return CallAuthorizationDecision(
                allowed=False,
                reason="call_type_not_authorized",
                auth_version=current_version,
                type_allowed=False,
            )
        if is_in_quiet_hours(policy, now) and not (call_type == "urgent" and policy.allow_urgent_during_quiet_hours):
            return CallAuthorizationDecision(
                allowed=False,
                reason="quiet_hours_active",
                auth_version=current_version,
                quiet_hours_blocked=True,
            )
        return CallAuthorizationDecision(
            allowed=True,
            reason="authorized",
            auth_version=current_version,
        )


class _WiredPrivateCallManager(PrivateCallManager):
    """L4-assembled PrivateCallManager keeping studio call config, decline feedback, and media reset aligned."""

    def __init__(self, runtime: Any) -> None:
        self._contact_bridge = RealCallContactPolicy(runtime)
        self._auth_bridge = RealCallAuthorizationPolicy(runtime)
        super().__init__(
            runtime,
            contact_policy=self._contact_bridge,
            auth_policy=self._auth_bridge,
        )

    def policy(self) -> PrivateCallPolicy:
        base = super().policy()
        auth = _social_auth(self.runtime)
        if auth is None:
            return base
        if bool(base.incoming_enabled) == bool(auth.studio_incoming_calls):
            return base
        return base.model_copy(update={"incoming_enabled": bool(auth.studio_incoming_calls)})

    def update_policy(self, patch: PrivateCallPolicy | dict[str, Any], *, now: float | None = None) -> dict[str, Any]:
        if isinstance(patch, PrivateCallPolicy):
            changes = patch.model_dump(exclude_unset=True)
        elif isinstance(patch, dict):
            changes = dict(patch)
        else:
            changes = {}
        if "incoming_enabled" in changes:
            sync_studio_incoming_calls_to_social(self.runtime, bool(changes["incoming_enabled"]))
        return super().update_policy(patch, now=now)

    def reject_call(self, call_id: str, *, reason: str = "owner_rejected", now: float | None = None) -> dict[str, Any]:
        view = super().reject_call(call_id, reason=reason, now=now)
        self._contact_bridge.on_call_rejected(view, reason=reason, now=now)
        return view

    def answer_call(self, call_id: str, *, now: float | None = None) -> dict[str, Any]:
        view = super().answer_call(call_id, now=now)
        self._contact_bridge.on_call_answered(view, now=now)
        return view

    def update_media_state(
        self, call_id: str, patch: MediaStateUpdate, *, now: float | None = None
    ) -> dict[str, Any]:
        is_active = bool(patch.enabled and patch.state in {"requesting", "live"})
        normalized = patch.model_copy(
            update={
                "enabled": is_active,
                "source_id": patch.source_id if is_active else None,
                "label": patch.label if is_active else "",
            }
        )
        return super().update_media_state(call_id, normalized, now=now)


def _wire_verified_dm_subscriber(runtime: Any) -> None:
    social = getattr(runtime, "social", None)
    owner_contact = getattr(runtime, "owner_contact", None)
    if social is None or owner_contact is None:
        return
    if getattr(runtime, "_owner_contact_dm_subscriber", None) is not None:
        return

    def on_verified_dm(event: VerifiedDirectMessageEvent) -> None:
        if not isinstance(event, VerifiedDirectMessageEvent):
            return
        if event.forwarded or event.quoted or event.voice or event.is_approval_response:
            return
        text = str(event.text or "").strip()
        if not text or is_control_or_approval_text(text):
            return
        if float(event.at) <= 0.0:
            return

        auth = _social_auth(runtime)
        if auth is None:
            return
        char = getattr(runtime, "character", None) or {}
        if event.scope_key != auth.scope_key or str(char.get("id") or "") != auth.character_id:
            return

        grant = next((item for item in auth.channels if item.channel == event.channel), None)
        if (
            grant is None
            or not grant.enabled
            or not grant.connected
            or not grant.permissions.chat
            or not grant.owner_uid
            or not grant.binding
            or grant.owner_uid != event.owner_uid
            or grant.binding != event.binding
        ):
            return
        if grant.epoch and event.epoch and grant.epoch != event.epoch:
            return
        if grant.account_id and event.account_id and grant.account_id != event.account_id:
            return
        if grant.thread_id and event.thread_id and grant.thread_id != event.thread_id:
            return

        owners = social.owner_endpoints(char)
        if owners.get((event.platform, event.owner_uid)) != grant.binding:
            return

        acct = social.account(event.channel)
        if acct is not None and acct.get("granted_at") and float(event.at) < float(acct["granted_at"]):
            return
        policy = runtime.heartbeat.policy() if getattr(runtime, "heartbeat", None) is not None else None
        ttl = float(getattr(policy, "contact_request_ttl_seconds", MAX_VERIFIED_DM_AGE_SECONDS))
        max_age = min(ttl, MAX_VERIFIED_DM_AGE_SECONDS)
        if (time.time() - float(event.at)) > max_age:
            return

        ident = getattr(getattr(runtime, "tasks", None), "identity", None)
        studio_owner_id = str(getattr(ident, "principal", "") or "")
        utterance = VerifiedOwnerUtterance(
            utterance_id=f"social:{event.channel}:{event.event_id}",
            account_id=str(auth.account_id or ""),
            character_id=str(auth.character_id or ""),
            owner_id=studio_owner_id,
            channel=event.channel,
            session_id=event.thread_id,
            text=text,
            at=float(event.at),
            owner_binding=grant.binding,
            authority_epoch=grant.epoch,
            verified=True,
            is_direct_owner=True,
            quoted=False,
            forwarded=False,
            is_approval_response=False,
        )
        owner_contact.record_verified_owner_utterance(utterance)

    social.subscribe_verified_dm(on_verified_dm)
    runtime._owner_contact_dm_subscriber = on_verified_dm


def _wire_contact_adapter_call_hooks(runtime: Any, call_manager: PrivateCallManager) -> None:
    owner_contact = getattr(runtime, "owner_contact", None)
    adapter = getattr(owner_contact, "_default_bridge", None)
    if adapter is None or not callable(getattr(adapter, "bind_call_hooks", None)):
        return

    def studio_call_target() -> ContactChannelTarget | None:
        auth = _social_auth(runtime)
        policy = call_manager.policy()
        cap = check_native_call_capability(runtime, STUDIO_CHANNEL, ("audio",))
        ident = getattr(getattr(runtime, "tasks", None), "identity", None)
        binding = f"studio:{getattr(ident, 'principal', '')}" if ident is not None else "studio"
        account_id = str(auth.account_id) if auth is not None else ""
        character_id = str((getattr(runtime, "character", None) or {}).get("id") or "")
        auth_ver = call_manager.auth_policy.current_auth_version(account_id=account_id, character_id=character_id)
        available = bool(policy.incoming_enabled and not policy.paused and cap.supported and not (auth and auth.emergency))
        reason = ""
        if auth and auth.emergency:
            reason = "紧急停止中，已暂停主动来电"
        elif policy.paused:
            reason = "主动来电已暂停"
        elif not policy.incoming_enabled:
            reason = "工坊主动来电未开启"
        elif not cap.supported:
            reason = cap.reason or "工坊实时语音服务未配置"
        return ContactChannelTarget(
            channel=STUDIO_CHANNEL,
            platform=STUDIO_CHANNEL,
            session_id="",
            owner_binding=binding,
            authority_epoch=auth_ver,
            capabilities=["call"],
            available=available,
            preferred=False,
            unavailable_reason=reason,
        )

    def dispatch_call(request: ContactRequestRecord, target: ContactChannelTarget) -> ContactDeliveryOutcome:
        call_type_map: dict[str, CallType] = {
            "daily_share": "companion",
            "commitment_followup": "appointment",
            "task_report": "followup",
            "urgent_fault": "urgent",
        }
        related_item: dict[str, Any] = {"contact_request_id": request.id}
        if request.related_commitment_id:
            related_item["id"] = request.related_commitment_id
            related_item["commitment_id"] = request.related_commitment_id
        call_req = CallInitiationRequest(
            request_id=f"contact:{request.id}",
            reason=request.reason,
            related_item=related_item,
            preferred_session=request.target_session_id or target.session_id or None,
            origin_session=request.task_origin.origin_session_id if request.task_origin else None,
            channel=target.channel,
            call_type=call_type_map.get(request.kind, "companion"),
            requested_media=["audio", "camera"] if "video_call" in request.required_media else ["audio"],
            topic=request.summary[:500],
        )
        now = float(owner_contact._clock()) if owner_contact is not None else time.time()
        outcome = call_manager.initiate_incoming(call_req, now=now)
        if outcome.accepted and outcome.call is not None:
            return ContactDeliveryOutcome(
                status="accepted",
                external_message_id=str(outcome.call["call_id"]),
                provider_receipt=str(outcome.call["call_id"]),
                media_kind="call",
                reason="ringing",
            )
        if outcome.denied_by == "contact_policy" and outcome.contact and outcome.contact.contact_state == "declined":
            return ContactDeliveryOutcome(
                status="declined",
                media_kind="call",
                reason=outcome.reason or "号主拒接来电",
            )
        return ContactDeliveryOutcome(
            status="unavailable",
            media_kind="call",
            reason=outcome.reason or "来电未获准或渠道不支持原生来电",
        )

    def recheck_call(receipt: ContactReceiptRecord, target: ContactChannelTarget | None) -> ContactDeliveryOutcome:
        del target
        if not receipt.external_message_id:
            return ContactDeliveryOutcome(status=receipt.status, media_kind="call", reason="缺少通话标识")
        try:
            view = call_manager.get_call(receipt.external_message_id)
        except Exception:
            return ContactDeliveryOutcome(status="unavailable", media_kind="call", reason="通话记录不存在或作用域已变化")
        state_map = {
            "ringing": "accepted",
            "active": "delivered",
            "ended": "delivered",
            "rejected": "declined",
            "missed": "unavailable",
            "cancelled": "cancelled",
        }
        return ContactDeliveryOutcome(
            status=state_map.get(str(view.get("state") or ""), "uncertain"),  # type: ignore[arg-type]
            external_message_id=receipt.external_message_id,
            provider_receipt=receipt.external_message_id,
            media_kind="call",
            reason=str((view.get("receipts") or {}).get("end_reason") or view.get("state") or ""),
        )

    adapter.bind_call_hooks(
        target_provider=studio_call_target,
        dispatcher=dispatch_call,
        rechecker=recheck_call,
    )


def bind_voice_messages(runtime: Any, notify: Any) -> None:
    """A voice receipt is issued only once audio and its Chat turn have been saved."""
    from ..agent.chat.voice_messages import deliver_chat_voice_message

    contacts = runtime.owner_contact

    async def deliver(request: ContactRequestRecord, *, now: float) -> ContactDeliveryOutcome:
        conversation = request.target_session_id
        if request.related_commitment_id:
            commitment = contacts.contact_store.get_commitment(request.related_commitment_id)
            if not commitment:
                return ContactDeliveryOutcome(status="cancelled", media_kind="voice", reason="约定已失效")
            if commitment.origin_channel == "chat":
                conversation = commitment.origin_session_id
        result = await deliver_chat_voice_message(
            runtime, request_id=request.id, text=request.summary, conversation_id=conversation,
            contact_request_id=request.id, expected_owner_id=request.owner_id,
            expected_account_id=request.account_id, expected_character_id=request.character_id,
            expected_authority_epoch=request.expected_authority_epoch, expires_at=request.valid_until,
            notify_delivery=notify, now=now,
        )
        return ContactDeliveryOutcome(
            status=result["status"], media_kind="voice", external_message_id=result["external_message_id"],
            provider_receipt=result["provider_receipt"], reason=result["diagnostic"],
        )

    contacts._default_bridge.chat_voice_delivery = deliver


def wire_owner_contact_bridges(runtime: Any) -> None:
    """Connect C (OwnerContactService), D (SocialService), and F (PrivateCallManager) on a real Runtime."""
    _wire_verified_dm_subscriber(runtime)
    call_manager = getattr(runtime, "private_call", None)
    if call_manager is None:
        call_manager = _WiredPrivateCallManager(runtime)
        runtime.private_call = call_manager
    _wire_contact_adapter_call_hooks(runtime, call_manager)
