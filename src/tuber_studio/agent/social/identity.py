"""Proof of possession for the operator, explicit relationship links for everyone else."""

import secrets
import time
from uuid import uuid4

from ...core.models import content_hash
from .accounts import caps
from .models import Challenge

OWNER_CHALLENGE_PREFIX = "AQUA-"


def has_owner_challenge(text):
    return text.strip().upper().startswith(OWNER_CHALLENGE_PREFIX)


class Identities:
    def owner_endpoints(self, character):
        if not getattr(getattr(self.runtime, "tasks", None), "identity", None):
            return {}
        if (
            character.get("id") != self.runtime.character["id"]
            or character.get("version") != self.runtime.character["version"]
        ):
            return {}
        return {
            (a["platform"], a["owner"]): a["binding"]
            for a in self.active_accounts()
            if a["owner"] and self.registry.is_enabled(a["channel"]) and "direct" in caps(a).capabilities
        }

    def relationships(self, character):
        if (
            not getattr(getattr(self.runtime, "tasks", None), "identity", None)
            or character.get("id") != self.runtime.character["id"]
        ):
            return {}
        groups = {}
        rows = self.store.all(
            """SELECT a.platform,t.peer,t.person_id,t.channel FROM social_threads t
            JOIN social_accounts a USING(channel,scope_key,account_id) WHERE t.scope_key=? AND t.person_id<>''
            AND a.state='connected' AND t.scope='direct' AND t.peer<>a.owner AND NOT t.departed""",
            (self.scope_key(),),
        )
        for r in rows:
            if self.registry.is_enabled(r["channel"]):
                groups.setdefault(r["person_id"], []).append((r["platform"], r["peer"]))
        return {
            actor: [peer for peer in people if peer != actor]
            for people in groups.values()
            for actor in people
        }

    def detach(self, db, thread):
        group = thread["person_id"]
        if not group:
            return
        db.execute("UPDATE social_threads SET person_id='', revision=revision+1 WHERE id=?", (thread["id"],))
        db.execute(
            """UPDATE social_threads SET revision=revision+1, person_id=CASE WHEN
            (SELECT count(*) FROM social_threads WHERE person_id=?)<2 THEN '' ELSE person_id END
            WHERE person_id=?""",
            (group, group),
        )

    def link(self, key, other):
        t, a = self.conversation(key)
        if t["scope"] != "direct" or a["owner"] == t["peer"]:
            raise ValueError("仅能关联非号主的私聊联系人")
        if other is None:
            with self.store._lock, self.store.db as db:
                self.detach(db, t)
            return
        target, b = self.conversation(other)
        if (
            target["scope"] != "direct"
            or b["owner"] == target["peer"]
            or t["channel"] == target["channel"]
            or t["departed"]
            or target["departed"]
        ):
            raise ValueError("请先在另一渠道核对同一联系人")
        if t["person_id"] and target["person_id"] and t["person_id"] != target["person_id"]:
            raise ValueError("请先解除已有关系关联")
        group = target["person_id"] or t["person_id"] or uuid4().hex
        if self.store.one(
            "SELECT 1 FROM social_threads WHERE person_id=? AND channel IN (?,?) AND id NOT IN (?,?)",
            (group, t["channel"], target["channel"], key, other),
        ):
            raise ValueError("同一渠道已有对应联系人")
        self.store.execute(
            "UPDATE social_threads SET person_id=?,revision=revision+1 WHERE id IN (?,?) OR person_id=?",
            (group, key, other, group),
        )

    def challenge(self, key):
        t, a = self.conversation(key)
        if (
            t["scope"] != "direct"
            or t["departed"]
            or t["muted"]
            or t["person_id"]
            or "direct" not in caps(a).capabilities
            or a["owner"]
        ):
            raise ValueError("请先启用单独私聊，解除已有绑定并核对对方身份")
        challenge = Challenge(code=OWNER_CHALLENGE_PREFIX + secrets.token_hex(12), expires_at=time.time() + 300)
        self.store.execute(
            "INSERT OR REPLACE INTO social_challenges VALUES(?,?,?,?,?)",
            (t["channel"], key, content_hash(challenge.code), challenge.expires_at, a["epoch"]),
        )
        return challenge

    def prove(self, db, t, a, event):
        if event.voice:
            return False
        challenge = self.store.one("SELECT * FROM social_challenges WHERE thread=?", (t["id"],))
        if not (
            challenge
            and challenge["epoch"] == a["epoch"]
            and time.time() <= challenge["expires"]
            and t["scope"] == "direct"
            and not t["person_id"]
            and not event.quote
            and not event.forwarded
            and not t["muted"]
            and not t["departed"]
            and "direct" in caps(a).capabilities
            and secrets.compare_digest(challenge["code_hash"], content_hash(event.text.strip()))
        ):
            return False
        db.execute("DELETE FROM social_challenges WHERE channel=?", (a["channel"],))
        db.execute(
            "UPDATE social_accounts SET owner=?,binding=?,epoch=?,granted_at=? WHERE channel=?",
            (event.sender, uuid4().hex, uuid4().hex, time.time(), a["channel"]),
        )
        return True

    def unbind(self, key):
        a = self.connected(key)
        access = caps(a)
        access.owner_commands = False
        access.approval_confirmations = False
        access.incoming_calls = False
        now = time.time()
        with self.store._lock, self.store.db as db:
            db.execute("DELETE FROM social_challenges WHERE channel=?", (key,))
            db.execute(
                "UPDATE social_accounts SET owner='',binding='',policy=?,epoch=?,granted_at=? WHERE channel=?",
                (access.model_dump_json(), uuid4().hex, now, key),
            )
            db.execute(
                "UPDATE social_policy_settings SET preferred_contact_channel='', revision=revision+1, updated_at=? "
                "WHERE scope_key=? AND preferred_contact_channel=?",
                (now, self.scope_key(), key),
            )
            self._revoke_channel_overrides(db, key)
            self._revoke_channel_approvals(db, key, "号主身份已解除绑定")

    def actor_view(self, t, account, uid):
        role = self.runtime.character
        return self.runtime.world_state.social_context(
            role,
            self.scope()[0],
            account["platform"],
            uid,
            channel="direct_message" if t["scope"] == "direct" else "comment_reply",
        )
