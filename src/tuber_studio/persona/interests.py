"""Role interests store only references. Each audience must resolve them anew."""

import time
from typing import Literal

from pydantic import Field

from ..core.models import StrictModel, content_hash


class InterestAction(StrictModel):
    action: Literal["save", "shelve", "resume", "drop"]
    expected_version: int = Field(ge=0)
    operation_id: str = Field(min_length=1, max_length=100)


class InterestProgress(StrictModel):
    saved: int
    following: int
    shelved: int


class Interests:
    def __init__(self, store):
        self.store = store
        store.execute("""CREATE TABLE IF NOT EXISTS persona_interests(
            id TEXT PRIMARY KEY, character_id TEXT NOT NULL, account_id TEXT NOT NULL, source_id TEXT NOT NULL,
            state TEXT NOT NULL, version INTEGER NOT NULL, updated_at REAL NOT NULL,
            UNIQUE(character_id,account_id,source_id))""")
        store.execute("""CREATE TABLE IF NOT EXISTS persona_interest_actions(
            interest_id TEXT NOT NULL, operation_id TEXT NOT NULL, request TEXT NOT NULL,
            PRIMARY KEY(interest_id,operation_id))""")

    @staticmethod
    def key(character, account, source):
        return content_hash([character, account, source])

    def list(self, character, account):
        rows = self.store.all(
            "SELECT id,source_id,state,version,updated_at FROM persona_interests "
            "WHERE character_id=? AND account_id=? ORDER BY updated_at DESC", (character, account),
        )
        for row in rows:
            if row["state"] == "following" and row["updated_at"] <= time.time() - 90 * 86400:
                row["state"] = "faded"
        return rows

    def progress(self, character, account):
        # Only counts of the character's choices. Source details still require
        # the appropriate audience-specific lookup when opening a topic.
        states = [row["state"] for row in self.list(character, account)]
        return InterestProgress(saved=states.count("saved"), following=states.count("following"),
                                shelved=states.count("shelved"))

    def apply(self, character, account, source, change: InterestAction, *, autonomous=False):
        identity = self.key(character, account, source)
        db = self.store.db
        if not db.in_transaction:
            raise RuntimeError("兴趣变更须与授权复核共用事务")
        request = content_hash(change.model_dump())
        old = db.execute(
            "SELECT request FROM persona_interest_actions WHERE interest_id=? AND operation_id=?",
            (identity, change.operation_id),
        ).fetchone()
        if old:
            if old[0] != request:
                raise ValueError("兴趣操作编号已使用")
            return
        row = db.execute("SELECT state,version FROM persona_interests WHERE id=?", (identity,)).fetchone()
        if (row["version"] if row else 0) != change.expected_version:
            raise ValueError("兴趣记录已变化，请刷新后重试")
        if not row and change.action != "save":
            raise ValueError("请先收藏素材")
        if autonomous and row and row["state"] != "following":
            return
        state = {"save": "following" if autonomous else "saved", "shelve": "shelved",
                 "resume": "following", "drop": "dropped"}[change.action]
        db.execute(
            "INSERT INTO persona_interests VALUES(?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET "
            "state=excluded.state,version=excluded.version,updated_at=excluded.updated_at",
            (identity, character, account, source, state, change.expected_version + 1, time.time()),
        )
        db.execute("INSERT INTO persona_interest_actions VALUES(?,?,?)", (identity, change.operation_id, request))
