"""Operator-only proposals and evidence. The domain owns revision history and effective values."""

import json
import time

from ...core.models import content_hash
from ...core.resource_plugins import ResourceProposal
from ...core.store import dump


def owner_key(principal, account, character):
    return content_hash([principal, str(account or ""), character])


class ProposalLedger:
    def __init__(self, store):
        self.store = store
        store.db.executescript("""
            CREATE TABLE IF NOT EXISTS resource_proposals(
                id TEXT PRIMARY KEY, owner TEXT NOT NULL, plugin TEXT NOT NULL, resource TEXT NOT NULL,
                request TEXT NOT NULL, fingerprint TEXT NOT NULL, state TEXT NOT NULL,
                payload TEXT NOT NULL, patch TEXT NOT NULL, authority TEXT NOT NULL,
                scope_hash TEXT NOT NULL, created_at REAL NOT NULL, updated_at REAL NOT NULL,
                UNIQUE(owner,request));
            CREATE INDEX IF NOT EXISTS resource_history
                ON resource_proposals(owner,plugin,resource,created_at DESC);
            CREATE TABLE IF NOT EXISTS resource_feedback(
                id INTEGER PRIMARY KEY, proposal TEXT NOT NULL REFERENCES resource_proposals(id),
                text TEXT NOT NULL, created_at REAL NOT NULL);
        """)

    def by_request(self, owner, request_id, fingerprint):
        row = self.store.one(
            "SELECT id,fingerprint FROM resource_proposals WHERE owner=? AND request=?",
            (owner, request_id),
        )
        if row and row["fingerprint"] != fingerprint:
            raise ValueError("同一请求编号已用于不同的目标或范围")
        return row["id"] if row else None

    def save(self, owner, request_id, fingerprint, proposal, patch, authority, lock):
        self.store.execute(
            """INSERT INTO resource_proposals
            (id,owner,plugin,resource,request,fingerprint,state,payload,patch,authority,scope_hash,created_at,updated_at)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(owner,request) DO NOTHING""",
            (proposal.id, owner, proposal.plugin_id, proposal.resource_id, request_id, fingerprint,
             proposal.status, proposal.model_dump_json(), dump(patch), authority, lock,
             proposal.created_at, proposal.created_at),
        )
        return self.by_request(owner, request_id, fingerprint)

    def load(self, owner, identity):
        row = self.store.one("SELECT * FROM resource_proposals WHERE owner=? AND id=?", (owner, identity))
        if not row:
            raise ValueError("当前号主、账号和角色下没有这份提案")
        return ResourceProposal.model_validate_json(row["payload"]), json.loads(row["patch"]), row

    def applied(self, owner):
        return self.store.all(
            """SELECT payload,updated_at FROM resource_proposals
            WHERE owner=? AND state='applied' ORDER BY updated_at DESC LIMIT 4""", (owner,),
        )

    def recent(self, owner, plugin, resource):
        return self.store.all(
            """SELECT * FROM resource_proposals WHERE owner=? AND plugin=? AND resource=?
            ORDER BY created_at DESC,rowid DESC LIMIT 50""",
            (owner, plugin, resource),
        )

    def transition(self, item, status, **updates):
        revised = item.model_copy(update={"status": status, **updates})
        changed = self.store.execute(
            """UPDATE resource_proposals SET state=?,payload=?,updated_at=?
            WHERE id=? AND state='pending'""",
            (status, revised.model_dump_json(), time.time(), item.id),
        ).rowcount
        if changed:
            return revised
        row = self.store.one("SELECT payload FROM resource_proposals WHERE id=?", (item.id,))
        return ResourceProposal.model_validate_json(row["payload"])

    def feedback(self, item, text):
        if item.status != "applied":
            raise ValueError("只能为已应用的修改记录实际反馈")
        if not text.strip() or len(text) > 1500:
            raise ValueError("请填写 1 到 1500 字的反馈")
        updated = item.model_copy(update={"feedback": text.strip()})
        now = time.time()
        with self.store._lock, self.store.db as db:
            if db.execute(
                """UPDATE resource_proposals SET payload=?,updated_at=?
                WHERE id=? AND state='applied' AND payload<>?""",
                (updated.model_dump_json(), now, item.id, updated.model_dump_json()),
            ).rowcount:
                db.execute("INSERT INTO resource_feedback(proposal,text,created_at) VALUES(?,?,?)",
                           (item.id, updated.feedback, now))
        return updated
