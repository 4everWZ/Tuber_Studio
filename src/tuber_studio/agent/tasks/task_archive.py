"""Lossless cold storage of terminal task steps and plans. Callers own transactions."""

import json
import sqlite3

from ...core.history_storage import MAX_BLOCK_BYTES, pack, unpack
from ...core.plugins import PluginMeta

MIN_TASK_BYTES = 64 * 1024
_MARK = '{"_task_archive":1,'
_SIZE = (
    "octet_length(steps)+coalesce(octet_length(plan),0)" if sqlite3.sqlite_version_info >= (3, 43)
    else "length(cast(steps AS BLOB))+coalesce(length(cast(plan AS BLOB)),0)"
)
_ELIGIBLE = f"""
    status IN ('completed','cancelled') AND pending_control IS NULL AND updated < ?
    AND ({_SIZE}) BETWEEN {MIN_TASK_BYTES} AND {MAX_BLOCK_BYTES}
    AND NOT EXISTS (SELECT 1 FROM agent_task_archives WHERE task_id=agent_tasks.id)
    AND NOT EXISTS (SELECT 1 FROM agent_task_archive_skips WHERE task_id=agent_tasks.id)
    AND json_valid(steps) AND json_type(steps)='array' AND (plan IS NULL OR json_valid(plan))
    AND NOT EXISTS (
        SELECT 1 FROM json_each(steps) s
        WHERE CASE WHEN s.type='object' THEN
            json_type(s.value,'$.result') IS NOT 'object'
            OR json_extract(s.value,'$.checkpoint.status')='needs_reconciliation'
        ELSE 1 END
    )"""


def _table(db, name):
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def _index(steps, plan):
    # Keep ordinary JSON and the original step order, tool identities and revision
    # coordinates. Readers must hydrate the receipts before evaluating the task.
    fields = ("id", "tool", "revision", "approved")
    summary = [{k: step[k] for k in fields if k in step} for step in steps]
    backend = plan.get("backend") if isinstance(plan, dict) else None
    return (
        json.dumps(summary, ensure_ascii=False, separators=(",", ":")),
        json.dumps({"_task_archive": 1, "backend": backend}, separators=(",", ":")),
    )


def _original(db, row):
    saved = db.execute(
        "SELECT a.step_bytes,a.original_bytes,a.payload,t.steps,t.plan FROM agent_tasks t "
        "LEFT JOIN agent_task_archives a ON a.task_id=t.id AND a.scope=t.scope AND a.revision=t.revision "
        "AND a.updated=t.updated AND a.status=t.status "
        "WHERE t.id=? AND t.scope=? AND t.revision=? AND t.updated=? AND t.status=?",
        (row["id"], row["scope"], row["revision"], row["updated"], row["status"]),
    ).fetchone()
    if not saved:
        raise ValueError("任务归档与原记录不一致，拒绝覆盖")
    if saved["payload"] is None:
        # The independent maintenance connection may have just restored this
        # revision between the caller reading its header and looking up the body.
        if (saved["plan"] or "").startswith(_MARK):
            raise ValueError("任务归档缺失")
        steps, plan = saved["steps"], saved["plan"]
    else:
        data = unpack(saved["payload"])
        split = saved["step_bytes"]
        if len(data) != saved["original_bytes"] or not 0 < split <= len(data):
            raise ValueError("任务归档长度不匹配")
        steps, plan = data[:split].decode(), data[split:].decode() or None
    decoded = json.loads(steps), json.loads(plan) if plan is not None else None
    if _index(*decoded) != (row["steps"], row["plan"]):
        raise ValueError("任务归档与步骤索引不一致，拒绝覆盖")
    return steps, plan, decoded


def task_fields(db, row):
    if (row["plan"] or "").startswith(_MARK):
        return _original(db, row)[2]
    return json.loads(row["steps"]), json.loads(row["plan"]) if row["plan"] is not None else None


def _restore(db, row):
    steps, plan, _ = _original(db, row)
    db.execute("DELETE FROM agent_task_archives WHERE task_id=?", (row["id"],))
    restored = db.execute(
        "UPDATE agent_tasks SET steps=?,plan=? WHERE id=? AND revision=? AND updated=? AND steps=? AND plan=?",
        (steps, plan, row["id"], row["revision"], row["updated"], row["steps"], row["plan"]),
    )
    if restored.rowcount != 1:
        raise ValueError("任务已发生变化，无法还原归档")
    return 1


def restore_current(db, task):
    """Restore inside the caller's compare-and-swap when a cold task is steered."""
    if not _table(db, "agent_task_archives"):
        return
    row = db.execute(
        "SELECT t.* FROM agent_task_archives a JOIN agent_tasks t ON t.id=a.task_id "
        "WHERE t.id=? AND t.revision=? AND t.updated=?", (task["id"], task["revision"], task["updated"])
    ).fetchone()
    if row:
        _restore(db, row)


class TaskArchive:
    meta = PluginMeta(id="agent_tasks", domain="history_storage", name="已结束的交办任务",
                      description="压缩已完成或已取消任务的大型步骤与计划，保留目标、授权和回执，改口时自动还原。")

    def setup(self, db):
        if not _table(db, "agent_tasks"):
            return
        db.execute("""
            CREATE TABLE IF NOT EXISTS agent_task_archives(
                task_id TEXT PRIMARY KEY REFERENCES agent_tasks(id),
                scope TEXT NOT NULL, revision INTEGER NOT NULL, updated REAL NOT NULL, status TEXT NOT NULL,
                step_bytes INTEGER NOT NULL, original_bytes INTEGER NOT NULL, payload BLOB NOT NULL
            )
        """)
        db.execute("""CREATE TABLE IF NOT EXISTS agent_task_archive_skips(
            task_id TEXT PRIMARY KEY REFERENCES agent_tasks(id) ON DELETE CASCADE) WITHOUT ROWID""")
        db.execute("""CREATE TRIGGER IF NOT EXISTS agent_tasks_archive_rescreen
            AFTER UPDATE OF steps,plan ON agent_tasks
            BEGIN DELETE FROM agent_task_archive_skips WHERE task_id=OLD.id; END""")
        db.execute("""
            CREATE TRIGGER IF NOT EXISTS agent_tasks_cold_write
            BEFORE UPDATE OF id,scope,revision,status,updated,steps,plan,pending_control ON agent_tasks
            WHEN EXISTS (SELECT 1 FROM agent_task_archives WHERE task_id=OLD.id)
            BEGIN SELECT RAISE(ABORT,'须先还原归档任务再修改'); END
        """)

    def stats(self, db, cutoff: float) -> dict[str, int]:
        if not _table(db, "agent_tasks"):
            return dict(eligible=0, archived=0, original_bytes=0, stored_bytes=0, prunable=0)
        result = db.execute(
            f"SELECT (SELECT count(*) FROM agent_tasks WHERE {_ELIGIBLE}) AS eligible,"
            "count(*) AS archived,coalesce(sum(original_bytes),0) AS original_bytes,"
            "coalesce(sum(length(payload)),0) AS stored_bytes,0 AS prunable FROM agent_task_archives",
            (cutoff,),
        ).fetchone()
        return dict(result)

    @staticmethod
    def _archive(db, row):
        steps = row["steps"].encode()
        raw = steps + (row["plan"] or "").encode()
        packed = pack(raw)
        index, marker = _index(*task_fields(db, row))
        if len(packed) + len(index.encode()) + len(marker.encode()) >= len(raw):
            db.execute("INSERT INTO agent_task_archive_skips VALUES(?)", (row["id"],))
            return 0
        db.execute("UPDATE agent_tasks SET steps=?,plan=? WHERE id=?", (index, marker, row["id"]))
        db.execute(
            "INSERT INTO agent_task_archives(task_id,scope,revision,updated,status,step_bytes,original_bytes,payload) "
            "VALUES(?,?,?,?,?,?,?,?)",
            (row["id"], row["scope"], row["revision"], row["updated"], row["status"], len(steps), len(raw), packed),
        )
        return 1

    def process(self, db, action: str, cutoff: float, limit: int) -> int:
        if action == "prune" or not _table(db, "agent_tasks"):
            return 0
        if not db.in_transaction or limit <= 0:
            raise ValueError("归档需要独立事务和有效批量")
        if action == "archive":
            query = f"SELECT id,({_SIZE}) AS size FROM agent_tasks WHERE {_ELIGIBLE} ORDER BY rowid LIMIT ?"
            candidates = db.execute(query, (cutoff, limit))
            operation = self._archive
        elif action == "restore":
            candidates = db.execute(
                "SELECT task_id AS id,original_bytes AS size FROM agent_task_archives ORDER BY rowid LIMIT ?", (limit,)
            )
            operation = _restore
        else:
            raise ValueError("不支持的任务归档操作")
        # Stop scanning as soon as this transaction has enough work. Finish the
        # read cursor before rewriting the same rows.
        total, batch = 0, []
        for candidate in candidates:
            total += candidate["size"]
            if total > MAX_BLOCK_BYTES:
                break
            batch.append(candidate["id"])
        candidates.close()
        processed = 0
        for task_id in batch:
            row = db.execute("SELECT * FROM agent_tasks WHERE id=?", (task_id,)).fetchone()
            if row is None:
                raise ValueError("归档缺少原任务")
            processed += operation(db, row)
        return processed
