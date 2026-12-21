"""Protocol and default duck-typed runtime adapter for Chat / D (social) / F (call) owner contact."""

from __future__ import annotations

import inspect
from typing import Any, Protocol, runtime_checkable

from .bus import HeartbeatEvent
from .contact_models import (
    ContactChannelTarget,
    ContactDeliveryOutcome,
    ContactReceiptRecord,
    ContactReceiptStatus,
    ContactRequestRecord,
)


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
    """Default duck-typed adapter bridging `runtime.social` and `runtime.heartbeat` without importing social internals."""

    def __init__(self, runtime: Any, heartbeat: Any | None = None) -> None:
        self.runtime = runtime
        self.heartbeat = heartbeat

    def _social(self) -> Any:
        return getattr(self.runtime, "social", None)

    def _heartbeat(self) -> Any:
        return self.heartbeat or getattr(self.runtime, "heartbeat", None)

    def _character(self) -> dict[str, Any]:
        return getattr(self.runtime, "character", None) or {}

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

    def preferred_channel(self, *, account_id: str, character_id: str, owner_id: str) -> str | None:
        del account_id, character_id, owner_id
        social = self._social()
        if social is None:
            return None
        for attr in ("preferred_owner_channel", "preferred_contact_channel"):
            fn = getattr(social, attr, None)
            if callable(fn):
                try:
                    value = fn(self._character())
                    if isinstance(value, str) and value.strip():
                        return value.strip()
                except Exception:
                    continue
        return None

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

        social = self._social()
        if social is None:
            return list(targets.values())

        char = self._character()
        if callable(getattr(social, "owner_contact_targets", None)):
            try:
                for item in social.owner_contact_targets(char) or ():
                    target = item if isinstance(item, ContactChannelTarget) else ContactChannelTarget.model_validate(item)
                    targets[target.channel] = target
                return list(targets.values())
            except Exception:
                pass

        notice_targets: dict[str, Any] = {}
        if callable(getattr(social, "notice_targets", None)):
            try:
                notice_targets = dict(social.notice_targets(char) or {})
            except Exception:
                notice_targets = {}

        pref = self.preferred_channel(account_id="", character_id="", owner_id="")
        active_accounts = []
        if callable(getattr(social, "active_accounts", None)):
            try:
                active_accounts = list(social.active_accounts() or ())
            except Exception:
                active_accounts = []

        store = getattr(self.runtime, "store", None)
        for acct in active_accounts:
            ch = str(acct.get("channel") or "").strip()
            if not ch:
                continue
            grant = notice_targets.get(ch)
            owner = str(acct.get("owner") or "")
            binding = str(acct.get("binding") or "")
            epoch = str(acct.get("epoch") or "")
            platform = str(acct.get("platform") or ch)
            session_id = ""
            if owner and store is not None:
                row = store.one(
                    "SELECT id FROM social_threads WHERE channel=? AND scope='direct' AND peer=? ORDER BY rowid DESC LIMIT 1",
                    (ch, owner),
                )
                if row and row.get("id"):
                    session_id = str(row["id"])
            reason = ""
            if not owner or not binding:
                reason = "未完成号主身份绑定"
            elif grant is None:
                reason = "渠道未获准自动主动私聊"
            targets[ch] = ContactChannelTarget(
                channel=ch,
                platform=platform,
                session_id=session_id,
                owner_binding=binding,
                authority_epoch=epoch,
                capabilities=["text", "proactive_direct", "readback"] if grant is not None else ["text"],
                available=grant is not None,
                preferred=bool(pref and pref == ch),
                unavailable_reason=reason,
                grant=grant,
            )

        for ch, grant in notice_targets.items():
            if ch not in targets:
                binding = str(grant[0]) if isinstance(grant, (tuple, list)) and len(grant) > 0 else ""
                epoch = str(grant[1]) if isinstance(grant, (tuple, list)) and len(grant) > 1 else ""
                targets[ch] = ContactChannelTarget(
                    channel=ch,
                    platform=ch,
                    session_id="",
                    owner_binding=binding,
                    authority_epoch=epoch,
                    capabilities=["text", "proactive_direct", "readback"],
                    available=True,
                    preferred=bool(pref and pref == ch),
                    grant=grant,
                )
        return list(targets.values())

    async def dispatch_contact(
        self,
        request: ContactRequestRecord,
        target: ContactChannelTarget,
    ) -> ContactDeliveryOutcome:
        if target.channel == "chat":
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

        if callable(getattr(social, "deliver_owner_contact", None)):
            raw = social.deliver_owner_contact(request, target)
            if inspect.isawaitable(raw):
                raw = await raw
            return raw if isinstance(raw, ContactDeliveryOutcome) else ContactDeliveryOutcome.model_validate(raw)

        if not callable(getattr(social, "notify_owner", None)) or target.grant is None:
            return ContactDeliveryOutcome(status="unavailable", reason="渠道缺少主动联系授权")

        wire_req_id = f"contact:{request.id}"
        try:
            state = await social.notify_owner(target.channel, target.grant, request.summary, wire_req_id)
        except Exception as exc:
            return ContactDeliveryOutcome(status="unavailable", reason=f"发送未通过校验: {type(exc).__name__}")

        store = getattr(self.runtime, "store", None)
        msg_row = (
            store.one(
                "SELECT id, state, receipt, reason FROM social_messages WHERE direction='out' AND wire_id=? ORDER BY rowid DESC LIMIT 1",
                (wire_req_id,),
            )
            if store is not None
            else None
        )
        ext_id = str(msg_row["id"]) if msg_row and msg_row.get("id") else wire_req_id
        provider_receipt = str(msg_row["receipt"]) if msg_row and msg_row.get("receipt") else ""
        reason = str(msg_row["reason"]) if msg_row and msg_row.get("reason") else ""
        mapped: ContactReceiptStatus = {
            "verified": "verified",
            "accepted": "accepted",
            "uncertain": "uncertain",
            "rejected": "rejected",
        }.get(str(state or "uncertain"), "uncertain")  # type: ignore[assignment]
        return ContactDeliveryOutcome(
            status=mapped,
            external_message_id=ext_id,
            provider_receipt=provider_receipt,
            media_kind=request.required_media[0] if request.required_media else "text",
            reason=reason,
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
        social = self._social()
        if social is None:
            return ContactDeliveryOutcome(status=receipt.status, reason="社交通道未初始化")
        if callable(getattr(social, "recheck_owner_contact", None)):
            raw = social.recheck_owner_contact(receipt, target)
            if inspect.isawaitable(raw):
                raw = await raw
            return raw if isinstance(raw, ContactDeliveryOutcome) else ContactDeliveryOutcome.model_validate(raw)
        if not receipt.external_message_id or not callable(getattr(social, "recheck", None)):
            return ContactDeliveryOutcome(status=receipt.status, reason="无法核对原回执")
        try:
            await social.recheck(receipt.external_message_id)
        except Exception as exc:
            return ContactDeliveryOutcome(status=receipt.status, reason=f"回执核对失败: {type(exc).__name__}")
        store = getattr(self.runtime, "store", None)
        row = (
            store.one("SELECT state, receipt, reason FROM social_messages WHERE id=?", (receipt.external_message_id,))
            if store is not None
            else None
        )
        if not row:
            return ContactDeliveryOutcome(status=receipt.status, reason="未找到原消息记录")
        mapped: ContactReceiptStatus = {
            "verified": "verified",
            "accepted": "accepted",
            "uncertain": "uncertain",
            "rejected": "rejected",
        }.get(str(row["state"] or receipt.status), receipt.status)  # type: ignore[assignment]
        return ContactDeliveryOutcome(
            status=mapped,
            external_message_id=receipt.external_message_id,
            provider_receipt=str(row.get("receipt") or ""),
            media_kind=receipt.media_kind,
            reason=str(row.get("reason") or ""),
        )
