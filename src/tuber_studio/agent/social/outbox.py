"""Local reservations bind channel, reply target and payload before the only external write."""

import asyncio
import json
import time
from uuid import uuid4

from ...core.models import content_hash
from ...core.social import Delivery, Outbound, SessionExpired
from .accounts import caps
from .threads import require_scope


class Outbox:
    def authorize(self, t, a, *, automatic=False, epoch=None):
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
            or m["state"] == "discarded"
        ):
            raise ValueError("原消息不适用于此会话或其授权已变化")
        return m

    def outbound(self, t, mid, body, m):
        return Outbound(
            id=mid,
            scope=t["scope"],
            peer=t["peer"],
            text=body.text,
            reply_to=m["wire_id"] if m else "",
            quote=body.quote,
            mention=body.mention,
            context=self.secrets.read(m["context"], {}) if m else {},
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
        self.check_audit(t, a, json.loads(draft["audit"]))
        return draft

    async def send(self, key, body, *, automatic=False):
        async with self.outgoing[key]:
            t, a = self.conversation(key)
            digest = content_hash(body.model_dump())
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
            if m and m["state"] == "command" and not body.draft_id:
                raise ValueError("请使用已核验的委派回执")
            if not m and "proactive_" + t["scope"] not in allowed:
                raise ValueError("该账号未获准主动联系")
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
            epoch = self.runtime.operations.policy()["epoch"] if automatic else None
            self.authorize(t, a, automatic=automatic, epoch=epoch)
            mid = uuid4().hex
            packet = self.outbound(t, mid, body, m)
            session = self.secrets.read(a["token"])
            snapshot = packet.model_dump()
            self.store.execute(
                """INSERT INTO social_messages
                (id,thread,direction,wire_id,sender,name,text,at,quote,state,reply_to,grant,request_hash,context,audit)
                VALUES(?,?,'out',?,?,?,?,?,?,'sending',?,?,?,?,?)""",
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
                    draft["audit"] if draft else "",
                ),
            )
            entered = False
            closed = False

            def before_send():
                nonlocal entered
                if entered or closed or packet.model_dump() != snapshot:
                    raise ValueError("提交目标已变化")
                self.authorize(t, a, automatic=automatic, epoch=epoch)
                if draft:
                    self.check_draft(t, a, body)
                entered = True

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
            self.store.execute(
                "UPDATE social_messages SET state=?,receipt=?,reason='' WHERE id=?",
                (result.state, result.receipt, mid),
            )
        elif result.state == "rejected":
            self.mark(mid, "rejected", result.reason)
