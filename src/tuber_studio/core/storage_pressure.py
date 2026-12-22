"""Transient admission based on the actual working set on the database volume."""

import shutil
import time
from pathlib import Path


def database_bytes(path):
    """SQLite and its uncheckpointed WAL share a volume and maintenance budget."""
    db = path.stat().st_size
    try:
        wal = Path(str(path) + "-wal").stat().st_size
    except FileNotFoundError:
        wal = 0
    return db, wal


def maintenance_reserve(store, destination):
    row = store.one("SELECT file FROM pragma_database_list WHERE name='main'")
    if not row or not row["file"]:
        return 0
    path = Path(row["file"])
    if path.stat().st_dev != destination.stat().st_dev:
        return 0
    db, wal = database_bytes(path)
    return 2 * db + wal


class StoragePressure:
    """Keep room for checkpointing and maintenance. Never edit operator policies."""

    def __init__(self, store):
        row = store.one("SELECT file FROM pragma_database_list WHERE name='main'")
        self.path = Path(row["file"]) if row and row["file"] else None
        self._sample = None
        self._next_check = 0.0
        self._recovering = False

    def status(self):
        now = time.monotonic()
        if self._sample is not None and now < self._next_check:
            return self._sample.copy()
        if self.path is None:
            return {"state": "normal"}
        try:
            db, wal = database_bytes(self.path)
            free = shutil.disk_usage(self.path.parent).free
            # Same working-space requirement as offline compaction, plus outstanding WAL.
            needed = 2 * db + wal
            level = "critical" if free < db + wal else "conserve" if free < needed else "normal"
            sample = {"state": level, "free_bytes": free, "maintenance_bytes": needed}
        except OSError:
            sample = {"state": "unknown"}
        ranks = {"normal": 0, "conserve": 1, "unknown": 1, "critical": 2}
        previous = (self._sample or {}).get("state", "normal")
        improving = ranks[sample["state"]] < ranks[previous]
        if improving and not self._recovering:
            sample["state"] = previous
            self._recovering = True
        else:
            self._recovering = False
        self._sample = sample
        self._next_check = now + 5
        return sample.copy()
