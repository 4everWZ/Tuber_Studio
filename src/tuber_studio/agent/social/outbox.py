"""Local reservations bind channel, reply target and payload before the only external write."""

import asyncio
import json
import time
from uuid import uuid4

from ...core.models import content_hash
from ...core.social import Delivery, Outbound, SessionExpired
from ...core.store import dump
from ...persona.interaction import Interaction
from .accounts import caps
from .threads import require_scope


class Outbox:
    def _confirm_interaction(self, audit):
        if decision := json.loads(audit or "{}").get("interaction"):
            Interaction(self.store).confirm(decision)

    def authorize(self, t, a, *, automatic=False, epoch=None, owner_contact=False):
        self.current(a)
        fresh, _ = self.conversation(t["id"])
        if self.guard_key(t, a) != self.guard_key(fresh, a):
            raise ValueError("会话状态已变化")
        require_scope(fresh, a)
        if self.runtime.operations.policy()["emergency"]:
            raise ValueError("紧急停止中，不能发送或执行委派")
        if self.store.get("browsing_review_session", {}).get("state") in {"starting", "running"}:
            raise ValueError("验收期间不对外写入")
        self.runtime.operations.assert_allowed(
            automatic=automatic,
            channel="messages",
            verified_owner_contact=bool(owner_contact and fresh["scope"] == "direct" and a["owner"] == fresh["peer"]),
            account_id=self.scope()[0],
            character=self.runtime.character,
            epoch=epoch,
        )

    def source(self, t, a, mid):
        m = self.message(mid)
        if (
            m["thread"] != t["id"]
            or m["direction"] != "in"
            or not m["text"]
            or m["grant"] != self.guard_key(t, a)
            or m["state"] in {"discarded", "blocked"}
            or m["source_kind"] not in {"user", "group"}
        ):
            raise ValueError("原消息不适用于此会话或其授权已变化")
        return m

    def check_original(self, t, a, m, draft, *, owner_approval_dispatch=False):
        if not m:
            return
        fresh = self.source(t, a, m["id"])
        if any(fresh[k] != m[k] for k in ("state", "wire_id", "sender", "context", "text")):
            raise ValueError("原消息已变化，请刷新")
        if fresh["state"] == "command" and not (
            owner_approval_dispatch
            or (draft and json.loads(draft["audit"] or "{}").get("owner_binding") == a["binding"])
        ):
            raise ValueError("请使用已核验的委派回执")

    def outbound(self, t, a, mid, body, m, *, voice=None, buttons=None):
        context = self.secrets.read(m["context"], {}) if m else {}
        if m and body.mention:
            context.update(sender_uid=m["sender"], sender_name=m["name"])
        return Outbound(
            id=mid,
            scope=t["scope"],
            peer=t["peer"],
            text=body.text,
            reply_to=m["wire_id"] if m else "",
            quote=body.quote,
            mention=body.mention,
            context=context,
            image=self.image_for_send(t, a, body),
            voice=voice,
            buttons=buttons or [],
        )

    def check_draft(self, t, a, body):
        draft = self.message(body.draft_id)
        if (
            draft["thread"] != t["id"]
            or draft["direction"] != "out"
            or draft["state"] != "draft"
            or draft["reply_to"] != body.reply_to
            or draft["grant"] != self.guard_key(t, a)
        ):
            raise ValueError("草稿过期、已处理或与会话不符")
        audit = json.loads(draft["audit"])
        if audit.get("meme_id", "") != body.meme_id:
            raise ValueError("草稿图片已变化，请重新起草")
        self.check_audit(t, a, audit)
        return draft

    def notice_targets(self, character):
        owners = self.owner_endpoints(character)
        return {
            a["channel"]: (a["binding"], a["epoch"])
            for a in self.active_accounts()
            if a["owner"] and a["binding"] and caps(a).mode == "auto"
            and owners.get((a["platform"], a["owner"])) == a["binding"]
            and "proactive_direct" in caps(a).capabilities
        }

    async def notify_owner(self, channel, grant, text, request_id):
        from .models import Send

        a = self.connected(channel)
        if self.notice_targets(self.runtime.character).get(channel) != grant:
            raise ValueError("私人通知授权已变化")
        with self.store._lock, self.store.db as db:
            t = self.find_or_create(db, a, "direct", a["owner"])
        await self.send(t["id"], Send(request_id=request_id, text=text), automatic=True, owner_grant=grant)
        row = self.store.one(
            "SELECT state FROM social_messages WHERE thread=? AND direction='out' AND wire_id=?",
            (t["id"], request_id),
        )
        return row["state"] if row else "uncertain"

    async def send(
        self,
        key,
        body,
        *,
        automatic=False,
        owner_grant=None,
        proactive_grant=None,
        proactive_meta=None,
        buttons=None,
        owner_approval_dispatch=False,
    ):
        async with self.outgoing[key]:
            t, a = self.conversation(key)
            def verify_notice():
                if owner_grant is not None and (
                    t["scope"] != "direct" or t["peer"] != a["owner"]
                    or self.notice_targets(self.runtime.character).get(a["channel"]) != owner_grant
                ):
                    raise ValueError("私人通知授权已变化")
                if proactive_grant is not None:
                    expected_binding, expected_epoch, expires_at = proactive_grant
                    media_kind = "voice" if body.voice else ("image" if body.meme_id else "")
                    if body.meme_id:
                        item = self.runtime.pets.catalog.get(self.runtime.character["id"], body.meme_id)
                        if item and item.get("mime") == "image/gif":
                            media_kind = "gif"
                    self.check_owner_action(
                        channel=a["channel"],
                        permission="proactive_chat",
                        thread_id=t["id"],
                        owner_uid=t["peer"],
                        binding=expected_binding,
                        epoch=expected_epoch,
                        media=media_kind,
                        expires_at=expires_at,
                    )
                if owner_approval_dispatch:
                    self.check_owner_action(
                        channel=a["channel"],
                        permission="high_risk_confirmation",
                        thread_id=t["id"],
                        owner_uid=t["peer"],
                        binding=a["binding"],
                        epoch=a["epoch"],
                    )

            verify_notice()
            # Keep the request hash of text-only submissions from previous versions.
            omitted = {key for key in ("meme_id", "voice") if not getattr(body, key)}
            digest = content_hash(body.model_dump(exclude=omitted))
            previous = self.store.one(
                "SELECT request_hash FROM social_messages WHERE thread=? AND direction='out' AND wire_id=?",
                (key, body.request_id),
            )
            if previous:
                if previous["request_hash"] != digest:
                    raise ValueError("请求编号已用于另一条消息")
                return
            allowed = caps(a).capabilities
            m = self.source(t, a, body.reply_to) if body.reply_to else None
            if not m and "proactive_" + t["scope"] not in allowed:
                raise ValueError("该账号未获准主动联系")
            if buttons and "inline_buttons" not in allowed:
                raise ValueError("该渠道未授权交互按钮能力")
            if body.quote and (not m or "quote" not in allowed):
                raise ValueError("此处不能引用原消息")
            if body.mention and (
                not m or t["scope"] != "group" or body.mention != m["sender"] or "mention_send" not in allowed
            ):
                raise ValueError("只能提及当前群消息的发送人")
            if m and self.store.one(
                """SELECT 1 FROM social_messages WHERE thread=? AND direction='out'
                    AND reply_to=? AND state IN ('sending','uncertain','accepted','verified')""",
                (key, m["id"]),
            ):
                raise ValueError("已有提交，请核对原回执")
            draft = self.check_draft(t, a, body) if body.draft_id else None
            self.check_original(t, a, m, draft, owner_approval_dispatch=owner_approval_dispatch)
            epoch = self.runtime.operations.policy()["epoch"] if automatic else None
            owner_contact = bool(a["owner"] and (
                (m and m["sender"] == a["owner"])
                or owner_grant or owner_approval_dispatch
                or (proactive_grant and (proactive_meta or {}).get("task_source") in {"commitment_followup", "task_report"})
            ))
            self.authorize(t, a, automatic=automatic, epoch=epoch, owner_contact=owner_contact)
            mid = uuid4().hex
            character_id = self.runtime.character["id"]
            plugin = self.registry.get(a["channel"])
            target = voice = None
            if body.voice:
                try:
                    target = self.voice_target(t, a)
                    voice = await self.prepare_voice(body.text, target)
                except ValueError:
                    if draft:
                        self.store.execute(
                            """UPDATE social_messages SET reason='语音生成失败，未提交，已保留口播稿'
                            WHERE id=? AND state='draft'""", (draft["id"],)
                        )
                    raise
            packet = self.outbound(t, a, mid, body, m, voice=voice, buttons=buttons)
            if target:
                self.authorize(t, a, automatic=automatic, epoch=epoch, owner_contact=owner_contact)
                self.check_original(t, a, m, draft, owner_approval_dispatch=owner_approval_dispatch)
                self.verify_voice(t, a, packet, target)
                if draft:
                    self.check_draft(t, a, body)
            if draft:
                audit = draft["audit"]
            else:
                audit_dict = {}
                if body.meme_id:
                    audit_dict["meme_id"] = body.meme_id
                if proactive_meta:
                    audit_dict["proactive"] = proactive_meta
                audit = dump(audit_dict) if audit_dict else ""
            session = self.secrets.read(a["token"])
            snapshot = packet.model_dump()
            self.store.execute(
                """INSERT INTO social_messages
                (id,thread,direction,wire_id,sender,name,text,at,quote,state,reply_to,grant,request_hash,context,audit,voice,duration_ms)
                VALUES(?,?,'out',?,?,?,?,?,?,'sending',?,?,?,?,?,?,?)""",
                (
                    mid,
                    key,
                    body.request_id,
                    a["account_id"],
                    a["name"],
                    body.text,
                    time.time(),
                    packet.reply_to if body.quote else "",
                    body.reply_to,
                    self.guard_key(t, a),
                    digest,
                    self.secrets.seal(snapshot),
                    audit,
                    body.voice,
                    voice.duration_ms if voice else 0,
                ),
            )
            entered = False
            closed = False

            def before_send(*, upload=False):
                nonlocal entered
                verify_notice()
                if (
                    entered
                    or closed
                    or packet.model_dump() != snapshot
                    or self.registry.get(a["channel"]) is not plugin
                ):
                    raise ValueError("提交目标已变化")
                self.authorize(t, a, automatic=automatic, epoch=epoch, owner_contact=owner_contact)
                if draft:
                    self.check_draft(t, a, body)
                self.check_original(t, a, m, draft, owner_approval_dispatch=owner_approval_dispatch)
                self.verify_voice(t, a, packet, target)
                if packet.image != self.image_for_send(t, a, body):
                    raise ValueError("待发图片已变化")
                entered = not upload

            try:
                result = await self.invoke(a["channel"], "send", session, packet, before_send, model=Delivery)
                if result.state != "rejected" and not entered:
                    result = Delivery(state="rejected", reason="未通过最终发送核验")
                if result.state == "verified" and not result.receipt:
                    result = Delivery(state="uncertain", reason="未取得可核对的回执")
            except (ValueError, SessionExpired) as error:
                result = Delivery(
                    state="uncertain" if entered else "rejected",
                    reason="已提交，结果待核实" if entered else "权限变化或渠道拒绝",
                )
                if (
                    isinstance(error, SessionExpired)
                    and self.account(a["channel"])
                    and self.account(a["channel"])["epoch"] == a["epoch"]
                ):
                    self.revoke(a["channel"])
            except asyncio.CancelledError:
                self.mark(mid, "uncertain" if entered else "rejected", "提交中断")
                raise
            finally:
                closed = True
            with self.store._lock, self.store.db as db:
                db.execute(
                    "UPDATE social_messages SET state=?,reason=?,receipt=? WHERE id=?",
                    (result.state, result.reason, result.receipt, mid),
                )
                if result.state != "rejected":
                    if draft:
                        db.execute(
                            "UPDATE social_messages SET state='discarded',reason='已转交发送' WHERE id=?",
                            (draft["id"],),
                        )
                    if m:
                        db.execute(
                            "UPDATE social_messages SET state='handled' WHERE id=? AND state<>'command'",
                            (m["id"],),
                        )
                if result.state == "verified":
                    self._confirm_interaction(audit)
                    self.record_image(t, packet, character_id, result.receipt, audit)

    async def recheck(self, mid):
        m = self.message(mid)
        t, a = self.conversation(m["thread"])
        if m["direction"] != "out" or m["state"] not in {"accepted", "uncertain"}:
            raise ValueError("没有待核对提交")
        if "readback" not in caps(a).capabilities or not m["context"]:
            raise ValueError("当前账号无法回查此提交")
        packet = Outbound.model_validate(self.secrets.read(m["context"]))
        try:
            result = await self.invoke(
                a["channel"], "readback", self.secrets.read(a["token"]), packet, m["receipt"], model=Delivery
            )
        except SessionExpired:
            self.current(a)
            self.revoke(a["channel"])
            raise ValueError("授权已过期") from None
        self.current(a)
        if m["receipt"] and result.receipt and m["receipt"] != result.receipt:
            raise ValueError("回执不符")
        if result.state == "verified" and result.receipt:
            with self.store._lock, self.store.db as db:
                if not db.execute(
                    """UPDATE social_messages SET state=?,receipt=?,reason=''
                    WHERE id=? AND state IN ('accepted','uncertain')""",
                    (result.state, result.receipt, mid),
                ).rowcount:
                    return
                self._confirm_interaction(m["audit"])
                self.record_image(t, packet, self.runtime.character["id"], result.receipt, m["audit"])
        elif result.state == "rejected":
            self.store.execute(
                """UPDATE social_messages SET state='rejected',reason=?
                WHERE id=? AND state IN ('accepted','uncertain')""",
                (result.reason, mid),
            )
