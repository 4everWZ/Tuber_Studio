"""Storage, reuse and expiry of browsing evidence files and stream frame indexes."""

import json
import re
import time
from pathlib import Path
from uuid import uuid4

from ...core.validation import linked


def cleanup_browsing_materials(store, directory, *, protected, raw_leases=None, now=None):
    """Remove expired non-protected `browsing_materials` rows and unlink orphan JSON files."""
    current = time.time() if now is None else float(now)
    leases = {
        str(path): float(until or 0.0)
        for path, until in (raw_leases or {}).items()
        if float(until or 0.0) > current
    }
    removed = 0
    expired_rows = store.all("SELECT id FROM browsing_materials WHERE expires_at<=?", (current,))
    expired_ids = [row["id"] for row in expired_rows if row["id"] not in protected]
    if expired_ids:
        placeholders = ",".join("?" for _ in expired_ids)
        with store.db:
            store.db.execute(f"DELETE FROM browsing_stream_frames WHERE material_id IN ({placeholders})", expired_ids)
            store.db.execute(f"DELETE FROM browsing_materials WHERE id IN ({placeholders})", expired_ids)
        for identity in expired_ids:
            candidate = directory / (identity + ".json")
            rel_path = str(Path("browsing") / (identity + ".json"))
            if (
                not linked(directory)
                and not linked(candidate)
                and candidate.is_file()
                and str(candidate) not in leases
                and rel_path not in leases
            ):
                try:
                    candidate.unlink(missing_ok=True)
                    removed += 1
                except OSError:
                    pass
            store.execute("DELETE FROM media_cache_access WHERE path=?", (rel_path,))
    active_ids = {row["id"] for row in store.all("SELECT id FROM browsing_materials")} | protected
    if directory.is_dir() and not linked(directory):
        for entry in directory.iterdir():
            if entry.name.startswith(".download-") or not entry.name.endswith(".json") or linked(entry) or not entry.is_file():
                continue
            stem = entry.stem
            if not re.fullmatch(r"(?:[a-f0-9]{32}|[a-f0-9]{64})", stem):
                continue
            rel_path = str(Path("browsing") / entry.name)
            if stem in active_ids or str(entry) in leases or rel_path in leases:
                continue
            try:
                entry.unlink(missing_ok=True)
                removed += 1
            except OSError:
                continue
            store.execute("DELETE FROM media_cache_access WHERE path=?", (rel_path,))
    return removed


def ensure_browsing_evidence_tables(store):
    """Initialize browsing evidence frame & dedup tables/columns on legacy stores."""
    store.execute(
        "CREATE TABLE IF NOT EXISTS browsing_stream_frames (material_id TEXT PRIMARY KEY,bvid TEXT NOT NULL,"
        "cid TEXT NOT NULL,version TEXT NOT NULL,provider TEXT NOT NULL,start REAL NOT NULL,end REAL NOT NULL) "
        "WITHOUT ROWID"
    )
    store.execute(
        "CREATE INDEX IF NOT EXISTS browsing_stream_frame_scope ON "
        "browsing_stream_frames(bvid,cid,version,provider,start,end)"
    )
    material_cols = {row[1] for row in store.db.execute("PRAGMA table_info(browsing_materials)")}
    if "source_version" not in material_cols:
        store.execute("ALTER TABLE browsing_materials ADD COLUMN source_version TEXT")
    store.execute(
        "CREATE INDEX IF NOT EXISTS browsing_materials_dedup ON browsing_materials(bvid,source_version,expires_at)"
    )


def insert_browsing_material(store, directory, identity, bvid, raw, expires_at, now, source_version):
    """Atomically write material JSON to cache directory and insert its metadata row."""
    path = directory / (identity + ".json")
    temporary = directory / (".download-" + uuid4().hex)
    try:
        temporary.write_bytes(raw)
        temporary.replace(path)
        store.execute(
            "INSERT INTO browsing_materials(id,bvid,path,bytes,expires_at,created_at,source_version) "
            "VALUES(?,?,?,?,?,?,?)",
            (identity, bvid, str(Path("browsing") / path.name), len(raw), expires_at, now, source_version),
        )
    finally:
        temporary.unlink(missing_ok=True)
    return path


def find_stream_frame_materials(store, bvid, cid, version, provider, timestamp, *, now):
    """Return unexpired stream frame material IDs matching a video timestamp."""
    return store.all(
        "SELECT f.material_id FROM browsing_stream_frames f JOIN browsing_materials m ON m.id=f.material_id "
        "WHERE f.bvid=? AND f.cid=? AND f.version=? AND f.provider=? AND f.start<=? AND f.end>? AND m.expires_at>? "
        "ORDER BY m.created_at DESC, m.rowid DESC LIMIT 4",
        (bvid, str(cid), json.dumps(version), json.dumps(provider), timestamp, timestamp, now),
    )


def reuse_browsing_material(store, directory, bvid, source_version, *, new_expires_at, now):
    """Find an unexpired `(bvid, source_version)` cache file, extend its expiry, and return `(id, path)`."""
    if not bvid or not source_version:
        return None
    for existing in store.all(
        "SELECT id, expires_at FROM browsing_materials "
        "WHERE bvid=? AND source_version=? AND expires_at>? "
        "ORDER BY created_at DESC, rowid DESC LIMIT 4",
        (bvid, source_version, now),
    ):
        existing_path = directory / (existing["id"] + ".json")
        if linked(directory) or linked(existing_path) or not existing_path.is_file():
            continue
        if existing_path.stat().st_size > 2 * 1024 * 1024:
            continue
        refreshed_expires = max(float(existing["expires_at"]), new_expires_at)
        store.execute("UPDATE browsing_materials SET expires_at=? WHERE id=?", (refreshed_expires, existing["id"]))
        return existing["id"], existing_path
    return None
