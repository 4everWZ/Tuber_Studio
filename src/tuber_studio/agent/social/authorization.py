"""Verified owner resolution, capability queries, DM event subscriptions, and proactive delivery."""

from __future__ import annotations

import asyncio
import inspect
import json
import time

from ...core.social import (
    OwnerAuthorizationView,
    OwnerChannelGrant,
    OwnerChannelPermissions,
    ProactiveDeliveryReceipt,
    ProactiveDeliveryRequest,
    VerifiedDirectMessageEvent,
)
from .models import Send


class SocialAuthorization:
    def _owner_thread_id(self, account: dict) -> str:
        if not account["owner"]:
            return ""
        row = self.store.one(
            "SELECT id FROM social_threads WHERE channel=? AND account_id=? AND scope_key=? "
            "AND scope='direct' AND peer=? AND NOT departed",
            (account["channel"], account["account_id"], account["scope_key"], account["owner"]),
        )
        return row["id"] if row else ""

    def _channel_grant(self, account: dict, owners: dict) -> OwnerChannelGrant:
        channel = account["channel"]
        enabled = self.registry.is_enabled(channel)
        connected = enabled and account["state"] == "connected" and account["scope_key"] == self.scope_key()
        access, override_expires = self.effective_access(account) if connected else (None, None)
        verified_caps = set(json.loads(account["caps"])) if connected else set()
        granted_caps = sorted((set(access.capabilities) & verified_caps) if access else set())
        cap_set = set(granted_caps)
        verified_owner = bool(
            connected
            and account["owner"]
            and account["binding"]
            and owners.get((account["platform"], account["owner"])) == account["binding"]
        )
        thread_id = self._owner_thread_id(account) if verified_owner else ""
        has_media_cap = bool(cap_set & {"image_direct", "gif_direct", "voice_direct"})
        permissions = OwnerChannelPermissions(
            chat=verified_owner and "direct" in cap_set,
            proactive_chat=verified_owner and "direct" in cap_set and "proactive_direct" in cap_set,
            group_chat=connected and "group" in cap_set,
            delegation=verified_owner and bool(access and access.owner_commands) and "direct" in cap_set,
            high_risk_confirmation=(
                verified_owner and bool(access and access.approval_confirmations) and "direct" in cap_set
            ),
            media=verified_owner and bool(access and access.proactive_media) and "direct" in cap_set and has_media_cap,
            image_send=connected and "image_direct" in cap_set,
            gif_send=connected and "gif_direct" in cap_set,
            voice_send=connected and "voice_direct" in cap_set,
            voice_receive=connected and "receive_voice_direct" in cap_set,
            quote=connected and "quote" in cap_set,
            mentions=connected and "mentions" in cap_set,
            mention_send=connected and "mention_send" in cap_set,
            inline_buttons=connected and "inline_buttons" in cap_set,
            incoming_calls=verified_owner and bool(access and access.incoming_calls) and "direct" in cap_set,
            realtime_call=(
                verified_owner and bool(access and access.incoming_calls) and "call" in cap_set
            ),
        )
        return OwnerChannelGrant(
            channel=channel,
            platform=account["platform"],
            enabled=enabled,
            connected=connected,
            account_id=account["account_id"] if connected else "",
            owner_uid=account["owner"] if verified_owner else "",
            binding=account["binding"] if verified_owner else "",
            epoch=account["epoch"] if connected else "",
            thread_id=thread_id,
            mode=access.mode if access else "manual",
            capabilities=granted_caps,
            permissions=permissions,
            override_active=override_expires is not None,
            override_expires_at=override_expires,
        )

    def owner_authorization(self, character: dict | None = None) -> OwnerAuthorizationView:
        role = character or self.runtime.character
        scope = self.scope()
        owners = self.owner_endpoints(role)
        effective = self.effective_policy()
        grants = [self._channel_grant(account, owners) for account in self.active_accounts()]
        emergency = bool(self.runtime.operations.policy().get("emergency", False))
        return OwnerAuthorizationView(
            scope_key=self.scope_key(),
            account_id=scope[0],
            character_id=role.get("id", ""),
            character_version=str(role.get("version", "")),
            preferred_contact_channel=effective.preferred_contact_channel,
            studio_incoming_calls=bool(effective.studio_incoming_calls and not emergency),
            emergency=emergency,
            channels=grants,
        )

    def check_owner_action(
        self,
        *,
        channel: str,
        permission: str,
        thread_id: str = "",
        owner_uid: str = "",
        binding: str = "",
        epoch: str = "",
        media: str = "",
        expires_at: float | None = None,
        character: dict | None = None,
    ) -> OwnerChannelGrant:
        if expires_at is not None and time.time() > expires_at:
            raise ValueError("该请求已超过有效时间")
        view = self.owner_authorization(character)
        if view.emergency:
            raise ValueError("紧急停止中，已暂停号主外部动作")
        grant = next((item for item in view.channels if item.channel == channel), None)
        if grant is None or not grant.connected or not grant.enabled:
            raise ValueError("目标渠道未连接或已停用")
        if not grant.owner_uid or not grant.binding:
            raise ValueError("该渠道尚未核验号主身份")
        if owner_uid and grant.owner_uid != owner_uid:
            raise ValueError("号主身份与原绑定不符")
        if binding and grant.binding != binding:
            raise ValueError("号主绑定已更换，旧授权已失效")
        if epoch and grant.epoch != epoch:
            raise ValueError("渠道授权版本已变化，请重新核对")
        if thread_id and grant.thread_id and grant.thread_id != thread_id:
            raise ValueError("会话与已核验号主私聊不匹配")
        if not getattr(grant.permissions, permission, False):
            raise ValueError(f"当前渠道未授予所需权限：{permission}")
        if media:
            if not grant.permissions.media:
                raise ValueError("当前渠道未授予主动联系媒体权限")
            media_cap = {
                "image": "image_send",
                "gif": "gif_send",
                "voice": "voice_send",
            }.get(media)
            if not media_cap or not getattr(grant.permissions, media_cap, False):
                raise ValueError(f"当前渠道不支持或未授权媒体类型：{media}")
        return grant

    def resolve_owner_session(
        self,
        *,
        channel: str = "",
        origin_thread_id: str = "",
        required_permission: str = "chat",
        media: str = "",
        expires_at: float | None = None,
        expected_binding: str = "",
        expected_epoch: str = "",
        character: dict | None = None,
    ) -> OwnerChannelGrant:
        if expires_at is not None and time.time() > expires_at:
            raise ValueError("联系请求已过期")
        target_channel = channel.strip()
        if origin_thread_id and not target_channel:
            row = self.store.one(
                "SELECT channel, scope, peer, departed, muted FROM social_threads WHERE id=?",
                (origin_thread_id,),
            )
            if not row or row["scope"] != "direct" or row["departed"] or row["muted"]:
                raise ValueError("原会话不可用、已静音或已离开")
            target_channel = row["channel"]
        if not target_channel:
            view = self.owner_authorization(character)
            if view.preferred_contact_channel:
                target_channel = view.preferred_contact_channel
            else:
                candidates = [
                    item
                    for item in view.channels
                    if item.owner_uid and getattr(item.permissions, required_permission, False)
                ]
                if len(candidates) == 1:
                    target_channel = candidates[0].channel
                elif not candidates:
                    raise ValueError("没有已核验且具备对应权限的号主联系渠道")
                else:
                    raise ValueError("存在多个可用渠道，请指定目标渠道或设置首选联系渠道")
        return self.check_owner_action(
            channel=target_channel,
            permission=required_permission,
            thread_id=origin_thread_id,
            binding=expected_binding,
            epoch=expected_epoch,
            media=media,
            expires_at=expires_at,
            character=character,
        )

    def subscribe_verified_dm(self, callback) -> None:
        if callback not in self._dm_subscribers:
            self._dm_subscribers.append(callback)

    def unsubscribe_verified_dm(self, callback) -> None:
        self._dm_subscribers = [item for item in self._dm_subscribers if item is not callback]

    def _emit_verified_dm(self, event: VerifiedDirectMessageEvent) -> None:
        for callback in list(self._dm_subscribers):
            try:
                result = callback(event)
                if inspect.isawaitable(result):
                    try:
                        loop = asyncio.get_running_loop()
                        loop.create_task(self._await_dm_subscriber(result))
                    except RuntimeError:
                        pass
            except Exception:
                # Subscriber failure must never break message ingestion.
                pass

    @staticmethod
    async def _await_dm_subscriber(coro) -> None:
        try:
            await coro
        except Exception:
            pass

    async def deliver_proactive(self, request: ProactiveDeliveryRequest) -> ProactiveDeliveryReceipt:
        """Deliver a C-initiated proactive contact to the verified owner with single-write & receipt tracking."""
        if request.expires_at is not None and time.time() > request.expires_at:
            raise ValueError("联系请求已过期，未发送")
        media_kind = ""
        if request.voice:
            media_kind = "voice"
        elif request.meme_id:
            item = self.runtime.pets.catalog.get(self.runtime.character["id"], request.meme_id)
            media_kind = "gif" if (item and item.get("mime") == "image/gif") else "image"
        grant = self.resolve_owner_session(
            channel=request.channel,
            origin_thread_id=request.origin_thread_id,
            required_permission="proactive_chat",
            media=media_kind,
            expires_at=request.expires_at,
            expected_binding=request.expected_binding,
            expected_epoch=request.expected_epoch,
        )
        account = self.connected(grant.channel)
        with self.store._lock, self.store.db as db:
            thread = self.find_or_create(db, account, "direct", account["owner"])
        if request.origin_thread_id and thread["id"] != request.origin_thread_id:
            raise ValueError("原会话与当前号主绑定不匹配")
        if thread["muted"] or thread["departed"]:
            raise ValueError("号主私聊会话已静音或已离开")
        body = Send(
            request_id=request.request_id,
            text=request.text,
            meme_id=request.meme_id,
            voice=request.voice,
        )
        proactive_grant = (grant.binding, grant.epoch, request.expires_at)
        await self.send(
            thread["id"],
            body,
            automatic=True,
            proactive_grant=proactive_grant,
            proactive_meta={
                "reason": request.reason,
                "matter_id": request.matter_id,
                "task_source": request.task_source,
            },
        )
        row = self.store.one(
            "SELECT id, state, receipt, reason, at FROM social_messages "
            "WHERE thread=? AND direction='out' AND wire_id=?",
            (thread["id"], request.request_id),
        )
        if not row:
            return ProactiveDeliveryReceipt(
                request_id=request.request_id,
                channel=grant.channel,
                thread_id=thread["id"],
                message_id="",
                state="uncertain",
                reason="未找到投递记录",
                binding=grant.binding,
                epoch=grant.epoch,
                matter_id=request.matter_id,
                task_source=request.task_source,
                at=time.time(),
            )
        return ProactiveDeliveryReceipt(
            request_id=request.request_id,
            channel=grant.channel,
            thread_id=thread["id"],
            message_id=row["id"],
            state=row["state"],
            receipt=row["receipt"],
            reason=row["reason"],
            binding=grant.binding,
            epoch=grant.epoch,
            matter_id=request.matter_id,
            task_source=request.task_source,
            at=float(row["at"]),
        )

    async def recheck_delivery(self, message_id: str) -> ProactiveDeliveryReceipt:
        await self.recheck(message_id)
        row = self.message(message_id)
        thread, account = self.conversation(row["thread"])
        audit = json.loads(row["audit"] or "{}")
        meta = audit.get("proactive") or {}
        return ProactiveDeliveryReceipt(
            request_id=row["wire_id"],
            channel=account["channel"],
            thread_id=thread["id"],
            message_id=row["id"],
            state=row["state"],
            receipt=row["receipt"],
            reason=row["reason"],
            binding=account["binding"],
            epoch=account["epoch"],
            matter_id=str(meta.get("matter_id") or ""),
            task_source=str(meta.get("task_source") or ""),
            at=float(row["at"]),
        )
