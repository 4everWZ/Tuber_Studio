"""Archive repeated sightings. Canonical comments and latest sightings stay indexed."""

import json
from collections import defaultdict

from ...core.history_storage import pack, unpack
from ...core.plugins import PluginMeta

# The open or most recent occurrence of a comment must remain available to fast SQL readers.
# Only closed visits qualify. Invites, submission checks and source/receipt tables are separate.
# Unary + disqualifies the time range from SQLite's index selection. Otherwise the
# account/date index scans all newer comments for every row instead of the exact
# thread/comment/via prefix of the primary key. Both timestamps have REAL affinity.
_ELIGIBLE = """
  FROM browsing_comment_observations o
  JOIN browsing_rounds r ON r.id=o.round_id AND r.account_id=o.account_id AND r.character_id=o.character_id
  WHERE o.via='comment_visit' AND r.preview=0 AND r.status IN ('completed','archived')
    AND o.observed_at < :cutoff AND r.updated_at < :cutoff
    AND EXISTS (
        SELECT 1 FROM browsing_comment_observations newer
        WHERE newer.account_id=o.account_id AND newer.character_id=o.character_id
          AND newer.resource=o.resource AND newer.root_id=o.root_id AND newer.comment_id=o.comment_id
          AND newer.via=o.via AND +newer.observed_at>o.observed_at)
"""


def _has(db, name):
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone()


def _rows(block):
    entries = json.loads(unpack(block["body"]))
    if not isinstance(entries, list) or len(entries) != block["records"]:
        raise ValueError("观察归档记录数不符")
    yield from entries


def _require_newer(db, block, entries):
    # Authorization covers redundant sightings only. If the surviving row was
    # removed or reset after archiving, keep the entire plan intact.
    missing = db.execute(
        """SELECT 1 FROM json_each(?) e WHERE NOT EXISTS(
            SELECT 1 FROM browsing_comment_observations newer
            WHERE newer.account_id=? AND newer.character_id=? AND newer.via='comment_visit'
              AND newer.resource=json_extract(e.value,'$[0]') AND newer.root_id=json_extract(e.value,'$[1]')
              AND newer.comment_id=json_extract(e.value,'$[2]') AND +newer.observed_at>json_extract(e.value,'$[3]')
        ) LIMIT 1""", (json.dumps(entries), block["account_id"], block["character_id"]),
    ).fetchone()
    if missing:
        raise ValueError("最新观察已变化，保留归档")


def archived_visits(store, account, character, start, end, round_id=None):
    if not _has(store.db, "comment_visit_archives"):
        return
    for block in store.db.execute(
        "SELECT round_id,records,body FROM comment_visit_archives WHERE account_id=? AND character_id=? "
        "AND last_at>=? AND first_at<? AND (? IS NULL OR round_id=?)",
        (str(account), character, start, end, round_id, round_id),
    ):
        for resource, root, comment, observed in _rows(block):
            if start <= observed < end:
                yield resource, root, comment, observed, block["round_id"]


class VisitArchive:
    meta = PluginMeta(
        domain="history_storage", id="comment_visits", name="评论重复观察记录",
        description="保留原评、每条评论的最近观察和全部发布回执，按轮次压缩早期重复观察。",
    )
    prune_description = (
        "仅永久清理已归档的重复观察时间与轮次关联。旧日期可能不再显示这次重读。"
        "保留评论正文、最近观察、阅读进度、授权与发送回执。"
    )

    def setup(self, db):
        db.execute("""CREATE TABLE IF NOT EXISTS comment_visit_archives(
            id INTEGER PRIMARY KEY AUTOINCREMENT,account_id TEXT NOT NULL,character_id TEXT NOT NULL,
            round_id TEXT NOT NULL,first_at REAL NOT NULL,last_at REAL NOT NULL,records INTEGER NOT NULL,
            original_bytes INTEGER NOT NULL,body BLOB NOT NULL)""")
        db.execute("CREATE INDEX IF NOT EXISTS comment_visit_archive_date "
                   "ON comment_visit_archives(account_id,character_id,last_at)")
        db.execute("CREATE INDEX IF NOT EXISTS comment_visit_archive_round ON comment_visit_archives(round_id)")

    def stats(self, db, cutoff):
        eligible = 0
        if _has(db, "browsing_comment_observations") and _has(db, "browsing_rounds"):
            eligible = db.execute("SELECT count(*) " + _ELIGIBLE, {"cutoff": cutoff}).fetchone()[0]
        n, raw, compressed, old = db.execute(
            "SELECT SUM(records),SUM(original_bytes),SUM(length(body)),SUM(CASE WHEN last_at<? THEN records END) "
            "FROM comment_visit_archives", (cutoff,)
        ).fetchone()
        return dict(eligible=eligible, archived=n or 0, original_bytes=raw or 0,
                    stored_bytes=compressed or 0, prunable=old or 0)

    def prune_marker(self, db, cutoff):
        return tuple(db.execute(
            "SELECT MAX(id),COUNT(*),SUM(records) FROM comment_visit_archives WHERE last_at<?", (cutoff,)
        ).fetchone())

    def _archive(self, db, cutoff, limit):
        if not _has(db, "browsing_comment_observations") or not _has(db, "browsing_rounds"):
            return 0
        # Scan forward for the next batch. The cursor is a hint only. Retry from the
        # beginning after one pass to pick up newly eligible rows and interrupted work.
        cursor = getattr(self, "_cursor", 0)
        for start in (cursor, 0) if cursor else (0,):
            found = db.execute(
                "SELECT o.rowid,o.account_id,o.character_id,o.round_id,o.resource,o.root_id,o.comment_id,o.observed_at "
                + _ELIGIBLE + " AND o.rowid>:start ORDER BY o.rowid LIMIT :limit",
                {"cutoff": cutoff, "start": start, "limit": limit},
            ).fetchall()
            if found:
                break
        batches = defaultdict(list)
        for key, account, character, rnd, resource, root, comment, observed in found:
            batches[account, character, rnd].append((resource, root, comment, observed))
        for scope, entries in batches.items():
            raw = json.dumps(entries, separators=(",", ":"), ensure_ascii=False).encode()
            times = [entry[-1] for entry in entries]
            db.execute(
                "INSERT INTO comment_visit_archives(account_id,character_id,round_id,first_at,last_at,"
                "records,original_bytes,body) VALUES(?,?,?,?,?,?,?,?)",
                (*scope, min(times), max(times), len(entries), len(raw), pack(raw)),
            )
        db.executemany("DELETE FROM browsing_comment_observations WHERE rowid=?", ((r[0],) for r in found))
        self._cursor = found[-1][0] if len(found) == limit else 0
        return len(found)

    def process(self, db, action, cutoff, limit):
        if not db.in_transaction or limit <= 0:
            raise ValueError("归档需要独立事务和有效批量")
        if action == "archive":
            return self._archive(db, cutoff, limit)
        if action not in ("restore", "prune"):
            raise ValueError("不支持的历史操作")
        # Each block is indivisible. The writer always uses a bounded block size.
        count = 0
        last = 0
        while count < limit:
            blocks = db.execute(
                "SELECT * FROM comment_visit_archives WHERE id>? AND (?='restore' OR last_at<?) ORDER BY id LIMIT 32",
                (last, action, cutoff),
            ).fetchall()
            if not blocks:
                break
            for block in blocks:
                if count + block["records"] > limit:
                    return count
                entries = list(_rows(block))
                if action == "restore":
                    db.executemany(
                        "INSERT INTO browsing_comment_observations "
                        "(account_id,character_id,resource,root_id,comment_id,via,round_id,observed_at) "
                        "VALUES(?,?,?,?,?,'comment_visit',?,?) "
                        "ON CONFLICT(account_id,character_id,resource,root_id,comment_id,via,round_id) DO UPDATE "
                        "SET observed_at=MAX(observed_at,excluded.observed_at)",
                        ((block["account_id"], block["character_id"], resource, root, comment, block["round_id"], observed)
                         for resource, root, comment, observed in entries),
                    )
                else:
                    _require_newer(db, block, entries)
                last = block["id"]
                db.execute("DELETE FROM comment_visit_archives WHERE id=?", (last,))
                count += len(entries)
        return count
