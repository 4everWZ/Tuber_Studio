"""Per-source grants for a linked contact's own words, separate from owner memory."""

from uuid import uuid4

from ...core.models import content_hash
from ...persona.memory.daily.models import contains_memory_credential
from .accounts import caps


class ContactSharing:
    def peers(self, t):
        if not t["person_id"] or t["scope"] != "direct":
            return {}
        account, role, version = self.scope()[:3]
        preference = self.runtime.daily_memory.preference([account, role, version])
        if not preference["enabled"]:
            return {}
        peers = {}
        for row in self.store.all(
            """SELECT t.*,a.epoch,a.policy,a.platform,a.owner FROM social_threads t
             JOIN social_accounts a USING(channel,account_id,scope_key)
             WHERE t.person_id=? AND t.scope_key=? AND t.scope='direct' AND a.state='connected'
             AND NOT t.departed AND NOT t.muted ORDER BY t.id""",
            (t["person_id"], t["scope_key"]),
        ):
            if (
                row["owner"] == row["peer"]
                or not self.registry.is_enabled(row["channel"])
                or "direct" not in caps(row).capabilities
            ):
                continue
            status = self.runtime.relationships.sharing_status(account, role, row["platform"], row["peer"])
            if status["enabled"]:
                peers[row["id"]] = {
                    "endpoint": row["platform"] + " · " + row["peer"],
                    "revision": content_hash([self.guard_key(row, row), status, preference]),
                }
        return peers if len(peers) > 1 and t["id"] in peers else {}

    @staticmethod
    def sharing_state(m, peers):
        eligible = bool(
            peers
            and m["direction"] == "in"
            and m["state"] not in {"command", "blocked"}
            and not m["forwarded"]
            and not m["quote"]
            and m["text"]
            and not contains_memory_credential(m["text"])
        )
        targets = [v["endpoint"] for k, v in peers.items() if k != m["thread"]] if eligible else []
        stamp = content_hash([m["id"], m["text"], peers]) if eligible else ""
        revision = content_hash([stamp, m["nonce"]]) if eligible else ""
        return {
            "shareable": eligible,
            "shared": bool(eligible and m["stamp"] == stamp),
            "share_targets": targets,
            "sharing_revision": revision,
        }

    def share_message(self, key, body):
        m = self.message(key)
        t, _ = self.conversation(m["thread"])
        peers = self.peers(t)
        record = self.store.one("SELECT * FROM social_shares WHERE message=?", (key,)) or {
            "nonce": None,
            "stamp": None,
        }
        state = self.sharing_state(m | record, peers)
        if not state["shareable"] or state["sharing_revision"] != body.revision:
            raise ValueError("联系人、消息或共享范围已更新，请刷新")
        stamp = content_hash([key, m["text"], peers]) if body.enabled else ""
        self.store.execute("INSERT OR REPLACE INTO social_shares VALUES (?,?,?)", (key, stamp, uuid4().hex))

    def contact_memory(self, t):
        peers = self.peers(t)
        if not peers:
            return [], {}
        rows = self.store.all(
            """SELECT m.*,s.stamp,s.nonce FROM social_messages m JOIN social_shares s ON s.message=m.id
            JOIN social_threads t ON t.id=m.thread WHERE t.person_id=? AND m.thread<>? AND s.stamp<>''
            ORDER BY m.rowid DESC""",
            (t["person_id"], t["id"]),
        )
        texts = []
        audit = {}
        for row in rows:
            if row["thread"] not in peers:
                continue
            state = self.sharing_state(row, peers)
            if state["shared"]:
                texts.append(row["text"])
                audit[row["id"]] = state["sharing_revision"]
        return texts, audit
