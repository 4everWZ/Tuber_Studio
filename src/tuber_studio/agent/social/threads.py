"""Conversations are keyed by transport, actual bot account, role and remote peer."""

import json
from uuid import uuid4

from ...core.models import content_hash
from .accounts import caps
from .models import SocialConversation, SocialMessage, SocialThread
from .timeline import page


def require_scope(t, a):
    if t["scope"] not in caps(a).capabilities:
        raise ValueError("尚未授权此类会话")
    if t["muted"] or t["departed"]:
        raise ValueError("会话已静音或已离开")


def inbound_reason(t, a, event):
    if not event.conversational:
        return "来源不属于可回复的会话消息，仅保留事件记录"
    try:
        require_scope(t, a)
    except ValueError as exc:
        return str(exc)
    allowed = caps(a).capabilities
    if event.scope == "group" and ("mentions" if event.mentioned else "unmentioned") not in allowed:
        return "未授权该群消息类型"
    if event.voice:
        return "" if "receive_voice_" + event.scope in allowed else "未授权接收该会话的语音"
    if not event.text.strip():
        return "暂不支持该消息内容"
    return ""


def public_message(m, sharing, previews):
    image = json.loads(m["audit"] or "{}").get("meme_id", "")
    return SocialMessage.model_validate(
        {
            **{field: m[field] for field in SocialMessage.model_fields if field in m},
            **sharing,
            "meme_id": image,
            "meme_url": previews.get(image, ""),
        }
    )


class Threads:
    def guard_key(self, t, a):
        return content_hash([a["epoch"], t["id"], t["revision"]])

    def conversation(self, key):
        t = self.store.one("SELECT * FROM social_threads WHERE id=?", (key,))
        if not t:
            raise ValueError("会话不存在")
        a = self.connected(t["channel"])
        if (a["account_id"], a["scope_key"]) != (t["account_id"], t["scope_key"]):
            raise ValueError("该会话属于其他账号或角色")
        return t, a

    def find_or_create(self, db, a, scope, peer, name=""):
        args = (a["channel"], a["account_id"], a["scope_key"], scope, peer)
        db.execute(
            """INSERT INTO social_threads (id,channel,account_id,scope_key,scope,peer,name)
            VALUES(?,?,?,?,?,?,?) ON CONFLICT(channel,account_id,scope_key,scope,peer) DO UPDATE SET
            name=CASE WHEN excluded.name<>'' THEN excluded.name ELSE name END""",
            (uuid4().hex, *args, name if scope == "direct" else ""),
        )
        return self.store.one(
            """SELECT * FROM social_threads WHERE channel=? AND account_id=?
                    AND scope_key=? AND scope=? AND peer=?""",
            args,
        )

    def open_thread(self, key, body):
        a = self.connected(key)
        allowed = caps(a).capabilities
        if (
            body.scope not in allowed
            or "proactive_" + body.scope not in allowed
            or body.peer == a["account_id"]
        ):
            raise ValueError("不允许主动联系该目标")
        with self.store._lock, self.store.db as db:
            self.find_or_create(db, a, body.scope, body.peer)

    def conversations(self, scope, thread=""):
        rows = self.store.all(
            """SELECT t.*,a.owner AS verified_owner,a.epoch,
            CASE WHEN m.voice THEN '［语音］' || m.text WHEN m.text='' AND json_extract(NULLIF(m.audit,''),'$.meme_id')<>''
                THEN '［表情］' ELSE m.text END AS last_text,m.at,m.state,m.source_kind
            FROM social_threads t JOIN social_accounts a USING(channel,account_id,scope_key)
            LEFT JOIN social_messages m ON m.rowid=(SELECT max(s.rowid) FROM social_messages s WHERE s.thread=t.id)
            WHERE t.scope_key=? AND a.state='connected' AND (?='' OR t.id=?) ORDER BY m.rowid DESC""",
            (scope, thread, thread),
        )
        return [
            SocialConversation(
                timeline_revision=content_hash([self.guard_key(t, t), t["timeline_revision"]]),
                id=t["id"],
                channel=t["channel"],
                scope=t["scope"],
                peer=t["peer"],
                name=t["name"] or t["peer"],
                last_text=(t["last_text"] or "")[:160],
                last_source_kind=t["source_kind"],
                updated_at=t["at"] or 0,
                state=t["state"] or "empty",
                muted=bool(t["muted"]),
                left=bool(t["departed"]),
                owner=t["scope"] == "direct" and t["peer"] == t["verified_owner"],
                person_id=t["person_id"],
            )
            for t in rows
            if self.registry.is_enabled(t["channel"])
        ]

    def thread(self, key, *, before="", after="", topic="", limit=50):
        t, a = self.conversation(key)
        peers = self.peers(t)
        conversation = self.conversations(a["scope_key"], key)[0]
        rows, refs, older, newer = page(
            self, t, a, before=before, after=after, topic=topic, limit=limit,
        )
        view = self.actor_view(t, a, t["peer"]) if t["scope"] == "direct" else {}
        previews = self.media_previews(t, rows)
        last = self.store.one(
            """SELECT text FROM social_messages WHERE thread=? AND grant=? AND direction='in'
               AND state NOT IN ('blocked','command','discarded') AND source_kind IN ('user','group')
               ORDER BY rowid DESC LIMIT 1""", (key, self.guard_key(t, a)),
        )
        context = last["text"] if last else ""
        messages = [public_message(m, self.sharing_state(m, peers), previews) for m in rows]
        drafts = {m.meme_id for m in messages if m.direction == "out" and m.state == "draft" and m.meme_url}
        return SocialThread(
            conversation=conversation,
            before=older,
            after=newer,
            topic=topic,
            originals=[public_message(m, self.sharing_state(m, peers), previews) for m in refs],
            relationship=view.get("stage", ""),
            messages=messages,
            media=self.media_options(t, a, context, drafts=drafts, relationship=view),
        )

    def message(self, key):
        m = self.store.one("SELECT rowid AS seq,* FROM social_messages WHERE id=?", (key,))
        if not m:
            raise ValueError("消息不存在")
        self.conversation(m["thread"])
        return m

    def mark(self, key, state, reason=""):
        self.store.execute("UPDATE social_messages SET state=?,reason=? WHERE id=?", (state, reason, key))

    def mute(self, key, enabled):
        self.conversation(key)
        self.store.execute("UPDATE social_threads SET muted=?,revision=revision+1 WHERE id=?", (enabled, key))

    def discard(self, key):
        m = self.message(key)
        if m["state"] != "draft" or m["direction"] != "out":
            raise ValueError("只能丢弃待审稿")
        self.mark(key, "discarded")
