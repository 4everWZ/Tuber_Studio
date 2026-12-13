"""Manual-approval follow drafts store and single-attempt publication."""

from __future__ import annotations

import json
import time
import uuid
from typing import Any

from ...core.errors import PublishUncertain
from ...core.store import dump


def ensure_follow_drafts_schema(store: Any) -> None:
    store.db.executescript(
        """
        CREATE TABLE IF NOT EXISTS follow_drafts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            account_id TEXT NOT NULL,
            character_id TEXT NOT NULL DEFAULT '',
            target_uid TEXT NOT NULL,
            target_name TEXT NOT NULL DEFAULT '',
            reason TEXT NOT NULL DEFAULT '',
            source_ref TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'pending_review',
            write_token TEXT,
            receipt TEXT,
            error TEXT,
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_follow_drafts_acct_status
        ON follow_drafts (account_id, status, updated_at DESC, id DESC);
        """
    )


def _decode_row(row: Any) -> dict[str, Any] | None:
    if not row:
        return None
    receipt_raw = row["receipt"]
    receipt = None
    if isinstance(receipt_raw, str) and receipt_raw:
        try:
            receipt = json.loads(receipt_raw)
        except ValueError:
            receipt = receipt_raw
    elif isinstance(receipt_raw, dict):
        receipt = receipt_raw
    return {
        "id": int(row["id"]),
        "account_id": str(row["account_id"]),
        "character_id": str(row["character_id"] or ""),
        "target_uid": str(row["target_uid"]),
        "target_name": str(row["target_name"] or ""),
        "reason": str(row["reason"] or ""),
        "source_ref": str(row["source_ref"] or ""),
        "status": str(row["status"]),
        "write_token": row["write_token"],
        "receipt": receipt,
        "error": row["error"],
        "created_at": float(row["created_at"]),
        "updated_at": float(row["updated_at"]),
    }


def get_follow_draft(store: Any, draft_id: int | str) -> dict[str, Any] | None:
    ensure_follow_drafts_schema(store)
    try:
        numeric_id = int(draft_id)
    except (TypeError, ValueError):
        return None
    row = store.one("SELECT * FROM follow_drafts WHERE id=?", (numeric_id,))
    return _decode_row(row)


def list_follow_drafts(
    store: Any,
    *,
    account_id: str | None = None,
    status: str | None = None,
    limit: int = 50,
) -> list[dict[str, Any]]:
    ensure_follow_drafts_schema(store)
    clauses = []
    params: list[Any] = []
    if account_id:
        clauses.append("account_id=?")
        params.append(str(account_id))
    if status:
        clauses.append("status=?")
        params.append(str(status))
    where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    params.append(max(1, min(int(limit), 200)))
    rows = store.all(
        f"SELECT * FROM follow_drafts {where} ORDER BY created_at DESC, id DESC LIMIT ?",
        tuple(params),
    )
    return [_decode_row(row) for row in rows if row]


def create_follow_draft(
    store: Any,
    *,
    account_id: str,
    character_id: str = "",
    target_uid: str | int,
    target_name: str = "",
    reason: str = "",
    source_ref: str = "",
) -> dict[str, Any]:
    ensure_follow_drafts_schema(store)
    acc = str(account_id or "").strip()
    uid = str(target_uid or "").strip()
    if not acc:
        raise ValueError("创建关注草稿需要当前登录账号")
    if not uid.isdigit() or int(uid) <= 0:
        raise ValueError("关注目标 UID 无效")
    if acc == uid:
        raise ValueError("不能创建关注自己的草稿")
    clean_name = str(target_name or "").strip()[:100]
    clean_reason = str(reason or "").strip()[:500]
    clean_ref = str(source_ref or "").strip()[:200]
    if not clean_reason:
        raise ValueError("关注建议草稿需要说明原因")
    now = time.time()

    existing = store.one(
        "SELECT * FROM follow_drafts WHERE account_id=? AND target_uid=? "
        "AND status IN ('pending_review','publishing','publish_uncertain','published') "
        "ORDER BY id DESC LIMIT 1",
        (acc, uid),
    )
    if existing:
        decoded = _decode_row(existing)
        if decoded is not None:
            decoded["deduplicated"] = True
            return decoded

    with store.db:
        cursor = store.db.execute(
            "INSERT INTO follow_drafts("
            "account_id, character_id, target_uid, target_name, reason, source_ref, "
            "status, created_at, updated_at"
            ") VALUES(?,?,?,?,?,?,?,?,?)",
            (acc, str(character_id or ""), uid, clean_name, clean_reason, clean_ref, "pending_review", now, now),
        )
        draft_id = int(cursor.lastrowid)
    created = get_follow_draft(store, draft_id)
    assert created is not None
    created["deduplicated"] = False
    return created


async def approve_follow_draft(
    store: Any,
    draft_id: int | str,
    *,
    account_id: str | None = None,
    adapter: Any,
    operations: Any = None,
    social_graph: Any = None,
) -> dict[str, Any]:
    ensure_follow_drafts_schema(store)
    row = get_follow_draft(store, draft_id)
    if not row:
        raise ValueError("关注草稿不存在")
    if account_id is not None and str(account_id) != row["account_id"]:
        raise ValueError("关注草稿不属于当前账号")
    if row["status"] == "published":
        return row
    if row["status"] != "pending_review":
        raise ValueError(f"当前关注草稿状态为 {row['status']}，不可重复批准")
    if adapter is None or not hasattr(adapter, "follow_user"):
        raise ValueError("当前平台适配器不支持关注操作")

    intent_key = f"follow:{row['id']}:{row['target_uid']}"
    binding = {"account_id": row["account_id"], "target_uid": row["target_uid"], "draft_id": row["id"]}
    reserved_token: str | None = None
    try:
        def before_send() -> None:
            nonlocal reserved_token
            if reserved_token is not None:
                raise ValueError("同一关注草稿不能二次进入提交边界")
            if operations is not None and hasattr(operations, "reserve"):
                current_char = store.character() if hasattr(store, "character") else None
                character = current_char or {"id": row["character_id"] or "operator", "version": 1}
                reserved_token = operations.reserve(
                    row["account_id"],
                    character,
                    intent_key,
                    "follow_users",
                    automatic=False,
                    binding=binding,
                )
            else:
                reserved_token = f"follow-{row['id']}-{uuid.uuid4().hex[:12]}"
            now = time.time()
            with store.db:
                store.db.execute(
                    "UPDATE follow_drafts SET status='publishing', write_token=?, updated_at=? WHERE id=?",
                    (reserved_token, now, row["id"]),
                )

        receipt = await adapter.follow_user(row["target_uid"], before_send=before_send)
    except PublishUncertain as error:
        if operations is not None and hasattr(operations, "finish") and reserved_token:
            operations.finish(reserved_token, "uncertain", error=str(error))
        with store.db:
            store.db.execute(
                "UPDATE follow_drafts SET status='publish_uncertain', write_token=?, error=?, updated_at=? WHERE id=?",
                (reserved_token, str(error), time.time(), row["id"]),
            )
        raise
    except Exception as error:
        if operations is not None and hasattr(operations, "finish") and reserved_token:
            operations.finish(reserved_token, "rejected", error=str(error))
        with store.db:
            store.db.execute(
                "UPDATE follow_drafts SET status='rejected_by_platform', write_token=?, error=?, updated_at=? WHERE id=?",
                (reserved_token, str(error), time.time(), row["id"]),
            )
        raise

    if operations is not None and hasattr(operations, "finish") and reserved_token:
        operations.finish(reserved_token, "published", receipt=receipt)
    with store.db:
        store.db.execute(
            "UPDATE follow_drafts SET status='published', write_token=?, receipt=?, error=NULL, updated_at=? WHERE id=?",
            (reserved_token, dump(receipt), time.time(), row["id"]),
        )
    if social_graph is not None and hasattr(social_graph, "upsert_relations"):
        try:
            social_graph.upsert_relations(
                row["account_id"],
                [{"uid": row["target_uid"], "name": row["target_name"], "following": True}],
            )
        except Exception:
            pass
    updated = get_follow_draft(store, row["id"])
    assert updated is not None
    return updated


def reject_follow_draft(
    store: Any,
    draft_id: int | str,
    *,
    account_id: str | None = None,
    reason: str = "",
) -> dict[str, Any]:
    ensure_follow_drafts_schema(store)
    row = get_follow_draft(store, draft_id)
    if not row:
        raise ValueError("关注草稿不存在")
    if account_id is not None and str(account_id) != row["account_id"]:
        raise ValueError("关注草稿不属于当前账号")
    if row["status"] in ("published", "publish_uncertain", "publishing"):
        raise ValueError(f"当前关注草稿状态为 {row['status']}，不可拒绝")
    clean_reason = str(reason or "").strip()[:300] or None
    with store.db:
        store.db.execute(
            "UPDATE follow_drafts SET status='rejected', error=?, updated_at=? WHERE id=?",
            (clean_reason, time.time(), row["id"]),
        )
    updated = get_follow_draft(store, row["id"])
    assert updated is not None
    return updated
