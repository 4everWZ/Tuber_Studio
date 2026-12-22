"""Read-only page accounting and bounded admission of optional maintenance work."""
import shutil
import sqlite3
from contextlib import closing, contextmanager, nullcontext
from threading import Lock

from .storage_pressure import database_bytes

_lock = Lock()
_held = {}


def reserved_on(path):
    with _lock:
        return _held.get(path.stat().st_dev, 0)


def _domain(name, kind):
    if kind == "index" or "_fts" in name:
        return "索引"
    if "archive" in name:
        return "冷归档"
    if "cache" in name:
        return "缓存"
    if any(word in name for word in ("receipt", "progress", "tombstone", "cursor")):
        return "回执与进度"
    if any(word in name for word in ("evidence", "source", "alias")):
        return "来源"
    if any(word in name for word in ("queue", "intent", "draft", "outbox", "job")):
        return "队列与草稿"
    if any(word in name for word in ("event", "log", "trace", "audit")):
        return "事件与日志"
    if any(word in name for word in ("memor", "highlight", "summar")):
        return "记忆与摘要"
    if any(word in name for word in ("image", "meme", "media", "asset")):
        return "媒体记录"
    return "其他热数据"


def page_usage(path):
    """Allocated pages only. Never add this breakdown to database file size."""
    result = {}
    try:
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
            for name, kind, size in db.execute("""
                SELECT d.name,s.type,sum(d.pgsize) FROM dbstat d
                LEFT JOIN sqlite_schema s ON d.name=s.name GROUP BY d.name,s.type"""):
                key = _domain(name, kind)
                result[key] = result.get(key, 0) + size
    except sqlite3.Error:
        # Some SQLite builds omit DBSTAT. A missing measurement is not zero.
        return {}
    return result


@contextmanager
def optional_space(path, peak, *, store=None):
    """Single business writer, concurrent maintenance workers on the same volume."""
    if peak <= 0:
        raise ValueError("预留必须大于零")
    admitted = False
    with (store._lock if store is not None else nullcontext()), _lock:
        try:
            device = path.stat().st_dev
            space = getattr(store, "creative_space", None)
            media = space.held_on(device) if space is not None else 0
            db, wal = database_bytes(path)
            held = _held.get(device, 0)
            if shutil.disk_usage(path.parent).free >= 2 * db + wal + held + media + peak:
                _held[device] = held + peak
                admitted = True
        except OSError:
            pass
    try:
        yield admitted
    finally:
        if admitted:
            with _lock:
                _held[device] -= peak
                if not _held[device]:
                    del _held[device]
