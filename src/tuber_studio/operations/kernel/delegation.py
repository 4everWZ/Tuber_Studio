"""One authenticated operator turn can authorize one exact outbound intent."""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass

from ...core.models import content_hash


def install_delegations(db):
    # The private utterance stays in its original chat. A grant cannot be reconstructed
    # from a public intent, a second delivery of the message or a restart.
    db.execute("""
        CREATE TABLE IF NOT EXISTS operation_delegations(
            origin TEXT PRIMARY KEY, assignment TEXT NOT NULL UNIQUE, scope_hash TEXT NOT NULL,
            instruction_hash TEXT NOT NULL, intent_id TEXT UNIQUE, snapshot TEXT NOT NULL,
            state TEXT NOT NULL, token TEXT UNIQUE, created_at REAL NOT NULL
        )
    """)


def _snapshot(row):
    return content_hash({key: row[key] for key in (
        "id", "account_id", "character_id", "character_version", "kind", "source_key",
        "target", "text", "evidence", "material_keys", "updated_at",
    )})


def submitted_snapshot(row):
    """The write binding survives reconciliation updates to the intent's status and clock."""
    return _snapshot(row | {"updated_at": None})


@dataclass(frozen=True)
class SingleUseGrant:
    origin: str
    assignment: str
    scope_hash: str
    instruction_hash: str
    check_origin: Callable[[], None]

    def previous(self, store):
        record = store.one("SELECT * FROM operation_delegations WHERE origin=?", (self.origin,))
        if record and (record["scope_hash"], record["instruction_hash"]) != (self.scope_hash, self.instruction_hash):
            raise ValueError("原消息已绑定其他身份或操作")
        return record

    def bind(self, db, row, *, authorized):
        if not db.in_transaction or row["target"].get("delegation_id") != self.assignment:
            raise ValueError("委派与候选没有原子绑定")
        db.execute(
            "INSERT INTO operation_delegations VALUES(?,?,?,?,?,?,?,NULL,?)",
            (self.origin, self.assignment, self.scope_hash, self.instruction_hash, row["id"], _snapshot(row),
             "issued" if authorized else "held", time.time()),
        )

    def verify(self, browsing, row):
        self.check_origin()
        policy = browsing.operations.policy()
        if policy["emergency"] or policy["epoch"] != row["epoch"] or browsing.operations.draining:
            raise ValueError("运营权限已变化，本次委派停止")
        saved = self.previous(browsing.store)
        if (not saved or saved["state"] != "issued" or saved["assignment"] != self.assignment
                or saved["snapshot"] != _snapshot(row) or row["status"] != "pending_review"):
            raise ValueError("委派正文、目标或审核状态已变化")

    def consume(self, browsing, row, token):
        # Run inside OperationsControl.reserve. Quota failure rolls back both records.
        db = browsing.store.db
        if not db.in_transaction:
            raise RuntimeError("委派必须和写入额度一起结算")
        self.verify(browsing, row)
        if not db.execute(
            "UPDATE operation_delegations SET state='submitted',token=?,snapshot=? "
            "WHERE origin=? AND assignment=? AND state='issued' AND token IS NULL",
            (token, submitted_snapshot(row), self.origin, self.assignment),
        ).rowcount:
            raise ValueError("该委派已使用")

    def release(self, store, *, cancelled=False):
        if cancelled:
            # If stopped during a public read or composition there is no intent yet.
            # Preserve the original request id so a delayed transport retry cannot publish.
            store.execute(
                "INSERT INTO operation_delegations VALUES(?,?,?,?,NULL,'','cancelled',NULL,?) "
                "ON CONFLICT(origin) DO NOTHING",
                (self.origin, self.assignment, self.scope_hash, self.instruction_hash, time.time()),
            )
        store.execute(
            "UPDATE operation_delegations SET state=? WHERE origin=? AND assignment=? AND state='issued'",
            ("cancelled" if cancelled else "held", self.origin, self.assignment),
        )
