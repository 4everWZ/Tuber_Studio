"""A callback acknowledges only after the event and its resume point commit."""

import asyncio
import time
from uuid import uuid4

from ...core.social import Batch, SessionExpired, Webhook
from .accounts import caps
from .identity import has_owner_challenge
from .threads import inbound_reason


class Inbox:
    async def callback(self, key, headers, body):
        a = self.connected(key)
        if not self.profile(key).webhook:
            raise ValueError("渠道不支持回调")
        async with self.receiving[key]:
            try:
                self.current(a)
                reply = await self.invoke(
                    key, "callback", self.secrets.read(a["token"]), headers, body, model=Webhook
                )
                self.current(a)
                if 200 <= reply.status < 300:
                    self.ingest(a, reply.events)
                return reply
            except SessionExpired:
                self.current(a)
                self.revoke(key)
                raise ValueError("渠道已退出") from None

    async def sync(self, key):
        if self.receiving[key].locked():
            # The long poll owns the cursor. Don't start another reader on a manual refresh.
            return
        async with self.receiving[key]:
            a = self.connected(key)
            session = self.secrets.read(a["token"])
            try:
                result = await self.invoke(
                    key, "poll", session, self.secrets.read(a["cursor"], ""), model=Batch
                )
                self.current(a)
                self.ingest(a, result.events, result.cursor, session)
            except SessionExpired:
                self.current(a)
                self.revoke(key)
            except ValueError:
                self.store.execute(
                    "UPDATE social_accounts SET reason='收件失败，已保留游标' WHERE channel=? AND epoch=?",
                    (key, a["epoch"]),
                )
                raise

    def ingest(self, a, events, cursor=None, session=None):
        self.current(a)
        channel = a["channel"]
        if any(e.kind == "revoked" for e in events):
            self.revoke(channel)
            return
        observations = []
        with self.store._lock, self.store.db as db:
            for e in events:
                if e.kind == "message" and e.sender == a["account_id"]:
                    continue
                t = self.find_or_create(db, a, e.scope, e.peer)
                if self.store.one(
                    "SELECT 1 FROM social_messages WHERE thread=? AND direction='in' AND wire_id=?",
                    (t["id"], e.id),
                ):
                    continue
                reason = inbound_reason(t, a, e)
                state = "blocked" if reason else "received"
                text = e.text if not reason and not e.voice else ""
                if e.kind in {"joined", "left"}:
                    db.execute(
                        "UPDATE social_threads SET departed=?,revision=revision+1 WHERE id=?",
                        (e.kind == "left", t["id"]),
                    )
                    state, reason, text = "blocked", ("已离开" if e.kind == "left" else "已加入"), ""
                    if e.kind == "left":
                        self.detach(db, t)
                    if e.kind == "left" and e.scope == "direct" and e.peer == a["owner"]:
                        access = caps(a)
                        access.owner_commands = False
                        db.execute(
                            "UPDATE social_accounts SET owner='',binding='',epoch=?,policy=? WHERE channel=?",
                            (uuid4().hex, access.model_dump_json(), channel),
                        )
                elif e.conversational and not reason and not e.voice and has_owner_challenge(e.text):
                    ok = self.prove(db, t, a, e)
                    state, reason, text = (
                        ("command" if ok else "blocked"),
                        ("已核验号主" if ok else "未通过身份核验"),
                        "",
                    )
                if e.conversational and not reason and e.name and e.scope == "direct":
                    db.execute("UPDATE social_threads SET name=? WHERE id=?", (e.name, t["id"]))
                mid = uuid4().hex
                db.execute(
                    """INSERT INTO social_messages(id,thread,direction,wire_id,sender,name,text,at,
                   mentioned,forwarded,quote,state,reason,context,grant,voice,source_kind)
                   VALUES(?,?,'in',?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        mid,
                        t["id"],
                        e.id,
                        e.sender,
                        e.name if e.conversational else "",
                        text,
                        e.at or time.time(),
                        e.mentioned,
                        e.forwarded,
                        e.quote,
                        state,
                        reason,
                        self.secrets.seal(e.context) if state == "received" else "",
                        self.guard_key(t, a),
                        e.voice and e.conversational,
                        e.source_kind,
                    ),
                )
                if state == "received" and not e.voice:
                    observations.append((e, mid))
                a = self.account(channel)
            db.execute(
                "UPDATE social_accounts SET last_sync=?,reason='' WHERE channel=?", (time.time(), channel)
            )
            if cursor is not None:
                db.execute(
                    "UPDATE social_accounts SET cursor=?,token=? WHERE channel=?",
                    (self.secrets.seal(cursor), self.secrets.seal(session), channel),
                )
        for e, mid in observations:
            self.observe_incoming(a, mid, e.scope, e.sender, e.name, e.text)
        self.wake.set()

    def observe_incoming(self, a, mid, scope, sender, name, text):
        self.runtime.relationships.observe(
            self.runtime.character["id"], a["platform"], sender, name, "social:" + mid, text,
            account_id=self.scope()[0],
            channel="direct_message" if scope == "direct" else "comment_reply",
        )

    def pending(self):
        return self.store.all(
            """SELECT m.id,m.thread,t.channel,
            (m.voice AND m.text='') AS needs_transcription,
            (NOT m.voice AND json_extract(a.policy,'$.owner_commands') AND t.scope='direct' AND m.sender=a.owner) AS is_owner_turn
            FROM social_messages m
            JOIN social_threads t ON t.id=m.thread JOIN social_accounts a USING(channel,account_id,scope_key)
            WHERE m.state='received' AND m.direction='in' AND a.state='connected' AND a.scope_key=?
            AND ((m.voice AND m.text='') OR json_extract(a.policy,'$.mode') IN ('auto','draft') OR
                (NOT m.voice AND json_extract(a.policy,'$.owner_commands') AND t.scope='direct' AND m.sender=a.owner))
            ORDER BY m.rowid""",
            (self.scope_key(),),
        )

    async def process(self, mid, *, transcription_only=False):
        m = self.message(mid)
        t, a = self.conversation(m["thread"])
        if not self.store.execute(
            "UPDATE social_messages SET state='processing' WHERE id=? AND state='received'", (mid,)
        ).rowcount:
            return
        try:
            if self.guard_key(t, a) != m["grant"]:
                self.mark(mid, "blocked", "身份或会话权限已变化")
                return
            if m["at"] < a["granted_at"]:
                self.mark(mid, "manual", "授权前的历史消息，未自动处理")
                return
            if m["voice"] and not m["text"]:
                await self.transcribe_incoming(t, a, m)
                m = self.message(mid)
                if transcription_only and caps(a).mode != "manual":
                    self.mark(mid, "received")
                    return
            if not m["voice"] and await self.try_command(t, a, m):
                return
            if caps(a).mode == "manual":
                self.mark(mid, "manual", "等待手动处理")
                return
            try:
                await self.draft(t["id"], mid, automatic=True)
            except (ValueError, SessionExpired):
                raise
            except Exception:
                # A failed generation can be handled manually. Never reset a later
                # draft, uncertain submission, or a concurrent authorization block.
                self.store.execute(
                    "UPDATE social_messages SET state='manual',reason='起草未完成，请人工核对' "
                    "WHERE id=? AND state='processing'",
                    (mid,),
                )
        except (ValueError, SessionExpired):
            self.store.execute(
                "UPDATE social_messages SET state='blocked',reason='条件已变化，请核对后手动处理' WHERE id=? AND state='processing'",
                (mid,),
            )
        except Exception:
            self.mark(mid, "blocked", "处理未完成，请人工核对")
        finally:
            if m["voice"]:
                self.store.execute("UPDATE social_messages SET context='' WHERE id=? AND text=''", (mid,))

    async def run(self):
        while True:
            self.wake.clear()
            self.tick()
            try:
                async with asyncio.timeout(2):
                    await self.wake.wait()
            except TimeoutError:
                pass

    def tick(self):
        for key, task in list(self.work.items()):
            if task.done():
                if not task.cancelled():
                    task.exception()
                del self.work[key]
        if not self.store.one("SELECT 1 FROM social_accounts WHERE state='connected' LIMIT 1"):
            return
        accounts = self.active_accounts()
        if not accounts:
            return
        profiles = {p.id: p for p in self.profiles()}
        for a in accounts:
            channel = a["channel"]
            if not self.registry.is_enabled(channel) or not caps(a).capabilities:
                continue
            if (
                channel not in self.work
                and channel in profiles
                and profiles[channel].polling
                and time.time() >= self.next_poll.get(channel, 0)
            ):
                self.next_poll[channel] = time.time() + 3
                self.work[channel] = asyncio.create_task(self.sync(channel))
        policy = self.runtime.operations.policy()
        available = (
            policy["enabled"] and not policy["emergency"] and self.runtime.operations.permits("interaction")
        )
        if policy["emergency"]:
            return
        for row in self.pending():
            key = "reply:" + row["channel"]
            if not available and not row["is_owner_turn"] and not row["needs_transcription"]:
                continue
            if key not in self.work and self.registry.is_enabled(row["channel"]):
                self.work[key] = asyncio.create_task(self.process(row["id"], transcription_only=not available))

    def start(self):
        if self.worker is None:
            self.worker = asyncio.create_task(self.run(), name="social-inbox")

    async def close(self):
        tasks = [*self.work.values()]
        if self.worker:
            tasks.append(self.worker)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self.worker = None
        self.work.clear()
