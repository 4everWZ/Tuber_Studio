"""Offline comparison before promoting a staged SQLite snapshot."""
import sqlite3
from contextlib import closing

# A staged store may omit fresh records. It must not restore withdrawn content
# or widen access. Only compare in the isolated database, never log rows.
_CONTENT = {
    "memories", "saved_evidence", "operator_chat_turns", "daily_highlights",
    "memory_sources", "memory_episodic_entries", "fictional_life_events",
}
_BARRIERS = {"memory_episodic_tombstones", "memory_source_tombstones"}


def _tables(db, schema):
    return {row[0] for row in db.execute(f"SELECT name FROM {schema}.sqlite_schema WHERE type='table'")}


def verify_memory_restore(candidate, current):
    """Compare frozen stores. Unknown schemas and missing authoritative data fail closed."""
    with closing(sqlite3.connect(candidate.resolve(strict=True).as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA temp_store=FILE")
        db.execute("BEGIN")
        staged = _tables(db, "main")
        if current is None:
            if any(db.execute(f"SELECT 1 FROM main.{table} LIMIT 1").fetchone()
                   for table in sorted(staged & (_CONTENT | _BARRIERS))):
                raise ValueError("含记忆的暂存库须用 --current 指定已冻结的权威业务库文件")
            return
        if candidate.samefile(current):
            raise ValueError("不能用暂存数据库自身核验恢复")
        db.execute("ATTACH DATABASE ? AS trusted", (current.resolve(strict=True).as_uri() + "?mode=ro",))
        live = _tables(db, "trusted")
        for table in sorted(_CONTENT | _BARRIERS):
            left, right = ("trusted", "main") if table in _BARRIERS else ("main", "trusted")
            if table not in (live if left == "trusted" else staged):
                continue
            if not db.execute(f"SELECT 1 FROM {left}.{table} LIMIT 1").fetchone():
                continue
            if table not in (live & staged) or db.execute(
                f"SELECT * FROM {left}.{table} EXCEPT SELECT * FROM {right}.{table} LIMIT 1"
            ).fetchone():
                raise ValueError(f"恢复可能重新引入旧内容或遗漏撤回记录，保留暂存状态 ({table})")
