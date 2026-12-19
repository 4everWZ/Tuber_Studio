"""Offline history operations. Same plugins as the UI, no app startup or platform clients."""

import argparse
import asyncio
import gzip
import json
import os
import shutil
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path

from ..core.authority import acquire_business_writer
from ..core.history_storage import HistoryConfirmation, HistoryRequest
from ..core.store import StoreConnection
from .history_storage import HistoryStorage, _connect
from .plugin_wiring import history_registry


def _check(db):
    if [r[0] for r in db.execute("PRAGMA integrity_check")] != ["ok"]:
        raise ValueError("数据库完整性检查失败")
    # External-content indexes use rowid. Verify their consistency with the
    # source tables after physical compaction, even when there are rowid gaps.
    with db:
        for (name,) in db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND lower(sql) LIKE '%using fts5(%'"
            " AND lower(sql) LIKE '%content=%'"
        ).fetchall():
            quoted = '"' + name.replace('"', '""') + '"'
            db.execute(f"INSERT INTO {quoted}({quoted},rank) VALUES('integrity-check',1)")


def _backup(db, destination):
    if not destination.name.endswith(".sqlite3.gz") or destination.is_symlink() or destination.exists():
        raise ValueError("请指定未使用的 .sqlite3.gz 备份路径")
    with tempfile.TemporaryDirectory(dir=destination.parent) as directory:
        raw = Path(directory) / "backup.sqlite3"
        with closing(sqlite3.connect(raw)) as copy:
            db.backup(copy)
            _check(copy)
        compressed = Path(directory) / "backup.gz"
        with raw.open("rb") as source, gzip.open(compressed, "xb", compresslevel=3) as out:
            shutil.copyfileobj(source, out, 1024 * 1024)
        with raw.open("rb") as source, gzip.open(compressed, "rb") as saved:
            while block := source.read(1024 * 1024):
                if saved.read(len(block)) != block:
                    raise ValueError("备份还原校验失败")
            if saved.read(1):
                raise ValueError("备份包含多余数据")
        compressed.chmod(0o600)
        with compressed.open("rb+") as handle:
            os.fsync(handle.fileno())
        os.link(compressed, destination)  # publish only a complete backup, never overwrite
        if os.name == "posix":
            fd = os.open(destination.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)


async def _process(store, path, action):
    registry = history_registry(store)
    service = HistoryStorage(store, path, registry, is_active=lambda: False)
    processed = {}
    session = os.urandom(16)
    for item in (await service.status()).items:
        if item.error:
            if action == "archive" and not registry.is_enabled(item.id):
                continue
            raise ValueError(f"{item.id} 无法检查，禁止回退旧程序")
        if action == "restore" and not item.archived:
            continue
        if action == "archive" and not item.eligible:
            continue
        plan = await service.preview(HistoryRequest(domain=item.id, action=action), session)
        result = await service.apply(HistoryConfirmation(token=plan.token, confirm=True), session)
        processed[item.id] = result.processed
    if action == "restore" and any(i.error or i.archived for i in (await service.status()).items):
        raise ValueError("仍有未还原的数据，禁止回退旧程序")
    return processed


def maintain(runtime: Path, action: str, backup: Path, *, compact=False):
    if action not in {"archive", "restore", "compact"}:
        raise ValueError("仅允许无损维护")
    path = runtime / "studio.sqlite3"
    if not path.is_file() or path.is_symlink() or not backup.parent.is_dir():
        raise ValueError("需要现有业务库和备份目录")
    with acquire_business_writer(runtime), closing(StoreConnection(_connect(path.absolute()))) as store:
        db = store.db
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='kv'").fetchone():
            raise ValueError("未识别的业务库")
        _backup(db, backup)
        before = path.stat().st_size
        processed = {} if action == "compact" else asyncio.run(_process(store, path, action))
        if compact or action == "compact":
            if shutil.disk_usage(path.parent).free < 2 * path.stat().st_size:
                raise ValueError("可用空间不足以安全整理，请保留备份")
            db.execute("VACUUM")
        _check(db)
        if db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]:
            raise ValueError("仍有连接占用数据库")
        return dict(processed=processed, before=before, after=path.stat().st_size, backup_bytes=backup.stat().st_size)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["archive", "restore", "compact"])
    parser.add_argument("--runtime", required=True, type=Path)
    parser.add_argument("--backup", required=True, type=Path)
    parser.add_argument("--compact", action="store_true", help="Reclaim unused SQLite pages after maintenance")
    args = parser.parse_args()
    print(json.dumps(maintain(args.runtime, args.action, args.backup, compact=args.compact)))


if __name__ == "__main__":
    main()
