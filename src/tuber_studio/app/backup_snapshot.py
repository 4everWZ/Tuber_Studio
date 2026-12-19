"""Publish one stopped deployment checkpoint without mutating business data."""

import argparse
import json
import os
import re
import sqlite3
import tempfile
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

from ..core.authority import acquire_business_writer
from ..core.backup_rotation import BACKUP_ID
from ..core.store import StoreConnection
from .history_maintenance import _check
from .history_storage import _connect
from .plugin_wiring import backup_registry


def _publish(plugin, db, identity):
    with plugin.locked(), tempfile.TemporaryDirectory() as directory:
        source = Path(directory) / "checkpoint.sqlite3"
        with closing(sqlite3.connect(source)) as destination:
            db.backup(destination)
            _check(destination)
        result = plugin.ingest(source, identity)
        if not result.compressed or not result.verified or result.id != identity:
            raise ValueError("未能发布可核验的回退点")
        return {"id": result.id, "bytes": result.size, "original_bytes": source.stat().st_size}


def snapshot(runtime: Path, root: Path, identity: str):
    if not re.fullmatch(BACKUP_ID, identity):
        raise ValueError("请指定版本号与 UTC 时间组成的部署编号")
    path = runtime / "studio.sqlite3"
    if not path.is_file() or path.is_symlink() or not root.is_dir() or runtime.samefile(root):
        raise ValueError("请核对独立备份目录与业务卷")
    with acquire_business_writer(runtime), closing(StoreConnection(_connect(path.absolute()))) as store:
        registry = backup_registry(root, store)
        plugins = registry.enabled_plugins()
        if len(plugins) != 1:
            raise ValueError("部署备份插件未启用，暂停切换")
        plugin = plugins[0]
        outcome = registry.run_isolated(plugin.meta.id, _publish, plugin, store.db, identity, timeout_seconds=None)
        if not outcome.ok:
            raise ValueError("无法完成部署快照，请检查目录权限、备份编号、完整性和可用空间")
        return outcome.result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runtime", required=True, type=Path)
    parser.add_argument("--revision", required=True, help="Target Git commit (7–40 lowercase hex digits)")
    parser.add_argument("--root", type=Path, default=os.environ.get("TUBER_BACKUP_ROOT"))
    parser.add_argument("--timestamp", help="UTC deployment timestamp, YYYYMMDDTHHMMSSZ")
    args = parser.parse_args()
    if not args.root:
        parser.error("请指定 --root 或 TUBER_BACKUP_ROOT")
    timestamp = args.timestamp or datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    print(json.dumps(snapshot(args.runtime, args.root, f"{args.revision}-{timestamp}")))


if __name__ == "__main__":
    main()
