"""Transactional SQLite persistence for owner contact state, commitments, requests, and receipts."""

from __future__ import annotations

import json
import sqlite3
import time
from collections.abc import Iterator, Sequence
from contextlib import contextmanager, nullcontext
from typing import Any, get_args
from uuid import uuid4

from ...core.store import dump
from .contact_models import (
    CommitmentCreate,
    CommitmentRecord,
    CommitmentStatus,
    ContactMediaKind,
    ContactReceiptRecord,
    ContactReceiptStatus,
    ContactRequestCreate,
    ContactRequestRecord,
    ContactRequestStatus,
    DeclinedChannelRecord,
    OwnerContactState,
    TaskOriginScope,
)

_OPEN_COMMITMENT_STATUSES: tuple[CommitmentStatus, ...] = ("active", "reminded", "paused")
_ACTIVE_REQUEST_STATUSES: tuple[ContactRequestStatus, ...] = (
    "planned",
    "queued",
    "dispatched",
    "accepted",
    "delivered",
    "uncertain",
    "cancelled",
    "owner_replied",
    "completed",
)


def _loads_dict(raw: str | None) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _loads_list(raw: str | None, default: list[Any] | None = None) -> list[Any]:
    if not raw:
        return list(default or [])
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return list(default or [])
    return parsed if isinstance(parsed, list) else list(default or [])


class OwnerContactStore:
    """SQLite store separating owner contact state, commitment progress, requests, and media receipts."""

    def __init__(self, store: Any) -> None:
        self.store = store
        self._db: sqlite3.Connection = store.db if hasattr(store, "db") else store
        self._lock = getattr(store, "_lock", None)
        self._install_storage()

    @contextmanager
    def _tx(self, *, immediate: bool = False) -> Iterator[sqlite3.Connection]:
        lock_ctx = self._lock if self._lock is not None else nullcontext()
        with lock_ctx, self._db:
            if immediate:
                self._db.execute("BEGIN IMMEDIATE")
            yield self._db

    def _one(self, sql: str, args: Sequence[Any] = ()) -> dict[str, Any] | None:
        lock_ctx = self._lock if self._lock is not None else nullcontext()
        with lock_ctx:
            row = self._db.execute(sql, tuple(args)).fetchone()
            return dict(row) if row is not None else None

    def _all(self, sql: str, args: Sequence[Any] = ()) -> list[dict[str, Any]]:
        lock_ctx = self._lock if self._lock is not None else nullcontext()
        with lock_ctx:
            rows = self._db.execute(sql, tuple(args)).fetchall()
            return [dict(row) for row in rows]

    @staticmethod
    def scope_key(account_id: str, character_id: str, owner_id: str = "") -> str:
        return dump([str(account_id or ""), str(character_id or ""), str(owner_id or "")])

    def _install_storage(self) -> None:
        with self._tx():
            self._db.executescript(
                """
                CREATE TABLE IF NOT EXISTS owner_contact_state(
                    scope_key TEXT PRIMARY KEY,
                    account_id TEXT NOT NULL DEFAULT '',
                    character_id TEXT NOT NULL DEFAULT '',
                    owner_id TEXT NOT NULL DEFAULT '',
                    unreplied_daily_shares INTEGER NOT NULL DEFAULT 0,
                    fresh_share_attempts_since_reply INTEGER NOT NULL DEFAULT 0,
                    daily_willingness REAL NOT NULL DEFAULT 1.0,
                    last_daily_share_at REAL,
                    last_owner_reply_at REAL,
                    last_owner_reply_channel TEXT NOT NULL DEFAULT '',
                    last_owner_reply_id TEXT NOT NULL DEFAULT '',
                    declined_channels_json TEXT NOT NULL DEFAULT '{}',
                    updated_at REAL NOT NULL DEFAULT 0.0
                );
                CREATE TABLE IF NOT EXISTS owner_commitments(
                    id TEXT PRIMARY KEY,
                    account_id TEXT NOT NULL DEFAULT '',
                    character_id TEXT NOT NULL DEFAULT '',
                    owner_id TEXT NOT NULL DEFAULT '',
                    title TEXT NOT NULL,
                    summary TEXT NOT NULL DEFAULT '',
                    origin_channel TEXT NOT NULL DEFAULT 'chat',
                    origin_session_id TEXT NOT NULL DEFAULT '',
                    origin_utterance_id TEXT NOT NULL DEFAULT '',
                    goal_id TEXT,
                    task_id TEXT,
                    dedup_key TEXT,
                    status TEXT NOT NULL DEFAULT 'active',
                    due_at REAL,
                    expires_at REAL,
                    next_followup_at REAL,
                    followup_interval_seconds REAL NOT NULL DEFAULT 3600.0,
                    max_reminders INTEGER NOT NULL DEFAULT 3,
                    reminder_count INTEGER NOT NULL DEFAULT 0,
                    stop_condition TEXT NOT NULL DEFAULT 'owner_confirmed',
                    confirmed_by_utterance_id TEXT,
                    confirmed_channel TEXT,
                    confirmed_at REAL,
                    cancelled_reason TEXT,
                    required_media_json TEXT NOT NULL DEFAULT '["text"]',
                    metadata_json TEXT NOT NULL DEFAULT '{}',
                    created_at REAL NOT NULL DEFAULT 0.0,
                    updated_at REAL NOT NULL DEFAULT 0.0
                );
                CREATE INDEX IF NOT EXISTS idx_owner_commitments_scope_due
                    ON owner_commitments(account_id, character_id, owner_id, status, next_followup_at);
                CREATE INDEX IF NOT EXISTS idx_owner_commitments_dedup
                    ON owner_commitments(account_id, character_id, owner_id, dedup_key)
                    WHERE dedup_key IS NOT NULL;
                CREATE TABLE IF NOT EXISTS owner_contact_requests(
                    id TEXT PRIMARY KEY,
                    account_id TEXT NOT NULL DEFAULT '',
                    character_id TEXT NOT NULL DEFAULT '',
                    owner_id TEXT NOT NULL DEFAULT '',
                    kind TEXT NOT NULL,
                    share_source TEXT NOT NULL DEFAULT '',
                    reason TEXT NOT NULL,
                    summary TEXT NOT NULL,
                    related_commitment_id TEXT,
                    related_goal_id TEXT,
                    related_task_id TEXT,
                    task_origin_json TEXT,
                    target_channel TEXT NOT NULL DEFAULT '',
                    target_session_id TEXT NOT NULL DEFAULT '',
                    routing_mode TEXT NOT NULL DEFAULT 'preferred',
                    required_media_json TEXT NOT NULL DEFAULT '["text"]',
                    dedup_key TEXT NOT NULL,
                    valid_until REAL NOT NULL,
                    expected_binding TEXT NOT NULL DEFAULT '',
                    expected_authority_epoch TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'planned',
                    accepted_at REAL,
                    delivered_at REAL,
                    owner_replied_at REAL,
                    owner_reply_utterance_id TEXT,
                    completed_at REAL,
                    cancelled_at REAL,
                    unavailable_reason TEXT,
                    created_at REAL NOT NULL DEFAULT 0.0,
                    updated_at REAL NOT NULL DEFAULT 0.0
                );
                CREATE INDEX IF NOT EXISTS idx_owner_contact_requests_scope
                    ON owner_contact_requests(account_id, character_id, owner_id, status, created_at DESC);
                CREATE INDEX IF NOT EXISTS idx_owner_contact_requests_dedup
                    ON owner_contact_requests(account_id, character_id, owner_id, dedup_key);
                CREATE TABLE IF NOT EXISTS owner_contact_receipts(
                    id TEXT PRIMARY KEY,
                    request_id TEXT NOT NULL REFERENCES owner_contact_requests(id) ON DELETE CASCADE,
                    channel TEXT NOT NULL,
                    session_id TEXT NOT NULL DEFAULT '',
                    media_kind TEXT NOT NULL DEFAULT 'text',
                    external_message_id TEXT NOT NULL DEFAULT '',
                    provider_receipt TEXT NOT NULL DEFAULT '',
                    binding TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'pending',
                    reason TEXT NOT NULL DEFAULT '',
                    accepted_at REAL,
                    delivered_at REAL,
                    rechecked_at REAL,
                    created_at REAL NOT NULL DEFAULT 0.0,
                    updated_at REAL NOT NULL DEFAULT 0.0
                );
                CREATE INDEX IF NOT EXISTS idx_owner_contact_receipts_request
                    ON owner_contact_receipts(request_id, media_kind, created_at);
                CREATE INDEX IF NOT EXISTS idx_owner_contact_receipts_status
                    ON owner_contact_receipts(status, updated_at);
                """
            )

    @staticmethod
    def _decode_state(row: dict[str, Any]) -> OwnerContactState:
        raw_declined = _loads_dict(row.get("declined_channels_json"))
        declined: dict[str, DeclinedChannelRecord] = {}
        for ch, item in raw_declined.items():
            if isinstance(item, dict):
                try:
                    declined[str(ch)] = DeclinedChannelRecord.model_validate({"channel": str(ch)} | item)
                except Exception:
                    continue
        return OwnerContactState(
            account_id=str(row.get("account_id") or ""),
            character_id=str(row.get("character_id") or ""),
            owner_id=str(row.get("owner_id") or ""),
            unreplied_daily_shares=max(0, int(row.get("unreplied_daily_shares") or 0)),
            fresh_share_attempts_since_reply=max(0, int(row.get("fresh_share_attempts_since_reply") or 0)),
            daily_willingness=max(0.0, min(1.0, float(row.get("daily_willingness") if row.get("daily_willingness") is not None else 1.0))),
            last_daily_share_at=float(row["last_daily_share_at"]) if row.get("last_daily_share_at") is not None else None,
            last_owner_reply_at=float(row["last_owner_reply_at"]) if row.get("last_owner_reply_at") is not None else None,
            last_owner_reply_channel=str(row.get("last_owner_reply_channel") or ""),
            last_owner_reply_id=str(row.get("last_owner_reply_id") or ""),
            declined_channels=declined,
            updated_at=float(row.get("updated_at") or 0.0),
        )

    @staticmethod
    def _decode_commitment(row: dict[str, Any]) -> CommitmentRecord:
        media = [str(m) for m in _loads_list(row.get("required_media_json"), ["text"]) if m in get_args(ContactMediaKind)]
        return CommitmentRecord(
            id=str(row["id"]),
            account_id=str(row.get("account_id") or ""),
            character_id=str(row.get("character_id") or ""),
            owner_id=str(row.get("owner_id") or ""),
            title=str(row["title"]),
            summary=str(row.get("summary") or ""),
            origin_channel=str(row.get("origin_channel") or "chat"),
            origin_session_id=str(row.get("origin_session_id") or ""),
            origin_utterance_id=str(row.get("origin_utterance_id") or ""),
            goal_id=row.get("goal_id"),
            task_id=row.get("task_id"),
            dedup_key=row.get("dedup_key"),
            status=str(row.get("status") or "active"),  # type: ignore[arg-type]
            due_at=float(row["due_at"]) if row.get("due_at") is not None else None,
            expires_at=float(row["expires_at"]) if row.get("expires_at") is not None else None,
            next_followup_at=float(row["next_followup_at"]) if row.get("next_followup_at") is not None else None,
            followup_interval_seconds=float(row.get("followup_interval_seconds") or 3600.0),
            max_reminders=int(row.get("max_reminders") if row.get("max_reminders") is not None else 3),
            reminder_count=int(row.get("reminder_count") or 0),
            stop_condition=str(row.get("stop_condition") or "owner_confirmed"),
            confirmed_by_utterance_id=row.get("confirmed_by_utterance_id"),
            confirmed_channel=row.get("confirmed_channel"),
            confirmed_at=float(row["confirmed_at"]) if row.get("confirmed_at") is not None else None,
            cancelled_reason=row.get("cancelled_reason"),
            required_media=media or ["text"],  # type: ignore[arg-type]
            metadata=_loads_dict(row.get("metadata_json")),
            created_at=float(row.get("created_at") or 0.0),
            updated_at=float(row.get("updated_at") or 0.0),
        )

    @staticmethod
    def _decode_request(row: dict[str, Any]) -> ContactRequestRecord:
        origin_raw = _loads_dict(row.get("task_origin_json"))
        task_origin = TaskOriginScope.model_validate(origin_raw) if origin_raw else None
        media = [str(m) for m in _loads_list(row.get("required_media_json"), ["text"]) if m in get_args(ContactMediaKind)]
        return ContactRequestRecord(
            id=str(row["id"]),
            account_id=str(row.get("account_id") or ""),
            character_id=str(row.get("character_id") or ""),
            owner_id=str(row.get("owner_id") or ""),
            kind=str(row["kind"]),  # type: ignore[arg-type]
            share_source=str(row.get("share_source") or ""),  # type: ignore[arg-type]
            reason=str(row["reason"]),
            summary=str(row["summary"]),
            related_commitment_id=row.get("related_commitment_id"),
            related_goal_id=row.get("related_goal_id"),
            related_task_id=row.get("related_task_id"),
            task_origin=task_origin,
            target_channel=str(row.get("target_channel") or ""),
            target_session_id=str(row.get("target_session_id") or ""),
            routing_mode=str(row.get("routing_mode") or "preferred"),  # type: ignore[arg-type]
            required_media=media or ["text"],  # type: ignore[arg-type]
            dedup_key=str(row["dedup_key"]),
            valid_until=float(row["valid_until"]),
            expected_binding=str(row.get("expected_binding") or ""),
            expected_authority_epoch=str(row.get("expected_authority_epoch") or ""),
            status=str(row.get("status") or "planned"),  # type: ignore[arg-type]
            accepted_at=float(row["accepted_at"]) if row.get("accepted_at") is not None else None,
            delivered_at=float(row["delivered_at"]) if row.get("delivered_at") is not None else None,
            owner_replied_at=float(row["owner_replied_at"]) if row.get("owner_replied_at") is not None else None,
            owner_reply_utterance_id=row.get("owner_reply_utterance_id"),
            completed_at=float(row["completed_at"]) if row.get("completed_at") is not None else None,
            cancelled_at=float(row["cancelled_at"]) if row.get("cancelled_at") is not None else None,
            unavailable_reason=row.get("unavailable_reason"),
            created_at=float(row.get("created_at") or 0.0),
            updated_at=float(row.get("updated_at") or 0.0),
        )

    @staticmethod
    def _decode_receipt(row: dict[str, Any]) -> ContactReceiptRecord:
        return ContactReceiptRecord(
            id=str(row["id"]),
            request_id=str(row["request_id"]),
            channel=str(row["channel"]),
            session_id=str(row.get("session_id") or ""),
            media_kind=str(row.get("media_kind") or "text"),  # type: ignore[arg-type]
            external_message_id=str(row.get("external_message_id") or ""),
            provider_receipt=str(row.get("provider_receipt") or ""),
            binding=str(row.get("binding") or ""),
            status=str(row.get("status") or "pending"),  # type: ignore[arg-type]
            reason=str(row.get("reason") or ""),
            accepted_at=float(row["accepted_at"]) if row.get("accepted_at") is not None else None,
            delivered_at=float(row["delivered_at"]) if row.get("delivered_at") is not None else None,
            rechecked_at=float(row["rechecked_at"]) if row.get("rechecked_at") is not None else None,
            created_at=float(row.get("created_at") or 0.0),
            updated_at=float(row.get("updated_at") or 0.0),
        )

    def load_state(self, account_id: str, character_id: str, owner_id: str = "") -> OwnerContactState:
        key = self.scope_key(account_id, character_id, owner_id)
        row = self._one("SELECT * FROM owner_contact_state WHERE scope_key=?", (key,))
        if row is not None:
            return self._decode_state(row)
        return OwnerContactState(account_id=account_id, character_id=character_id, owner_id=owner_id, updated_at=0.0)

    def save_state(self, state: OwnerContactState, *, now: float | None = None) -> OwnerContactState:
        current = time.time() if now is None else float(now)
        updated = state.model_copy(update={"updated_at": current})
        key = self.scope_key(updated.account_id, updated.character_id, updated.owner_id)
        declined_payload = {ch: rec.model_dump(mode="json") for ch, rec in updated.declined_channels.items()}
        with self._tx(immediate=True) as db:
            db.execute(
                """
                INSERT OR REPLACE INTO owner_contact_state(
                    scope_key, account_id, character_id, owner_id,
                    unreplied_daily_shares, fresh_share_attempts_since_reply, daily_willingness,
                    last_daily_share_at, last_owner_reply_at, last_owner_reply_channel, last_owner_reply_id,
                    declined_channels_json, updated_at
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    key,
                    updated.account_id,
                    updated.character_id,
                    updated.owner_id,
                    updated.unreplied_daily_shares,
                    updated.fresh_share_attempts_since_reply,
                    updated.daily_willingness,
                    updated.last_daily_share_at,
                    updated.last_owner_reply_at,
                    updated.last_owner_reply_channel,
                    updated.last_owner_reply_id,
                    dump(declined_payload),
                    current,
                ),
            )
        return updated

    def create_commitment(
        self,
        data: CommitmentCreate | dict[str, Any],
        *,
        default_interval_seconds: float = 3600.0,
        default_max_reminders: int = 3,
        now: float | None = None,
    ) -> CommitmentRecord:
        payload = data if isinstance(data, CommitmentCreate) else CommitmentCreate.model_validate(data)
        current = time.time() if now is None else float(now)
        cid = payload.commitment_id or uuid4().hex
        interval = float(
            payload.followup_interval_seconds
            if payload.followup_interval_seconds is not None
            else default_interval_seconds
        )
        max_rem = int(payload.max_reminders if payload.max_reminders is not None else default_max_reminders)
        next_due = payload.due_at if payload.due_at is not None else current
        summary = (payload.summary or payload.title).strip()[:400]
        with self._tx(immediate=True) as db:
            if payload.dedup_key:
                placeholders = ",".join("?" for _ in _OPEN_COMMITMENT_STATUSES)
                existing = db.execute(
                    f"SELECT * FROM owner_commitments WHERE account_id=? AND character_id=? AND owner_id=? "
                    f"AND dedup_key=? AND status IN ({placeholders}) ORDER BY created_at DESC LIMIT 1",
                    (payload.account_id, payload.character_id, payload.owner_id, payload.dedup_key, *_OPEN_COMMITMENT_STATUSES),
                ).fetchone()
                if existing is not None:
                    return self._decode_commitment(dict(existing))
            db.execute(
                """
                INSERT INTO owner_commitments(
                    id, account_id, character_id, owner_id, title, summary,
                    origin_channel, origin_session_id, origin_utterance_id, goal_id, task_id, dedup_key,
                    status, due_at, expires_at, next_followup_at, followup_interval_seconds,
                    max_reminders, reminder_count, stop_condition, required_media_json, metadata_json,
                    created_at, updated_at
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    cid,
                    payload.account_id,
                    payload.character_id,
                    payload.owner_id,
                    payload.title,
                    summary,
                    payload.origin_channel,
                    payload.origin_session_id,
                    payload.origin_utterance_id,
                    payload.goal_id,
                    payload.task_id,
                    payload.dedup_key,
                    "active",
                    payload.due_at,
                    payload.expires_at,
                    next_due,
                    interval,
                    max_rem,
                    0,
                    payload.stop_condition,
                    dump(list(payload.required_media)),
                    dump(payload.metadata),
                    current,
                    current,
                ),
            )
            row = db.execute("SELECT * FROM owner_commitments WHERE id=?", (cid,)).fetchone()
            assert row is not None
            return self._decode_commitment(dict(row))

    def get_commitment(self, commitment_id: str) -> CommitmentRecord | None:
        row = self._one("SELECT * FROM owner_commitments WHERE id=?", (commitment_id,))
        return self._decode_commitment(row) if row is not None else None

    def list_commitments(
        self,
        *,
        account_id: str | None = None,
        character_id: str | None = None,
        owner_id: str | None = None,
        statuses: Sequence[CommitmentStatus] | None = None,
        limit: int = 50,
    ) -> list[CommitmentRecord]:
        clauses: list[str] = []
        args: list[Any] = []
        if account_id is not None:
            clauses.append("account_id=?")
            args.append(account_id)
        if character_id is not None:
            clauses.append("character_id=?")
            args.append(character_id)
        if owner_id is not None:
            clauses.append("owner_id=?")
            args.append(owner_id)
        if statuses:
            placeholders = ",".join("?" for _ in statuses)
            clauses.append(f"status IN ({placeholders})")
            args.extend(statuses)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = self._all(
            f"SELECT * FROM owner_commitments {where} ORDER BY COALESCE(next_followup_at, due_at, created_at) ASC, id ASC LIMIT ?",
            (*args, max(1, min(int(limit), 200))),
        )
        return [self._decode_commitment(row) for row in rows]

    def update_commitment(self, commitment_id: str, updates: dict[str, Any], *, now: float | None = None) -> CommitmentRecord:
        current = time.time() if now is None else float(now)
        allowed = {
            "status",
            "summary",
            "due_at",
            "expires_at",
            "next_followup_at",
            "followup_interval_seconds",
            "max_reminders",
            "reminder_count",
            "stop_condition",
            "confirmed_by_utterance_id",
            "confirmed_channel",
            "confirmed_at",
            "cancelled_reason",
            "metadata_json",
        }
        payload = {k: v for k, v in updates.items() if k in allowed}
        if "metadata" in updates and isinstance(updates["metadata"], dict):
            payload["metadata_json"] = dump(updates["metadata"])
        payload["updated_at"] = current
        sets = ", ".join(f"{col}=?" for col in payload)
        with self._tx(immediate=True) as db:
            res = db.execute(f"UPDATE owner_commitments SET {sets} WHERE id=?", (*payload.values(), commitment_id))
            if not res.rowcount:
                raise LookupError(f"找不到约定: {commitment_id}")
            row = db.execute("SELECT * FROM owner_commitments WHERE id=?", (commitment_id,)).fetchone()
            assert row is not None
            return self._decode_commitment(dict(row))

    def hold_missed_followup(self, commitment: CommitmentRecord, *, now: float) -> bool:
        """Pause only the exact still-current reminder considered by the scheduler."""
        metadata = commitment.metadata | {"followup_reassessment": "提醒时间已错过超过一天，需重新确定安排"}
        with self._tx(immediate=True) as db:
            changed = db.execute(
                "UPDATE owner_commitments SET status='paused',metadata_json=?,updated_at=? WHERE id=? "
                "AND status=? AND updated_at=? AND expires_at IS NULL AND next_followup_at=?",
                (dump(metadata), now, commitment.id, commitment.status, commitment.updated_at, commitment.next_followup_at),
            )
            return bool(changed.rowcount)

    def create_request(self, data: ContactRequestCreate, *, now: float | None = None) -> ContactRequestRecord:
        current = time.time() if now is None else float(now)
        req_id = data.request_id or uuid4().hex
        with self._tx(immediate=True) as db:
            placeholders = ",".join("?" for _ in _ACTIVE_REQUEST_STATUSES)
            existing = db.execute(
                f"SELECT * FROM owner_contact_requests WHERE account_id=? AND character_id=? AND owner_id=? "
                f"AND dedup_key=? AND status IN ({placeholders}) ORDER BY created_at DESC LIMIT 1",
                (data.account_id, data.character_id, data.owner_id, data.dedup_key, *_ACTIVE_REQUEST_STATUSES),
            ).fetchone()
            if existing is not None:
                return self._decode_request(dict(existing))
            db.execute(
                """
                INSERT INTO owner_contact_requests(
                    id, account_id, character_id, owner_id, kind, share_source, reason, summary,
                    related_commitment_id, related_goal_id, related_task_id, task_origin_json,
                    target_channel, target_session_id, routing_mode, required_media_json,
                    dedup_key, valid_until, expected_binding, expected_authority_epoch,
                    status, created_at, updated_at
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    req_id,
                    data.account_id,
                    data.character_id,
                    data.owner_id,
                    data.kind,
                    data.share_source,
                    data.reason,
                    data.summary,
                    data.related_commitment_id,
                    data.related_goal_id,
                    data.related_task_id,
                    data.task_origin.model_dump_json() if data.task_origin is not None else None,
                    data.target_channel,
                    data.target_session_id,
                    data.routing_mode,
                    dump(list(data.required_media)),
                    data.dedup_key,
                    data.valid_until,
                    data.expected_binding,
                    data.expected_authority_epoch,
                    "planned",
                    current,
                    current,
                ),
            )
            row = db.execute("SELECT * FROM owner_contact_requests WHERE id=?", (req_id,)).fetchone()
            assert row is not None
            return self._decode_request(dict(row))

    def get_request(self, request_id: str) -> ContactRequestRecord | None:
        row = self._one("SELECT * FROM owner_contact_requests WHERE id=?", (request_id,))
        return self._decode_request(row) if row is not None else None

    def list_requests(
        self,
        *,
        account_id: str | None = None,
        character_id: str | None = None,
        owner_id: str | None = None,
        kind: str | None = None,
        statuses: Sequence[ContactRequestStatus] | None = None,
        related_commitment_id: str | None = None,
        limit: int = 50,
    ) -> list[ContactRequestRecord]:
        clauses: list[str] = []
        args: list[Any] = []
        if account_id is not None:
            clauses.append("account_id=?")
            args.append(account_id)
        if character_id is not None:
            clauses.append("character_id=?")
            args.append(character_id)
        if owner_id is not None:
            clauses.append("owner_id=?")
            args.append(owner_id)
        if kind is not None:
            clauses.append("kind=?")
            args.append(kind)
        if related_commitment_id is not None:
            clauses.append("related_commitment_id=?")
            args.append(related_commitment_id)
        if statuses:
            placeholders = ",".join("?" for _ in statuses)
            clauses.append(f"status IN ({placeholders})")
            args.extend(statuses)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = self._all(
            f"SELECT * FROM owner_contact_requests {where} ORDER BY created_at DESC, rowid DESC LIMIT ?",
            (*args, max(1, min(int(limit), 200))),
        )
        return [self._decode_request(row) for row in rows]

    def update_request(self, request_id: str, updates: dict[str, Any], *, now: float | None = None) -> ContactRequestRecord:
        current = time.time() if now is None else float(now)
        allowed = {
            "target_channel",
            "target_session_id",
            "routing_mode",
            "expected_binding",
            "expected_authority_epoch",
            "status",
            "accepted_at",
            "delivered_at",
            "owner_replied_at",
            "owner_reply_utterance_id",
            "completed_at",
            "cancelled_at",
            "unavailable_reason",
        }
        payload = {k: v for k, v in updates.items() if k in allowed}
        payload["updated_at"] = current
        sets = ", ".join(f"{col}=?" for col in payload)
        with self._tx(immediate=True) as db:
            res = db.execute(f"UPDATE owner_contact_requests SET {sets} WHERE id=?", (*payload.values(), request_id))
            if not res.rowcount:
                raise LookupError(f"找不到联系请求: {request_id}")
            row = db.execute("SELECT * FROM owner_contact_requests WHERE id=?", (request_id,)).fetchone()
            assert row is not None
            return self._decode_request(dict(row))

    def mark_requests_replied(
        self,
        *,
        account_id: str,
        character_id: str,
        owner_id: str,
        utterance_id: str,
        at: float,
    ) -> int:
        with self._tx(immediate=True) as db:
            res = db.execute(
                """
                UPDATE owner_contact_requests
                SET owner_replied_at=?, owner_reply_utterance_id=?,
                    status=CASE WHEN status IN ('accepted','delivered','dispatched') THEN 'owner_replied' ELSE status END,
                    updated_at=?
                WHERE account_id=? AND character_id=? AND owner_id=?
                  AND owner_replied_at IS NULL
                  AND created_at <= ?
                  AND status IN ('accepted','delivered','dispatched')
                """,
                (at, utterance_id, at, account_id, character_id, owner_id, at),
            )
            return int(res.rowcount or 0)

    def count_sent_today(
        self,
        *,
        account_id: str,
        character_id: str,
        owner_id: str,
        start_at: float,
        next_at: float,
        kinds: Sequence[str] | None = None,
    ) -> int:
        clauses = [
            "account_id=?",
            "character_id=?",
            "owner_id=?",
            "status IN ('accepted','delivered','owner_replied','completed','uncertain')",
            "created_at>=?",
            "created_at<?",
        ]
        args: list[Any] = [account_id, character_id, owner_id, start_at, next_at]
        if kinds:
            placeholders = ",".join("?" for _ in kinds)
            clauses.append(f"kind IN ({placeholders})")
            args.extend(kinds)
        row = self._one(f"SELECT COUNT(*) AS n FROM owner_contact_requests WHERE {' AND '.join(clauses)}", args)
        return int(row["n"]) if row else 0

    def add_receipt(
        self,
        *,
        request_id: str,
        channel: str,
        session_id: str,
        media_kind: str = "text",
        external_message_id: str = "",
        provider_receipt: str = "",
        binding: str = "",
        status: ContactReceiptStatus = "pending",
        reason: str = "",
        accepted_at: float | None = None,
        delivered_at: float | None = None,
        now: float | None = None,
        receipt_id: str | None = None,
    ) -> ContactReceiptRecord:
        current = time.time() if now is None else float(now)
        rid = receipt_id or uuid4().hex
        with self._tx(immediate=True) as db:
            db.execute(
                """
                INSERT INTO owner_contact_receipts(
                    id, request_id, channel, session_id, media_kind, external_message_id,
                    provider_receipt, binding, status, reason, accepted_at, delivered_at,
                    rechecked_at, created_at, updated_at
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    rid,
                    request_id,
                    channel,
                    session_id,
                    media_kind,
                    external_message_id,
                    provider_receipt,
                    binding,
                    status,
                    reason,
                    accepted_at,
                    delivered_at,
                    None,
                    current,
                    current,
                ),
            )
            row = db.execute("SELECT * FROM owner_contact_receipts WHERE id=?", (rid,)).fetchone()
            assert row is not None
            return self._decode_receipt(dict(row))

    def update_receipt(self, receipt_id: str, updates: dict[str, Any], *, now: float | None = None) -> ContactReceiptRecord:
        current = time.time() if now is None else float(now)
        allowed = {
            "external_message_id",
            "provider_receipt",
            "status",
            "reason",
            "accepted_at",
            "delivered_at",
            "rechecked_at",
        }
        payload = {k: v for k, v in updates.items() if k in allowed}
        payload["updated_at"] = current
        sets = ", ".join(f"{col}=?" for col in payload)
        with self._tx(immediate=True) as db:
            res = db.execute(f"UPDATE owner_contact_receipts SET {sets} WHERE id=?", (*payload.values(), receipt_id))
            if not res.rowcount:
                raise LookupError(f"找不到消息回执: {receipt_id}")
            row = db.execute("SELECT * FROM owner_contact_receipts WHERE id=?", (receipt_id,)).fetchone()
            assert row is not None
            return self._decode_receipt(dict(row))

    def list_receipts(
        self,
        *,
        request_id: str | None = None,
        statuses: Sequence[ContactReceiptStatus] | None = None,
        channel: str | None = None,
        limit: int = 100,
    ) -> list[ContactReceiptRecord]:
        clauses: list[str] = []
        args: list[Any] = []
        if request_id is not None:
            clauses.append("request_id=?")
            args.append(request_id)
        if channel is not None:
            clauses.append("channel=?")
            args.append(channel)
        if statuses:
            placeholders = ",".join("?" for _ in statuses)
            clauses.append(f"status IN ({placeholders})")
            args.extend(statuses)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = self._all(
            f"SELECT * FROM owner_contact_receipts {where} ORDER BY created_at ASC, rowid ASC LIMIT ?",
            (*args, max(1, min(int(limit), 500))),
        )
        return [self._decode_receipt(row) for row in rows]
