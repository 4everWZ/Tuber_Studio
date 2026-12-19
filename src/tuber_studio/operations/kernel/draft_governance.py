"""Operations-owned draft dispositions. Bodies stay with their originating repository."""

from __future__ import annotations

import json
import time
from hashlib import sha256
from typing import Literal

from ...core.models import StrictModel
from ...core.store import StoreConnection
from .maintenance import _protected_write

DraftChannel = Literal["comments", "browsing", "dynamics", "messages"]
TABLES = {"comments": "drafts", "browsing": "browsing_intents", "dynamics": "dynamic_posts", "messages": "dm_drafts"}
BODY = {channel: "content" if channel == "dynamics" else "text" for channel in TABLES}
ACTIVE = {"queued", "generating", "pending_review", "automatic_pending", "approved", "copied", "publishing", "publish_uncertain", "published"}
RETIRED = {"comments": "archived", "browsing": "archived", "dynamics": "duplicate", "messages": "cancelled"}


class DraftDisposition(StrictModel):
    channel: DraftChannel
    draft_id: str
    updated_at: float
    protected: bool
    reason: str
    retired_at: float | None
    replacement_channel: DraftChannel | None
    replacement_id: str | None
    storage: Literal["hot", "packed", "pruned"]
    status: str


class DraftDispositionPage(StrictModel):
    items: list[DraftDisposition]
    next_before: int | None


def has_table(db, name):
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def setup(db):
    db.execute("""CREATE TABLE IF NOT EXISTS operation_draft_dispositions(
        seq INTEGER PRIMARY KEY AUTOINCREMENT, channel TEXT NOT NULL, draft_id TEXT NOT NULL,
        account_id TEXT NOT NULL, character_id TEXT NOT NULL, audience TEXT NOT NULL, source_key TEXT NOT NULL,
        fingerprint TEXT NOT NULL, updated_at REAL NOT NULL, protected INTEGER NOT NULL, reason TEXT NOT NULL,
        retired_at REAL, replacement_channel TEXT,replacement_id TEXT,storage TEXT NOT NULL DEFAULT 'hot',
        UNIQUE(channel,draft_id))""")
    db.execute("CREATE INDEX IF NOT EXISTS operation_draft_scope ON operation_draft_dispositions"
               "(account_id,character_id,audience,source_key,fingerprint,retired_at)")
    db.execute("CREATE INDEX IF NOT EXISTS operation_draft_expiry ON operation_draft_dispositions(storage,retired_at)")
    db.execute("CREATE INDEX IF NOT EXISTS operation_draft_page ON operation_draft_dispositions(account_id,character_id,seq)")


def inventory_existing(db):
    """Unknown legacy ownership is retained. Do not infer autonomy from pending status."""
    for channel, table in TABLES.items():
        if not has_table(db, table):
            continue
        columns = {r[1] for r in db.execute(f"PRAGMA table_info({table})")}
        if not {"account_id", "character_id", "updated_at"} <= columns:
            continue
        audience = "'private:' || platform || ':' || platform_user_id" if channel == "messages" else "'public'"
        kinds = "WHERE kind IN ('top_level','reply_public')" if channel == "browsing" else "WHERE 1"
        db.execute(f"""INSERT OR IGNORE INTO operation_draft_dispositions(channel,draft_id,account_id,character_id,audience,
            source_key,fingerprint,updated_at,protected,reason)
            SELECT ?,CAST(id AS TEXT),COALESCE(account_id,''),COALESCE(character_id,''),{audience},'','',
            COALESCE(updated_at,0),1,'legacy_unclassified' FROM {table} {kinds} AND NOT EXISTS(
                SELECT 1 FROM operation_draft_dispositions d WHERE d.channel=? AND d.draft_id=CAST({table}.id AS TEXT))""",
            (channel, channel))


def _row(db, channel, identity):
    return db.execute(f"SELECT * FROM {TABLES[channel]} WHERE id=?", (identity,)).fetchone()


def _source(db, channel, row):
    if channel == "comments":
        comment = db.execute("SELECT platform,video_id,comment_id FROM comments WHERE id=?", (row["comment_id"],)).fetchone()
        if not comment:
            return "public", ""
        return "public", json.dumps([*comment, row["character_id"]], separators=(",", ":"))
    if channel == "browsing":
        return "public", row["source_key"] if row["kind"] in {"reply_public", "top_level"} else ""
    if channel == "dynamics":
        sources = json.loads(row["source_ids"] or "[]")
        return "public", json.dumps(sorted(sources), ensure_ascii=False, separators=(",", ":"))
    return f"private:{row['platform']}:{row['platform_user_id']}", f"{row['source_kind']}:{row['source_id']}"


def _fingerprint(body):
    return sha256(body.strip().encode("utf-8")).hexdigest() if body and body.strip() else ""


def _record(db, channel, identity):
    return db.execute("SELECT * FROM operation_draft_dispositions WHERE channel=? AND draft_id=?",
                      (channel, str(identity))).fetchone()


def register_draft(db, channel: DraftChannel, identity, *, autonomous):
    """Call within the transaction that installs the draft; only exact same-source copies retire here."""
    if not db.in_transaction:
        raise RuntimeError("草稿登记须与原稿共用事务")
    setup(db)
    row = _row(db, channel, identity)
    if row is None:
        return False
    account, character = row["account_id"], row["character_id"]
    audience, source = _source(db, channel, row)
    fingerprint = _fingerprint(row[BODY[channel]])
    db.execute("""INSERT INTO operation_draft_dispositions(channel,draft_id,account_id,character_id,audience,
        source_key,fingerprint,updated_at,protected,reason) VALUES(?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT(channel,draft_id) DO UPDATE SET updated_at=excluded.updated_at,
        account_id=excluded.account_id,character_id=excluded.character_id,audience=excluded.audience,
        source_key=excluded.source_key,fingerprint=excluded.fingerprint,
        protected=MAX(operation_draft_dispositions.protected,excluded.protected),
        reason=CASE WHEN excluded.protected=1 THEN excluded.reason ELSE operation_draft_dispositions.reason END
        WHERE operation_draft_dispositions.retired_at IS NULL""",
        (channel, str(identity), account or "", character or "", audience, source, fingerprint,
         float(row["updated_at"] or time.time()), not autonomous, "active" if autonomous else "owner_draft"))
    record = _record(db, channel, identity)
    if record["protected"] or record["retired_at"] is not None or not (account and character and source and fingerprint):
        return False
    for existing in db.execute("""SELECT channel,draft_id FROM operation_draft_dispositions
            WHERE account_id=? AND character_id=? AND audience=? AND source_key=? AND fingerprint=?
            AND retired_at IS NULL AND seq<? ORDER BY seq LIMIT 32""",
            (account, character, audience, source, fingerprint, record["seq"])):
        previous = _row(db, existing["channel"], existing["draft_id"])
        if not previous or previous["status"] not in ACTIVE:
            continue
        if _fingerprint(previous[BODY[existing["channel"]]]) != fingerprint:
            continue
        # Image, mention and source changes must go through review. Exact text alone
        # cannot establish coverage for an independent question or asset.
        if channel == "messages" or not _plain(row, channel) or not _plain(previous, existing["channel"]):
            continue
        return retire_draft(db, channel, identity, reason="duplicate",
                            replacement=(existing["channel"], existing["draft_id"]))
    return False


def _plain(row, channel):
    value = dict(row)
    if any(value.get(key) not in (None, "", "null", "{}") for key in ("image_ref", "meme_id", "comment_card_snapshot")):
        return False
    try:
        audit = json.loads(value.get("target") or value.get("answer_check") or value.get("presentation") or "{}") or {}
    except (ValueError, TypeError):
        return False
    return isinstance(audit, dict) and not any(audit.get(k) for k in ("mentions", "pending_mentions", "image_ref", "covered_comment_ids", "delegation_id", "invitations"))


def refresh_draft(db, channel: DraftChannel, identity):
    setup(db)
    current = _record(db, channel, identity)
    return register_draft(db, channel, identity, autonomous=bool(current and not current["protected"]))


def protect_draft(db, channel: DraftChannel, identity):
    setup(db)
    register_draft(db, channel, identity, autonomous=False)
    db.execute("UPDATE operation_draft_dispositions SET protected=1,reason='owner_review',updated_at=? "
               "WHERE channel=? AND draft_id=? AND retired_at IS NULL", (time.time(), channel, str(identity)))


def _queued(db, channel, identity):
    return has_table(db, "operation_send_queue") and db.execute(
        "SELECT 1 FROM operation_send_queue WHERE channel=? AND source_id=?", (channel, str(identity))).fetchone()


def safe_retired(db, record, row):
    """The storage plugin rechecks the authoritative source row before every mutation."""
    channel = record["channel"]
    if not row or record["protected"] or not record["retired_at"] or row["status"] != RETIRED[channel]:
        return False
    if row["receipt"] or row["account_id"] != record["account_id"] or row["character_id"] != record["character_id"]:
        return False
    if _source(db, channel, row) != (record["audience"], record["source_key"]):
        return False
    replacement = _row(db, record["replacement_channel"], record["replacement_id"]) if record["replacement_channel"] else None
    return bool(replacement and replacement["account_id"] == record["account_id"] and
                replacement["character_id"] == record["character_id"] and not _protected(db, channel, row))


def _protected(db, channel, row):
    if _queued(db, channel, row["id"]):
        return True
    tables = {item[0] for item in db.execute("SELECT name FROM sqlite_master WHERE type IN ('table','view')")}
    if "operation_continuations" in tables and db.execute(
        "SELECT 1 FROM operation_continuations WHERE channel=? AND entity_id=? AND state NOT IN ('completed','abandoned') LIMIT 1",
        (channel, str(row["id"])),
    ).fetchone():
        return True
    return _protected_write(StoreConnection(db), tables, TABLES[channel], dict(row))


def retire_draft(db, channel: DraftChannel, identity, *, reason, replacement):
    """Only a known autonomous unsubmitted duplicate may leave the active queue."""
    if not db.in_transaction:
        raise RuntimeError("草稿退役须与替代记录共用事务")
    setup(db)
    record = _record(db, channel, identity)
    row = _row(db, channel, identity)
    if reason not in {"duplicate", "superseded"} or not record or not row or not replacement or record["protected"] or record["retired_at"] is not None:
        return False
    if row["status"] not in {"pending_review", "automatic_pending", "deferred", "reconsidered", RETIRED[channel]} or row["receipt"]:
        return False
    previous = _row(db, *replacement)
    if not previous or previous["status"] not in ACTIVE or str(previous["id"]) == str(identity) and replacement[0] == channel:
        return False
    if previous["account_id"] != record["account_id"] or previous["character_id"] != record["character_id"]:
        return False
    audience, source = _source(db, replacement[0], previous)
    if audience != record["audience"] or (reason == "duplicate" or channel == "messages") and source != record["source_key"]:
        return False
    if reason == "duplicate" and _fingerprint(previous[BODY[replacement[0]]]) != record["fingerprint"]:
        return False
    if _protected(db, channel, row) or dict(row).get("attempted_at"):
        return False
    now = time.time()
    label = "同源重复稿" if reason == "duplicate" else "已由新稿替代"
    db.execute(f"UPDATE {TABLES[channel]} SET status=?,error=?,updated_at=? WHERE id=?",
               (RETIRED[channel], f"{label}，沿用 {replacement[0]} #{replacement[1]}", now, identity))
    if channel == "browsing":
        db.execute("UPDATE browsing_intents SET auto_authorized=0 WHERE id=?", (identity,))
    db.execute("UPDATE operation_draft_dispositions SET retired_at=?,updated_at=?,reason=?,replacement_channel=?,"
               "replacement_id=? WHERE channel=? AND draft_id=? AND retired_at IS NULL",
               (now, now, reason, replacement[0], str(replacement[1]), channel, str(identity)))
    return True


def dispositions(store, account, character, *, before=None, limit=50):
    if not account or not character or not has_table(store.db, "operation_draft_dispositions"):
        return DraftDispositionPage(items=[], next_before=None)
    rows = store.all("SELECT seq,channel,draft_id,updated_at,protected,reason,retired_at,replacement_channel,"
                     "replacement_id,storage FROM operation_draft_dispositions WHERE account_id=? AND character_id=? "
                     "AND (? IS NULL OR seq<?) ORDER BY seq DESC LIMIT ?", (account, character, before, before, limit + 1))
    visible = rows[:limit]
    items = [disposition_view(store.db, row) for row in visible]
    return DraftDispositionPage(items=items, next_before=visible[-1]["seq"] if len(rows) > limit else None)


def disposition_view(db, record):
    source = _row(db, record["channel"], record["draft_id"])
    row = {key: record[key] for key in DraftDisposition.model_fields if key != "status"}
    row["status"] = source["status"] if source else "removed"
    row["protected"] = bool(row["protected"] or row["status"] in {"approved", "copied", "published", "publishing", "publish_uncertain"})
    return DraftDisposition.model_validate(row)


def draft_disposition(store, account, character, channel: DraftChannel, identity):
    if not account or not character or not has_table(store.db, "operation_draft_dispositions"):
        return None
    record = _record(store.db, channel, identity)
    if not record or record["account_id"] != account or record["character_id"] != character:
        return None
    return disposition_view(store.db, record)


def scoped_draft(store, account, character, channel: DraftChannel, identity):
    if not account or not character:
        return None
    return store.one(f"SELECT * FROM {TABLES[channel]} WHERE id=? AND account_id=? AND character_id=?",
                     (identity, account, character))
