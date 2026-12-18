"""SQLite audit log for control plane batch executions, rollbacks, and undos."""

from __future__ import annotations

import json
import time
from typing import Any
from uuid import uuid4

from ...core.store import dump

_SCHEMA = """
CREATE TABLE IF NOT EXISTS control_audit(
    batch_id TEXT PRIMARY KEY,
    request_id TEXT NOT NULL,
    account_id TEXT NOT NULL,
    character_id TEXT NOT NULL,
    scope TEXT NOT NULL,
    max_risk_tier TEXT NOT NULL,
    status TEXT NOT NULL,
    ops_json TEXT NOT NULL,
    before_json TEXT NOT NULL,
    after_json TEXT NOT NULL,
    created_at REAL NOT NULL,
    undone_at REAL
);
CREATE INDEX IF NOT EXISTS control_audit_lookup
    ON control_audit(character_id, account_id, created_at DESC);
CREATE TABLE IF NOT EXISTS control_pending_previews(
    request_id TEXT PRIMARY KEY,
    batch_json TEXT NOT NULL,
    created_at REAL NOT NULL
);
"""


def _decode_row(row: Any) -> dict[str, Any]:
    data = dict(row)
    return {
        "batch_id": data["batch_id"],
        "request_id": data["request_id"],
        "account_id": data["account_id"],
        "character_id": data["character_id"],
        "scope": data["scope"],
        "max_risk_tier": data["max_risk_tier"],
        "status": data["status"],
        "ops": json.loads(data["ops_json"]),
        "before": json.loads(data["before_json"]),
        "after": json.loads(data["after_json"]),
        "created_at": float(data["created_at"]),
        "undone_at": float(data["undone_at"]) if data["undone_at"] is not None else None,
    }


class ControlAuditStore:
    """Durable SQLite audit store for control plane batches."""

    def __init__(self, store: Any) -> None:
        self.store = store
        self.db = store.db
        self.db.executescript(_SCHEMA)
        self.db.commit()

    def record_batch(
        self,
        *,
        batch_id: str | None = None,
        request_id: str,
        account_id: str,
        character_id: str,
        scope: str,
        max_risk_tier: str,
        status: str,
        ops: list[dict[str, Any]],
        before: dict[str, Any] | list[Any],
        after: dict[str, Any] | list[Any],
        created_at: float | None = None,
    ) -> dict[str, Any]:
        """Insert a control batch audit record and return the decoded entry."""
        resolved_id = batch_id or uuid4().hex
        ts = float(created_at if created_at is not None else time.time())
        with self.db:
            self.db.execute(
                "INSERT INTO control_audit("
                "batch_id, request_id, account_id, character_id, scope, max_risk_tier, "
                "status, ops_json, before_json, after_json, created_at, undone_at"
                ") VALUES (?,?,?,?,?,?,?,?,?,?,?,NULL)",
                (
                    resolved_id,
                    str(request_id),
                    str(account_id),
                    str(character_id),
                    str(scope),
                    str(max_risk_tier),
                    str(status),
                    dump(ops),
                    dump(before),
                    dump(after),
                    ts,
                ),
            )
        return self.get_batch(resolved_id)  # type: ignore[return-value]

    def applied_batch_id(self, request_id: str) -> str:
        row = self.db.execute(
            "SELECT batch_id FROM control_audit WHERE request_id=? AND status='applied' ORDER BY created_at DESC LIMIT 1",
            (request_id,),
        ).fetchone()
        return row[0] if row else ""

    def get_batch(self, batch_id: str) -> dict[str, Any] | None:
        """Fetch a single audit record by batch_id."""
        row = self.db.execute(
            "SELECT * FROM control_audit WHERE batch_id=?",
            (batch_id,),
        ).fetchone()
        return _decode_row(row) if row is not None else None

    def mark_rolled_back(
        self,
        batch_id: str,
        *,
        after: dict[str, Any] | list[Any] | None = None,
    ) -> dict[str, Any] | None:
        """Mark an audit batch as rolled_back after mid-batch failure recovery."""
        with self.db:
            if after is not None:
                self.db.execute(
                    "UPDATE control_audit SET status='rolled_back', after_json=? WHERE batch_id=?",
                    (dump(after), batch_id),
                )
            else:
                self.db.execute(
                    "UPDATE control_audit SET status='rolled_back' WHERE batch_id=?",
                    (batch_id,),
                )
        return self.get_batch(batch_id)

    def mark_undone(
        self,
        batch_id: str,
        *,
        undone_at: float | None = None,
    ) -> dict[str, Any] | None:
        """Mark an applied audit batch as undone with a timestamp."""
        ts = float(undone_at if undone_at is not None else time.time())
        with self.db:
            self.db.execute(
                "UPDATE control_audit SET status='undone', undone_at=? "
                "WHERE batch_id=? AND status='applied'",
                (ts, batch_id),
            )
        return self.get_batch(batch_id)

    def list_batches(
        self,
        *,
        account_id: str | None = None,
        character_id: str | None = None,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        """List recent control audit batches filtered optionally by account/character."""
        clauses: list[str] = []
        args: list[Any] = []
        if account_id is not None:
            clauses.append("account_id=?")
            args.append(str(account_id))
        if character_id is not None:
            clauses.append("character_id=?")
            args.append(str(character_id))
        where = f"WHERE {' AND '.join(clauses)} " if clauses else ""
        rows = self.db.execute(
            f"SELECT * FROM control_audit {where}ORDER BY created_at DESC, batch_id DESC LIMIT ?",
            (*args, max(1, int(limit))),
        ).fetchall()
        return [_decode_row(row) for row in rows]

    def save_pending_preview(self, request_id: str, batch_payload: dict[str, Any]) -> None:
        """Persist a compiled T1 batch pending confirmation keyed by request_id."""
        with self.db:
            self.db.execute(
                "INSERT OR REPLACE INTO control_pending_previews(request_id, batch_json, created_at) "
                "VALUES (?,?,?)",
                (str(request_id), dump(batch_payload), time.time()),
            )

    def get_pending_preview(self, request_id: str) -> dict[str, Any] | None:
        """Load a pending T1 batch payload by request_id."""
        row = self.db.execute(
            "SELECT batch_json FROM control_pending_previews WHERE request_id=?",
            (str(request_id),),
        ).fetchone()
        return json.loads(row["batch_json"]) if row is not None else None

    def delete_pending_preview(self, request_id: str) -> None:
        """Remove a pending T1 batch after confirmation."""
        with self.db:
            self.db.execute(
                "DELETE FROM control_pending_previews WHERE request_id=?",
                (str(request_id),),
            )
