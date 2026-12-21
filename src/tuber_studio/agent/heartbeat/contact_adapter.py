"""Protocol and typed runtime adapter for Chat / D (social) / F (call) owner contact."""

from __future__ import annotations

import inspect
import time
from collections.abc import Callable
from typing import Any, Protocol, runtime_checkable

from ...core.social import ProactiveDeliveryRequest
from .bus import HeartbeatEvent
from .contact_models import (
    ContactChannelTarget,
    ContactDeliveryOutcome,
    ContactReceiptRecord,
    ContactRequestRecord,
)

_NATIVE_CALL_CAPS = frozenset({"call", "native_call", "native_voice_call", "native_video_call"})


@runtime_checkable
class ChannelBridgeProtocol(Protocol):
    """Protocol for D (social) or F (workshop call) integration without coupling to concrete modules."""

    def query_owner_targets(
        self,
        *,
        account_id: str,
        character_id: str,
        owner_id: str,
    ) -> list[ContactChannelTarget]: ...

    def preferred_channel(
        self,
        *,
        account_id: str,
        character_id: str,
        owner_id: str,
    ) -> str | None: ...

    async def dispatch_contact(
        self,
        request: ContactRequestRecord,
        target: ContactChannelTarget,
    ) -> ContactDeliveryOutcome: ...

    async def recheck_receipt(
        self,
        receipt: ContactReceiptRecord,
        target: ContactChannelTarget | None,
    ) -> ContactDeliveryOutcome: ...


class SocialRuntimeAdapter:
    """Typed adapter reusing `runtime.social` (`owner_authorization`, `resolve_owner_session`,
    `deliver_proactive`, `recheck_delivery`) and optional L4-wired call hooks with zero SQL fallbacks."""

    def __init__(
        self,
        runtime: Any,
        heartbeat: Any | None = None,
        *,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.runtime = runtime
        self.heartbeat = heartbeat
        self._clock = clock
        self.chat_voice_delivery: Callable[..., Any] | None = None
        self._call_target_provider: Callable[[], ContactChannelTarget | None] | None = None
        self._call_dispatcher: Callable[[ContactRequestRecord, ContactChannelTarget], Any] | None = None
        self._call_rechecker: Callable[[ContactReceiptRecord, ContactChannelTarget | None], Any] | None = None

    def bind_call_hooks(
        self,
        *,
        target_provider: Callable[[], ContactChannelTarget | None] | None = None,
        dispatcher: Callable[[ContactRequestRecord, ContactChannelTarget], Any] | None = None,
        rechecker: Callable[[ContactReceiptRecord, ContactChannelTarget | None], Any] | None = None,
    ) -> None:
        """Attach L4-wired PrivateCallManager hooks without importing voice internals from heartbeat."""
        self._call_target_provider = target_provider
        self._call_dispatcher = dispatcher
        self._call_rechecker = rechecker

    def _social(self) -> Any:
        return getattr(self.runtime, "social", None)

    def _heartbeat(self) -> Any:
        return self.heartbeat or getattr(self.runtime, "heartbeat", None)

    def _character(self) -> dict[str, Any]:
        return getattr(self.runtime, "character", None) or {}

    def _now(self) -> float:
        owner_contact = getattr(self.runtime, "owner_contact", None)
        if owner_contact is not None and callable(getattr(owner_contact, "_clock", None)):
            return float(owner_contact._clock())
        if callable(self._clock):
            return float(self._clock())
        return time.time()

    def _task_epoch(self) -> str:
        tasks = getattr(self.runtime, "tasks", None)
        if tasks is not None and callable(getattr(tasks, "scope", None)):
            try:
                scope = tasks.scope()
                if scope:
                    return str(scope[-1])
            except Exception:
                pass
        return ""

    def _authorization_view(self) -> Any | None:
        social = self._social()
        if social is None:
            return None
        try:
            return social.owner_authorization(self._character())
        except ValueError:
            return None

    def preferred_channel(self, *, account_id: str, character_id: str, owner_id: str) -> str | None:
        del account_id, character_id, owner_id
        auth = self._authorization_view()
        if auth is None:
            return None
        preferred = str(auth.preferred_contact_channel or "").strip()
        return preferred or None

    def query_owner_targets(
        self,
        *,
        account_id: str,
        character_id: str,
        owner_id: str,
    ) -> list[ContactChannelTarget]:
        del account_id, character_id, owner_id
        targets: dict[str, ContactChannelTarget] = {}
        hb = self._heartbeat()
        policy = hb.policy() if hb is not None and callable(getattr(hb, "policy", None)) else None
        chat_available = bool(policy.surface_to_chat) if policy is not None else True
        targets["chat"] = ContactChannelTarget(
            channel="chat",
            platform="chat",
            session_id="",
            owner_binding="chat_admin",
            authority_epoch=self._task_epoch(),
            capabilities=["text", "meme", "proactive_direct"],
            available=chat_available,
            preferred=False,
            unavailable_reason="" if chat_available else "对话内提醒已关闭",
        )

        if callable(self._call_target_provider):
            studio_target = self._call_target_provider()
            if studio_target is not None:
                targets[studio_target.channel] = studio_target

        social = self._social()
        auth = self._authorization_view()
        if social is None or auth is None:
            return list(targets.values())

        char = self._character()
        preferred = str(auth.preferred_contact_channel or "").strip()
        for grant in auth.channels:
            perms = grant.permissions
            caps: list[str] = []
            if perms.chat:
                caps.append("text")
            if perms.proactive_chat:
                caps.append("proactive_direct")
            if perms.media and (perms.image_send or perms.gif_send):
                caps.append("meme")
            if perms.media and perms.voice_send:
                caps.append("voice")
            if perms.realtime_call or (perms.incoming_calls and bool(set(grant.capabilities) & _NATIVE_CALL_CAPS)):
                caps.append("call")
            if "readback" in grant.capabilities:
                caps.append("readback")

            available = False
            reason = ""
            resolved_session = grant.thread_id
            resolved_binding = grant.binding
            resolved_epoch = grant.epoch
            try:
                resolved = social.resolve_owner_session(
                    channel=grant.channel,
                    origin_thread_id=grant.thread_id,
                    required_permission="proactive_chat",
                    expected_binding=grant.binding,
                    expected_epoch=grant.epoch,
                    character=char,
                )
                available = True
                resolved_session = resolved.thread_id or resolved_session
                resolved_binding = resolved.binding or resolved_binding
                resolved_epoch = resolved.epoch or resolved_epoch
            except ValueError as exc:
                reason = str(exc)

            targets[grant.channel] = ContactChannelTarget(
                channel=grant.channel,
                platform=grant.platform,
                session_id=resolved_session,
                owner_binding=resolved_binding,
                authority_epoch=resolved_epoch,
                capabilities=caps,
                available=available,
                preferred=bool(preferred and preferred == grant.channel),
                unavailable_reason=reason,
            )

        return list(targets.values())

    async def dispatch_contact(
        self,
        request: ContactRequestRecord,
        target: ContactChannelTarget,
    ) -> ContactDeliveryOutcome:
        if target.channel == "studio" or {"call", "video_call"}.intersection(request.required_media):
            if not callable(self._call_dispatcher):
                return ContactDeliveryOutcome(
                    status="unavailable",
                    media_kind="call",
                    reason="来电桥接未初始化",
                )
            raw = self._call_dispatcher(request, target)
            if inspect.isawaitable(raw):
                raw = await raw
            return raw if isinstance(raw, ContactDeliveryOutcome) else ContactDeliveryOutcome.model_validate(raw)

        if target.channel == "chat":
            if "voice" in request.required_media:
                if not self.chat_voice_delivery or request.required_media != ["voice"]:
                    return ContactDeliveryOutcome(status="unavailable", media_kind="voice", reason="当前语音消息不可用")
                return await self.chat_voice_delivery(request, now=self._now())
            if request.required_media != ["text"]:
                return ContactDeliveryOutcome(status="unavailable", media_kind=request.required_media[0],
                                              reason="当前提醒无法提供指定的媒体")
            hb = self._heartbeat()
            if hb is None:
                return ContactDeliveryOutcome(status="unavailable", reason="心跳对话通道未初始化")
            char = self._character()
            kind_map = {
                "daily_share": "custom",
                "commitment_followup": "custom",
                "task_report": "custom",
                "urgent_fault": "discovery_health",
            }
            severity = "urgent" if request.kind == "urgent_fault" else "info"
            event = HeartbeatEvent(
                kind=kind_map[request.kind],  # type: ignore[arg-type]
                source="owner_contact",
                dedup_key=request.dedup_key,
                severity=severity,  # type: ignore[arg-type]
                title=request.reason[:160],
                summary=request.summary[:800],
                payload={
                    "contact_request_id": request.id,
                    "contact_kind": request.kind,
                    "related_commitment_id": request.related_commitment_id,
                    "related_task_id": request.related_task_id,
                },
            )
            pulse = hb._persist_pulse(
                account_id=request.account_id,
                char=char,
                events=[event],
                brief=request.summary,
                research_sources=[],
            )
            if callable(hb.on_pulse):
                outcome = hb.on_pulse(pulse)
                if inspect.isawaitable(outcome):
                    await outcome
            return ContactDeliveryOutcome(
                status="delivered",
                external_message_id=str(pulse["id"]),
                provider_receipt=str(pulse["id"]),
                media_kind=request.required_media[0] if request.required_media else "text",
            )

        social = self._social()
        if social is None:
            return ContactDeliveryOutcome(status="unavailable", reason="社交通道服务未初始化")

        clock_now = self._now()
        remaining = float(request.valid_until) - clock_now
        if remaining <= 0:
            return ContactDeliveryOutcome(status="unavailable", reason="联系请求已超过有效时间")
        wall_now = time.time()
        effective_expires_at = (
            float(request.valid_until) if abs(clock_now - wall_now) < 60.0 else (wall_now + remaining)
        )
        voice_only = "voice" in request.required_media and "text" not in request.required_media
        media_arg = "voice" if voice_only else ""
        origin_thread_id = request.target_session_id or target.session_id
        expected_binding = request.expected_binding or target.owner_binding
        expected_epoch = request.expected_authority_epoch or target.authority_epoch

        try:
            resolved = social.resolve_owner_session(
                channel=target.channel,
                origin_thread_id=origin_thread_id,
                required_permission="proactive_chat",
                media=media_arg,
                expires_at=effective_expires_at,
                expected_binding=expected_binding,
                expected_epoch=expected_epoch,
                character=self._character(),
            )
            proactive_req = ProactiveDeliveryRequest(
                request_id=f"contact:{request.id}",
                reason=request.reason,
                matter_id=(
                    request.related_commitment_id
                    or request.related_task_id
                    or request.related_goal_id
                    or request.dedup_key
                ),
                task_source=request.kind,
                channel=resolved.channel,
                origin_thread_id=origin_thread_id or resolved.thread_id,
                text=request.summary,
                voice=voice_only,
                expires_at=effective_expires_at,
                expected_binding=expected_binding or resolved.binding,
                expected_epoch=expected_epoch or resolved.epoch,
            )
            receipt = await social.deliver_proactive(proactive_req)
        except ValueError as exc:
            return ContactDeliveryOutcome(status="unavailable", reason=str(exc))

        return ContactDeliveryOutcome(
            status=receipt.state,
            external_message_id=receipt.message_id,
            provider_receipt=receipt.receipt,
            media_kind="voice" if voice_only else (request.required_media[0] if request.required_media else "text"),
            reason=receipt.reason,
        )

    async def recheck_receipt(
        self,
        receipt: ContactReceiptRecord,
        target: ContactChannelTarget | None,
    ) -> ContactDeliveryOutcome:
        if receipt.channel == "chat":
            return ContactDeliveryOutcome(
                status=receipt.status,
                external_message_id=receipt.external_message_id,
                provider_receipt=receipt.provider_receipt,
                media_kind=receipt.media_kind,
            )
        if receipt.media_kind == "call" and callable(self._call_rechecker):
            raw = self._call_rechecker(receipt, target)
            if inspect.isawaitable(raw):
                raw = await raw
            return raw if isinstance(raw, ContactDeliveryOutcome) else ContactDeliveryOutcome.model_validate(raw)

        social = self._social()
        if social is None:
            return ContactDeliveryOutcome(status=receipt.status, reason="社交通道未初始化")
        if not receipt.external_message_id:
            return ContactDeliveryOutcome(status=receipt.status, reason="缺少原消息标识，无法核对回执")
        try:
            rechecked = await social.recheck_delivery(receipt.external_message_id)
        except Exception as exc:
            return ContactDeliveryOutcome(status=receipt.status, reason=f"回执核对失败: {exc}")
        return ContactDeliveryOutcome(
            status=rechecked.state,
            external_message_id=rechecked.message_id or receipt.external_message_id,
            provider_receipt=rechecked.receipt,
            media_kind=receipt.media_kind,
            reason=rechecked.reason,
        )
