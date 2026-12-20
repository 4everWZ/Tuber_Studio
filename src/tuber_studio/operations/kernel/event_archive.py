"""Reversible, bounded cold storage for settled comment-visit payloads."""

import hashlib
import json
import sqlite3

from ...core.history_storage import MAX_BLOCK_BYTES, pack, unpack
from ...core.plugins import PluginMeta

_COLD = "browsing_event_archive"
_SKIPS = "browsing_event_archive_skips"
_MARKER = "_cold_event_payload"
_MIN_GAIN_BYTES = 128

# The scalar range is intentionally indexed and cheap to count. Candidates not
# suitable for compression are screened once by process(), without loading the
# complete history every time storage status is requested.
_CANDIDATES = f"""
    FROM browsing_events AS e
    WHERE e.kind='comment_visit' AND e.status='archived'
      AND e.timestamp>0 AND e.timestamp<=? AND e.created_at<=?
      AND NOT EXISTS(SELECT 1 FROM {_COLD} a WHERE a.event_id=e.id)
      AND NOT EXISTS(SELECT 1 FROM {_SKIPS} s WHERE s.event_id=e.id)
"""


def _table_exists(db, table):
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone() is not None


def _unique_json(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("历史事件 JSON 有重复字段")
        value[key] = item
    return value


def _reject_constant(_value):
    raise ValueError("历史事件 JSON 含非标准数值")


def _project_payload(payload):
    # Keep every other top-level field, including unknown legacy metadata, actor
    # identity, scope, parent/floor IDs, and all fields used in SQL JSON predicates.
    # The original text and repeated full thread snapshot stay in the cold value.
    return {key: value for key, value in payload.items() if key not in {"items", "source_text"}} | {_MARKER: True}


def _encode_projection(payload):
    return json.dumps(_project_payload(payload), ensure_ascii=False, separators=(",", ":"))


def _read_original(packed, original_bytes, digest):
    raw = unpack(packed)
    if len(raw) != original_bytes or hashlib.sha256(raw).digest() != digest:
        raise ValueError("冷存事件原始载荷校验失败")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as error:
        raise ValueError("冷存事件原始载荷编码无效") from error


def _archivable(row):
    raw_text = row["payload"]
    if not isinstance(raw_text, str):
        return None
    try:
        raw = raw_text.encode("utf-8")
        if len(raw) > MAX_BLOCK_BYTES:
            return None
        payload = json.loads(raw_text, object_pairs_hook=_unique_json, parse_constant=_reject_constant)
        error_text = row["error"]
        error = json.loads(error_text) if isinstance(error_text, str) and error_text.lstrip().startswith("{") else None
    except (TypeError, ValueError, UnicodeError, RecursionError):
        return None
    if (not isinstance(payload, dict) or _MARKER in payload or payload.get("review_session_id") is not None
            or not isinstance(payload.get("items"), list) or not payload["items"]
            or isinstance(error, dict) and error.get("generation_continuation_id")):
        return None
    try:
        hot_text = _encode_projection(payload)
        compressed = pack(raw)
        hot_bytes = len(hot_text.encode("utf-8"))
    except (ValueError, UnicodeError, RecursionError):
        return None
    # The WITHOUT ROWID cold table stores one more copy of the event key and a
    # digest. Allow space for these and the SQLite record overhead before deciding.
    overhead = len(row["id"].encode("utf-8")) + 64
    if len(raw) - len(compressed) - hot_bytes - overhead < _MIN_GAIN_BYTES:
        return None
    return hot_text, compressed, len(raw), hashlib.sha256(raw).digest()


def _materialize(row):
    row = dict(row)
    packed = row.pop("_archive_packed", None)
    raw_bytes = row.pop("_archive_raw_bytes", None)
    digest = row.pop("_archive_digest", None)
    if packed is not None:
        raw = _read_original(packed, raw_bytes, digest)
        if json.loads(row["payload"]) != _project_payload(json.loads(raw)):
            raise ValueError("冷存事件原始载荷与热记录不一致")
        row["payload"] = raw
    elif row["kind"] == "comment_visit" and row["status"] == "archived" and isinstance(row["payload"], str):
        if _MARKER in row["payload"]:
            payload = json.loads(row["payload"])
            if isinstance(payload, dict) and payload.get(_MARKER) is True:
                raise ValueError("冷存事件原始载荷缺失")
    return row


# Notifications belong to their account until a role takes ownership. A
# canonical response key also binds the role on older rows without a payload ID.
EVENT_SCOPE = """
    e.account_id=? AND json_valid(e.payload) AND
    (json_extract(e.payload, '$.character_id') IS NULL OR json_extract(e.payload, '$.character_id')=?)
    AND (e.kind<>'comment_visit' OR json_extract(e.payload, '$.character_id') IS NOT NULL)
    AND CASE WHEN json_valid(e.source_key) THEN
        COALESCE(json_extract(e.source_key,'$[3]')=?,1) ELSE 1 END
"""


def _scoped_rows(store, account, character, limit, *, event_id=None):
    """Apply account and role visibility before selecting or unpacking payloads."""
    if not account or not character:
        return []
    with store._lock:
        fields, join = "", ""
        if _table_exists(store.db, _COLD):
            fields = ",a.packed AS _archive_packed,a.original_bytes AS _archive_raw_bytes,a.digest AS _archive_digest"
            join = f" LEFT JOIN {_COLD} a ON e.id=a.event_id"
        predicate = "AND e.id=?" if event_id is not None else ""
        args = (event_id,) if event_id is not None else ()
        rows = store.all(
            f"SELECT e.*{fields} FROM browsing_events e{join} WHERE {EVENT_SCOPE} {predicate} "
            "ORDER BY e.timestamp DESC,e.created_at DESC,e.id DESC LIMIT ?",
            (account, character, character, *args, limit),
        )
    return [_materialize(row) for row in rows]


def recent_event_rows(store, account, character, limit=100):
    return _scoped_rows(store, account, character, limit)


def event_row(store, account, character, event_id):
    """Exact source lookup independent of recency. The caller owns the current read grant."""
    if not event_id:
        return None
    rows = _scoped_rows(store, account, character, 1, event_id=event_id)
    return rows[0] if rows else None


class EventArchive:
    batch_size = 128
    meta = PluginMeta(id="archived_events", domain="history_storage", name="已归档评论事件")

    def setup(self, db: sqlite3.Connection):
        if not _table_exists(db, "browsing_events"):
            return
        db.execute(f"""CREATE TABLE IF NOT EXISTS {_COLD}(
            event_id TEXT PRIMARY KEY REFERENCES browsing_events(id) ON DELETE RESTRICT,
            packed BLOB NOT NULL,original_bytes INTEGER NOT NULL,digest BLOB NOT NULL
        ) WITHOUT ROWID""")
        db.execute(f"""CREATE TABLE IF NOT EXISTS {_SKIPS}(
            event_id TEXT PRIMARY KEY REFERENCES browsing_events(id) ON DELETE CASCADE
        ) WITHOUT ROWID""")
        db.execute("""CREATE INDEX IF NOT EXISTS browsing_events_archive_candidates
            ON browsing_events(created_at,timestamp,id) WHERE kind='comment_visit' AND status='archived'""")
        db.execute("CREATE INDEX IF NOT EXISTS browsing_events_history_time ON browsing_events(timestamp DESC)")
        db.execute("CREATE INDEX IF NOT EXISTS browsing_events_history_scope "
                   "ON browsing_events(account_id,timestamp DESC,created_at DESC,id DESC)")
        db.execute(f"""CREATE TRIGGER IF NOT EXISTS browsing_events_cold_update BEFORE UPDATE ON browsing_events
            WHEN OLD.kind='comment_visit' AND OLD.status='archived'
                 AND (NEW.id IS NOT OLD.id OR NEW.account_id IS NOT OLD.account_id OR NEW.kind IS NOT OLD.kind
                      OR NEW.source_key IS NOT OLD.source_key OR NEW.timestamp IS NOT OLD.timestamp
                      OR NEW.status IS NOT OLD.status OR NEW.payload IS NOT OLD.payload
                      OR NEW.error IS NOT OLD.error OR NEW.created_at IS NOT OLD.created_at)
                 AND EXISTS(SELECT 1 FROM {_COLD} WHERE event_id=OLD.id)
            BEGIN SELECT RAISE(ABORT,'冷存事件须先还原再修改'); END""")
        db.execute(f"""CREATE TRIGGER IF NOT EXISTS browsing_events_cold_delete BEFORE DELETE ON browsing_events
            WHEN OLD.kind='comment_visit' AND OLD.status='archived'
                 AND EXISTS(SELECT 1 FROM {_COLD} WHERE event_id=OLD.id)
            BEGIN SELECT RAISE(ABORT,'冷存事件须先还原再删除'); END""")
        db.execute(f"""CREATE TRIGGER IF NOT EXISTS browsing_events_archive_rescreen
            AFTER UPDATE OF status,payload,error ON browsing_events
            WHEN NEW.status IS NOT OLD.status OR NEW.payload IS NOT OLD.payload OR NEW.error IS NOT OLD.error
            BEGIN DELETE FROM {_SKIPS} WHERE event_id=OLD.id; END""")

    def stats(self, db: sqlite3.Connection, cutoff: float) -> dict[str, int]:
        if not _table_exists(db, _COLD):
            return {"eligible": 0, "archived": 0, "original_bytes": 0, "stored_bytes": 0, "prunable": 0}
        eligible = db.execute("SELECT COUNT(*) " + _CANDIDATES, (cutoff, cutoff)).fetchone()[0]
        archived, original_bytes, stored_bytes = db.execute(
            f"SELECT COUNT(*),COALESCE(SUM(original_bytes),0),COALESCE(SUM(length(packed)),0) FROM {_COLD}"
        ).fetchone()
        return {"eligible": eligible, "archived": archived, "original_bytes": original_bytes,
                "stored_bytes": stored_bytes, "prunable": 0}

    def process(self, db: sqlite3.Connection, action: str, cutoff: float, limit: int) -> int:
        if action not in {"archive", "restore", "prune"}:
            raise ValueError("未知事件归档动作")
        if type(limit) is not int or limit < 1:
            raise ValueError("事件归档批次上限须为正整数")
        if action == "prune" or not _table_exists(db, _COLD):
            return 0
        if action == "restore":
            return self._restore(db, limit)
        # Keyset pagination avoids rescanning all earlier packed / skipped events
        # on every batch. Wrap once to catch new eligibility or a rolled-back batch.
        cursor = getattr(self, "_cursor", None)
        for after in (cursor, None) if cursor else (None,):
            seek = " AND (e.created_at,e.timestamp,e.id) > (?,?,?)" if after else ""
            identities = db.execute(
                "SELECT e.created_at,e.timestamp,e.id " + _CANDIDATES + seek
                + " ORDER BY e.created_at,e.timestamp,e.id LIMIT ?", (cutoff, cutoff, *(after or ()), limit)
            ).fetchall()
            if identities:
                break
        self._cursor = tuple(identities[-1]) if len(identities) == limit else None
        archived = 0
        for _, _, identity in identities:
            row = db.execute("SELECT id,error,CASE WHEN typeof(payload)='text' AND length(CAST(payload AS BLOB))<=? "
                             "THEN payload END AS payload FROM browsing_events WHERE id=?", (MAX_BLOCK_BYTES, identity)).fetchone()
            if row is None:
                raise ValueError("归档事件原记录不存在")
            result = _archivable(row)
            if result is None:
                db.execute(f"INSERT INTO {_SKIPS}(event_id) VALUES(?)", (identity,))
                continue
            hot, packed, raw_bytes, digest = result
            db.execute("UPDATE browsing_events SET payload=? WHERE id=?", (hot, identity))
            db.execute(f"INSERT INTO {_COLD}(event_id,packed,original_bytes,digest) VALUES(?,?,?,?)",
                       (identity, packed, raw_bytes, digest))
            archived += 1
        return archived

    @staticmethod
    def _restore(db, limit):
        identities = db.execute(f"SELECT event_id FROM {_COLD} ORDER BY event_id LIMIT ?", (limit,)).fetchall()
        for (identity,) in identities:
            row = db.execute(
                f"SELECT e.*,a.packed AS _archive_packed,a.original_bytes AS _archive_raw_bytes,"
                f"a.digest AS _archive_digest FROM browsing_events e JOIN {_COLD} a ON e.id=a.event_id WHERE e.id=?",
                (identity,),
            ).fetchone()
            if row is None:
                raise ValueError("冷存事件原记录不存在")
            restored = _materialize(row)["payload"]
            db.execute(f"DELETE FROM {_COLD} WHERE event_id=?", (identity,))
            db.execute("UPDATE browsing_events SET payload=? WHERE id=?", (restored, identity))
        return len(identities)
