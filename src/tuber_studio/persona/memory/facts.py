"""Validity and evidence for saved memories. Only authoritative episodes contain the original text."""

from __future__ import annotations

import json
import math
import time
from functools import wraps

from ...core.models import content_hash
from .sources import has_table, memory_transaction

SOURCE_KIND = {
    "owner_chat_turn": "号主原话",
    "live_spoken_episode": "已播台词",
    "public_comment_receipt": "已送达评论",
    "published_dynamic": "已发布动态",
    "watched_video": "观看记录",
    "game_milestone": "游戏事件",
}
MANUAL = frozenset({"manual", "owner_correction"})


def atomic(method):
    @wraps(method)
    def write(self, *args, **kwargs):
        with self.store._lock, memory_transaction(self.store.db):
            return method(self, *args, **kwargs)
    return write


def edit_fields(store, existing, fields, updates, params):
    start, end = (fields.get(k, existing.get(k)) for k in ("valid_from", "valid_until"))
    if (any(v is not None and not math.isfinite(v) for v in (start, end))
            or (start is not None and end is not None and end <= start)):
        raise ValueError("有效期结束时间必须晚于开始时间")
    for key in ("valid_from", "valid_until", "pinned"):
        if key in fields and (key != "pinned" or fields[key] is not None):
            updates.append(key + "=?")
            params.append(fields[key])
    if fields.get("active"):
        updates.append("retirement=NULL")
    if existing["source"] == "dreaming" and fields.get("content") and fields.get("owner_edit"):
        updates.append("source='owner_correction'")
    if (fields.get("scope") == "public" and existing["scope"] != "public"
            and store.one("SELECT 1 FROM saved_evidence WHERE memory_id=?", (existing["id"],))):
        raise ValueError("不能扩大派生记忆受众，请单独保存获准公开的内容")


def _bind_verified_accounts(store):
    """Recover only evidence still attributable to an authoritative source."""
    from .episodic_sources import iter_verified_episodic_records

    db = store.db
    pending = db.execute("""SELECT e.kind,e.source_key,m.character_id,e.memory_id,e.revision
        FROM saved_evidence e JOIN memories m ON m.id=e.memory_id
        WHERE e.account_id='' AND e.kind IN
        ('owner_chat_turn','published_dynamic','watched_video','public_comment_receipt')""").fetchall()
    if not pending:
        return
    matches = {(kind, key, character): set() for kind, key, character, _, _ in pending}
    for rec in iter_verified_episodic_records(store, source_kinds={key[0] for key in matches}):
        key = rec["source_kind"], rec["source_key"], rec["character_id"]
        if key in matches and rec.get("account_id"):
            matches[key].add(str(rec["account_id"]))
    for kind, key, character, identity, revision in pending:
        options = matches[kind, key, character]
        if len(options) == 1:
            db.execute("""UPDATE saved_evidence SET account_id=? WHERE memory_id=? AND kind=?
                AND source_key=? AND revision=? AND account_id=''""",
                       (next(iter(options)), identity, kind, key, revision))


def install(store):
    db = store.db
    with memory_transaction(db):
        existing = {r[1] for r in db.execute("PRAGMA table_info(memories)")}
        for column in ("valid_from REAL", "valid_until REAL", "pinned INTEGER NOT NULL DEFAULT 0",
                       "retirement TEXT", "last_recalled_at REAL"):
            if column.split()[0] not in existing:
                db.execute(f"ALTER TABLE memories ADD COLUMN {column}")
        db.execute("""CREATE TABLE IF NOT EXISTS saved_evidence(
            memory_id TEXT NOT NULL, kind TEXT NOT NULL, source_key TEXT NOT NULL,
            revision TEXT NOT NULL, observed REAL NOT NULL, recorded REAL NOT NULL,
            category TEXT NOT NULL, operation TEXT NOT NULL, span INTEGER NOT NULL,
            PRIMARY KEY(memory_id,kind,source_key,revision))""")
        if "account_id" not in {col[1] for col in db.execute("PRAGMA table_info(saved_evidence)")}:
            db.execute("ALTER TABLE saved_evidence ADD COLUMN account_id TEXT NOT NULL DEFAULT ''")
        _bind_verified_accounts(store)
        db.execute("""CREATE TABLE IF NOT EXISTS saved_revisions(
            seq INTEGER PRIMARY KEY, memory_id TEXT NOT NULL, recorded REAL NOT NULL,
            valid_from REAL, valid_until REAL, operation TEXT NOT NULL, previous_id TEXT)""")
        db.execute("CREATE INDEX IF NOT EXISTS saved_revisions_by_item ON saved_revisions(memory_id,seq)")
        db.execute("CREATE INDEX IF NOT EXISTS saved_evidence_source ON saved_evidence(kind,source_key)")
        db.execute("""CREATE TRIGGER IF NOT EXISTS saved_evidence_cleanup AFTER DELETE ON memories BEGIN
            DELETE FROM saved_evidence WHERE memory_id=OLD.id;
            DELETE FROM saved_revisions WHERE memory_id=OLD.id;
            UPDATE saved_revisions SET previous_id=NULL WHERE previous_id=OLD.id;
        END""")
        db.execute("""CREATE TABLE IF NOT EXISTS dreaming_admission(
            scope TEXT NOT NULL, character_id TEXT NOT NULL, kind TEXT NOT NULL, source_key TEXT NOT NULL,
            PRIMARY KEY(scope,character_id,kind,source_key))""")


def history(db, identity, operation, previous_id=None):
    db.execute("""INSERT INTO saved_revisions(memory_id,recorded,valid_from,valid_until,operation,previous_id)
        SELECT id,?,valid_from,valid_until,?,? FROM memories WHERE id=?""",
               (time.time(), operation, previous_id, identity))


def withdraw(db, kind, key):
    if has_table(db, "saved_evidence"):
        db.execute("""UPDATE memories SET active=0,retirement='unavailable',updated_at=? WHERE id IN
            (SELECT memory_id FROM saved_evidence WHERE kind=? AND source_key=?)""", (time.time(), kind, key))


def foreign_ids(store, account_id):
    """Scope synthesized facts by every contributing account, including after original expiry."""
    return {row[0] for row in store.db.execute(
        "SELECT DISTINCT memory_id FROM saved_evidence WHERE (account_id<>'' AND account_id<>?) "
        "OR (account_id='' AND kind IN ('watched_video','published_dynamic','public_comment_receipt'))",
        (str(account_id or ""),),
    )}


def attach(db, identity, episode, category, operation, previous_id=None):
    """One edge per independent source version. Repeated summaries add no evidence."""
    if db.execute("INSERT OR IGNORE INTO saved_evidence VALUES(?,?,?,?,?,?,?,?,?,?)",
                  (identity, episode["source_kind"], episode["source_key"], content_hash(episode),
                   episode["occurred_at"], time.time(), category, operation, len(episode["text"]),
                   episode.get("account_id") or "")).rowcount:
        history(db, identity, operation, previous_id)


def unavailable(store):
    db = store.db
    if not has_table(db, "saved_evidence"):
        return set()
    now = time.time()
    excluded = {r[0] for r in db.execute(
        "SELECT id FROM memories WHERE valid_from>? OR valid_until<=? OR retirement='unavailable'", (now, now))}
    checks = []
    if has_table(db, "memory_episodic_tombstones"):
        checks.append("EXISTS (SELECT 1 FROM memory_episodic_tombstones t "
                      "WHERE t.source_kind=e.kind AND t.source_key=e.source_key)")
    if has_table(db, "operator_chat_cleared_requests"):
        checks.append("(e.kind='owner_chat_turn' AND EXISTS (SELECT 1 FROM operator_chat_cleared_requests r "
                      "WHERE r.request_id=e.source_key))")
    if has_table(db, "memory_source_tombstones"):
        checks.append("(e.kind='owner_chat_turn' AND EXISTS (SELECT 1 FROM memory_source_tombstones t "
                      "WHERE t.character=m.character_id AND t.source_key='turn:'||e.source_key))")
    if checks:
        sql = ("SELECT DISTINCT e.memory_id FROM saved_evidence e JOIN memories m ON m.id=e.memory_id WHERE "
               + " OR ".join(checks))
        excluded.update(r[0] for r in db.execute(sql))
    return excluded


def summary(item, sources):
    if item["source"] in MANUAL:
        return "号主更正" if item["source"] == "owner_correction" else "号主保存"
    if not sources:
        return "缺少可核实的原始依据"
    kinds = list(dict.fromkeys(row["basis"] for row in sources))
    if any(row["category"] == "joke" for row in sources):
        return "共同梗，仅说明说过或玩过"
    return "根据" + "、".join(kinds) + "整理，细节需回查"


def describe(store, items, *, owner=False):
    """Bulk lookup; prompt projections never include private event keys or editor history."""
    if not items:
        return []
    ids = json.dumps([i["id"] for i in items])
    sources, changes = {}, {}
    hidden = unavailable(store)
    for row in store.all("SELECT * FROM saved_evidence WHERE memory_id IN (SELECT value FROM json_each(?)) "
                         "ORDER BY recorded,rowid", (ids,)):
        sources.setdefault(row["memory_id"], []).append(
            row | {"basis": SOURCE_KIND.get(row["kind"], "来源未确认")})
    if owner:
        for row in store.all("SELECT * FROM saved_revisions WHERE memory_id IN (SELECT value FROM json_each(?)) "
                             "ORDER BY seq", (ids,)):
            changes.setdefault(row["memory_id"], []).append(row)
    result = []
    now = time.time()
    for item in items:
        identity = item["id"]
        rows = sources.get(identity, [])
        reason = item.get("retirement") or ("" if item["active"] else "disabled")
        if item.get("valid_until") is not None and item["valid_until"] <= now:
            reason = "expired"
        elif item.get("valid_from") is not None and item["valid_from"] > now:
            reason = "future"
        elif identity in hidden or item.get("quarantined"):
            reason = "unavailable"
        if reason == "unavailable":
            rows = []
        entry = {"basis": summary(item, rows)}
        if owner:
            entry.update(evidence=rows, revisions=changes.get(identity, []), retirement=reason,
                         last_confirmed=max((r["observed"] for r in rows), default=None))
        result.append(item | entry)
    return result


def retire_for_room(store, scope, character_id, limit):
    """Only evict independently retrievable, unpinned, non-commitment automatic items."""
    row = store.one("""SELECT m.id FROM memories m WHERE m.scope=? AND m.character_id=? AND m.active=1
        AND m.source='dreaming' AND m.pinned=0 AND m.valid_until IS NULL AND m.valid_from IS NULL
        AND EXISTS (SELECT 1 FROM saved_evidence e WHERE e.memory_id=m.id)
        AND NOT EXISTS (SELECT 1 FROM saved_evidence e WHERE e.memory_id=m.id AND e.category NOT IN ('joke','impression'))
        ORDER BY COALESCE(m.last_recalled_at,m.updated_at),m.id LIMIT 1""", (scope, character_id))
    if not row:
        return False
    store.db.execute("UPDATE memories SET active=0,retirement='capacity',updated_at=? WHERE id=?",
                     (time.time(), row["id"]))
    history(store.db, row["id"], "capacity")
    # Keep a reversible retirement window bounded by the existing per-character capacity.
    # User-disabled, pinned, corrected and superseded memories are not eviction candidates.
    store.db.execute("""DELETE FROM memories WHERE id IN (
        SELECT m.id FROM memories m WHERE m.scope=? AND m.character_id=? AND m.active=0
        AND m.source='dreaming' AND m.retirement='capacity' AND m.pinned=0
        AND NOT EXISTS (SELECT 1 FROM saved_revisions r WHERE r.previous_id=m.id)
        ORDER BY m.updated_at DESC,m.rowid DESC LIMIT -1 OFFSET ?)""", (scope, character_id, limit))
    return True
