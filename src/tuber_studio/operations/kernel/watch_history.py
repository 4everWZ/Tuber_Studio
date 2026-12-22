"""Read-only projections. A day's watch and later cumulative progress are different facts."""

import json

from ...core.store import dump
from .visit_archive import archived_visits


def bind_watch_history(store, seeds=None):
    """The application binds this port before loading any UI, memory or scheduler consumers."""
    store.watch_history = WatchHistory(store)


def evidence_material(material, saved, bvid):
    """A later partial read may contain different source coordinates after a video edit."""
    candidate = (saved or {}).get("material")
    if isinstance(candidate, dict) and isinstance(candidate.get("metadata"), dict):
        original = (material or candidate).get("metadata") or {}
        new = candidate["metadata"]
        if new.get("bvid", bvid) == bvid and all(original.get(k) == new.get(k) for k in ("aid", "parts", "published_at")):
            return candidate
    return material


def _watch_rows(store, account, character, window):
    return store.all(
        "WITH recorded AS ("
        " SELECT w.bvid,w.started_at,t.round_id,t.status,t.material_key,t.payload"
        " FROM browsing_watch_starts w LEFT JOIN (browsing_tasks t JOIN browsing_rounds r ON r.id=t.round_id)"
        " ON t.id=w.task_id AND r.account_id=w.account_id AND r.character_id=w.character_id"
        " WHERE w.account_id=? AND w.character_id=? AND w.started_at>=? AND w.started_at<? "
        " AND COALESCE(json_extract(t.payload,'$.task_kind'),'')<>'comment_visit'"
        " UNION ALL"
        " SELECT t.bvid,t.updated_at,t.round_id,t.status,t.material_key,t.payload"
        " FROM browsing_tasks t JOIN browsing_rounds r ON r.id=t.round_id"
        " WHERE r.account_id=? AND r.character_id=? AND t.updated_at>=? AND t.updated_at<?"
        " AND COALESCE(json_extract(t.payload,'$.task_kind'),'')<>'comment_visit'"
        " AND COALESCE(r.preview,0)=0 AND t.status IN ('selected','viewed_without_comment')"
        " AND t.material_key IS NOT NULL AND NOT EXISTS (SELECT 1 FROM browsing_watch_starts"
        " WHERE account_id=r.account_id AND character_id=r.character_id AND task_id=t.id)"
        ") SELECT bvid,started_at,round_id,status,material_key,"
        "json_extract(payload,'$.watch_version') AS watch_version,"
        "json_extract(payload,'$.coverage') AS coverage,"
        "json_extract(payload,'$.full_coverage.viewing') AS priority_viewing,"
        "COALESCE(json_array_length(payload,'$.missing_parts'),0) AS missing_parts"
        " FROM recorded ORDER BY started_at DESC",
        (account, character, window["start_at"], window["next_at"]) * 2,
    )


def _read(row):
    if row["coverage"] in {"comments_only", "title_only"}:
        return False
    return (row["status"] in {"selected", "viewed_without_comment"} and bool(row["material_key"])) or (
        row["status"] == "completed" and row["priority_viewing"] in {"watched", "subtitles_only", "visual_only"}
    )


def _complete(row):
    return (row["priority_viewing"] == "watched" and not row["missing_parts"]) or (
        row["coverage"] in {"all_available_cc", "all_parts", "complete"} and not row["missing_parts"]
    )


class WatchHistory:
    def __init__(self, store):
        self.store = store

    def archived_comment_ids(self, account, character, window):
        return {
            f"comment:{resource}:{root}:{comment}"
            for resource, root, comment, _, _ in archived_visits(
                self.store, account, character, window["start_at"], window["next_at"]
            )
        }

    def day(self, account, character, window):
        if not account or not character:
            return []
        records = _watch_rows(self.store, account, character, window)
        progress = self.states(account, character, {r["bvid"] for r in records})
        return [dict(row, read=_read(row), full=_read(row) and _complete(row),
                     current_state=progress.get(row["bvid"], {}).get("read_state")) for row in records]

    @staticmethod
    def summary(window, rows):
        started = {r["bvid"] for r in rows}
        read = {r["bvid"] for r in rows if r["read"]}
        full = {r["bvid"] for r in rows if r["full"]}
        current = {r["bvid"] for r in rows if r["current_state"] == "complete"}
        pending = {r["bvid"] for r in rows if r["status"] in {
            "pending", "queued", "running", "reading", "waiting", "paused", "deferred",
        }} - read
        fields = ("bvid", "started_at", "round_id", "status", "coverage", "read", "full", "current_state")
        return window | {
            "available": True, "started": len(started), "completed": len(read), "fully_read": len(full),
            "partial": len(read - full), "in_progress": len(pending), "current_fully_read": len(current),
            "without_result": len(started - pending - read),
            "records": [{key: row[key] for key in fields} for row in rows[:20]],
        }

    def _visible(self):
        # Progress and receipts survive forgetting, but cannot repopulate a personal recollection.
        if not self.store.one("SELECT 1 FROM sqlite_master WHERE type='table' AND name='memory_episodic_tombstones'"):
            return ""
        return (" AND NOT EXISTS (SELECT 1 FROM memory_episodic_tombstones t "
                "WHERE t.source_kind='watched_video' AND t.source_key=account_id||':'||character_id||':'||bvid) ")

    def last_read_at(self, account_id, character_id):
        # Older records may attest the time of a read without retaining quotable material.
        if not account_id or not character_id:
            return None
        row = self.store.one(
            "SELECT MAX(updated_at) AS ts FROM browsing_video_progress WHERE account_id=? AND character_id=? "
            "AND read_state IN ('complete','viewed') AND json_valid(material) "
            "AND COALESCE(json_extract(material,'$.coverage'),'') NOT IN ('title_only','comments_only')" + self._visible(),
            (account_id, character_id),
        )
        return row["ts"] if row else None

    def states(self, account_id, character_id, bvids):
        if not account_id or not character_id or not bvids:
            return {}
        rows = self.store.all(
            "SELECT bvid,CASE WHEN COALESCE(json_extract(material,'$.coverage'),'') IN ('title_only','comments_only') "
            "OR COALESCE(json_extract(material,'$.metadata.bvid'),bvid)<>bvid THEN NULL ELSE read_state END AS read_state,"
            "main_decision,json_extract(material,'$.metadata.title') AS title "
            "FROM browsing_video_progress WHERE account_id=? AND character_id=? AND json_valid(material) "
            "AND bvid IN (SELECT value FROM json_each(?))" + self._visible(), (account_id, character_id, dump(list(bvids))),
        )
        return {row["bvid"]: row for row in rows}

    def progress(self, *, account_id, character_id, complete=False, as_of=None, limit=None, bvid=None, ascending=False, since=None):
        """Only confirmed progress. Do not turn unknown or interrupted reads into public memories."""
        if account_id == "" or character_id == "":
            return []
        cols = {r["name"] for r in self.store.all("PRAGMA table_info(browsing_video_progress)")}
        if not {"account_id", "character_id", "bvid", "read_state", "updated_at", "material"} <= cols:
            return []
        sql = "SELECT account_id,character_id,bvid,read_state,updated_at,material,"
        sql += "watch_evidence" if "watch_evidence" in cols else "NULL AS watch_evidence"
        sql += " FROM browsing_video_progress WHERE "
        sql += "read_state='complete'" if complete else "read_state IN ('complete','viewed')"
        sql += self._visible()
        params = []
        if since is not None:
            sql += " AND updated_at>=?"
            params.append(since)
        for clause, value in (("account_id=?", account_id), ("character_id=?", character_id),
                              ("bvid=?", bvid), ("updated_at<=?", as_of)):
            if value is not None:
                sql += " AND " + clause
                params.append(value)
        sql += " ORDER BY updated_at ASC,bvid" if ascending else " ORDER BY updated_at DESC,bvid"
        if limit is not None:
            sql += " LIMIT ?"
            params.append(max(0, int(limit)))
        return self._verified(self.store.all(sql, tuple(params)))

    @staticmethod
    def _verified(rows):
        values = []
        for row in rows:
            try:
                material = json.loads(row["material"] or "{}")
                saved = json.loads(row.pop("watch_evidence", None) or "{}")
                material = evidence_material(material, saved, row["bvid"])
                if (not material or (material.get("metadata") or {}).get("bvid", row["bvid"]) != row["bvid"]
                        or material.get("coverage") in {"comments_only", "title_only"}):
                    continue
            except (ValueError, TypeError, AttributeError):
                continue
            values.append(row | {"material": material})
        return values

    @staticmethod
    def day_versions(watches):
        versions = {}
        for row in watches:
            if row["read"]:
                versions.setdefault(row["bvid"], set()).add(row.get("watch_version"))
        return versions

    def search(self, account_id, character_id, *, identity, day_ids, terms, versions=None):
        if not account_id or not character_id:
            return []
        # Pre-filter in SQLite, then verify the selected edition before returning text.
        values = dump(list(dict.fromkeys(t.casefold() for t in terms)))
        rows = self.store.all(
            "WITH scoped AS MATERIALIZED (SELECT bvid,read_state,updated_at,material,watch_evidence,"
            " COALESCE(json_extract(watch_evidence,'$.material'),material) AS body "
            "FROM browsing_video_progress WHERE account_id=? AND character_id=? AND read_state IN ('complete','viewed') "
            + self._visible() + "AND (? IS NULL OR bvid=?) AND (? IS NULL OR bvid IN (SELECT value FROM json_each(?)))) "
            "SELECT bvid,read_state,updated_at,material,watch_evidence, "
            "(SELECT COUNT(*) FROM json_each(?) WHERE instr(lower(bvid||' '||body),value)>0) AS hits "
            "FROM scoped WHERE json_array_length(?)=0 OR hits>0 ORDER BY hits DESC,updated_at DESC,bvid LIMIT 6",
            (account_id, character_id, identity, identity, day_ids, day_ids, values, values),
        )
        return [r for r in self._verified(rows)
                if (versions is None or r["material"].get("source_version") in versions.get(r["bvid"], ()))
                and (not terms or any(t.casefold() in (r["bvid"] + " " + dump(r["material"])).casefold() for t in terms))]
