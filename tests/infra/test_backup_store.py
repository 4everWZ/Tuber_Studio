import gzip
import os
import sqlite3
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime

import pytest

from tuber_studio.infra import backup_store
from tuber_studio.infra.backup_store import LocalBackupStore

ID = "abcdef0-20261217T170436Z"
OTHER = "a" * 40 + "-20261218T170436Z"
RAW = f"pre-deploy-{ID}.sqlite3"
GZ = RAW + ".gz"


def _database(path):
    with closing(sqlite3.connect(path)) as db:
        db.executescript(
            "CREATE TABLE kv(key TEXT PRIMARY KEY, value TEXT NOT NULL);"
            "CREATE TABLE characters(id TEXT PRIMARY KEY, active_version INTEGER NOT NULL);"
            "CREATE TABLE browsing_rounds(payload TEXT);"
            "CREATE INDEX browsing_round_lane ON browsing_rounds(json_extract(payload, '$.lane'));"
            "INSERT INTO kv VALUES ('key', zeroblob(1200000));"
        )
    return path.read_bytes()


def test_directory_error_is_sanitized(tmp_path, monkeypatch):
    def denied(path):
        raise PermissionError(str(path))

    monkeypatch.setattr(backup_store, "_directory", denied)
    with pytest.raises(ValueError) as caught:
        LocalBackupStore(tmp_path).inventory()
    assert str(tmp_path) not in str(caught.value)


def test_compress_pin_restart_verify_and_cleanup(tmp_path, monkeypatch):
    raw = _database(tmp_path / RAW)
    store = LocalBackupStore(tmp_path)
    with store.locked():
        (item,) = store.inventory()
        assert item.revision == "abcdef0"
        assert item.created_at == datetime(2026, 12, 17, 17, 4, 36, tzinfo=UTC).timestamp()
        assert not item.verified
        item = store.verify(item)
        with pytest.raises(ValueError):
            store.remove(item)
        store.pin(item, True)
        with pytest.raises(ValueError):
            store.compress(item)
        (pinned,) = store.inventory()
        saved = store.compress(pinned)
        assert saved.compressed and saved.verified and saved.pinned
        assert not (tmp_path / RAW).exists()
        assert gzip.decompress((tmp_path / GZ).read_bytes()) == raw
        with pytest.raises(ValueError):
            store.remove(saved)
    restarted = LocalBackupStore(tmp_path)
    with restarted.locked():
        with monkeypatch.context() as patch:
            patch.setattr(backup_store, "_validate", lambda *args: pytest.fail("unexpected full restore"))
            assert restarted.inventory() == [saved]
        assert restarted.verify(saved) == saved
        restarted.pin(saved, False)
        (current,) = restarted.inventory()
        assert current.verified and not current.pinned
        restarted.remove(current)
        assert restarted.inventory() == []
        assert not (tmp_path / GZ).exists()


@pytest.mark.parametrize("compressed", [False, True])
def test_ingest_retains_source_and_never_overwrites(tmp_path, compressed):
    path = tmp_path / "static.sqlite3"
    raw = _database(path)
    if compressed:
        path = tmp_path / "static.sqlite3.gz"
        path.write_bytes(gzip.compress(raw))
    source = path.read_bytes()
    root = tmp_path / "managed"
    store = LocalBackupStore(root)
    assert store.inventory() == []
    with store.locked():
        result = store.ingest(path, OTHER, pinned=True)
        assert result.pinned and result.compressed and result.verified
        assert store.inventory() == [result]
        assert gzip.decompress((root / f"pre-deploy-{OTHER}.sqlite3.gz").read_bytes()) == raw
        for identity in (OTHER, "../" + ID, "aaaaaaa-20260229T170436Z", ID.upper()):
            with pytest.raises(ValueError):
                store.ingest(path, identity)
        assert path.read_bytes() == source
        assert store.inventory() == [result]


def test_cache_invalidates_after_replacement_and_crc_error(tmp_path):
    archive = tmp_path / GZ
    raw = _database(tmp_path / "source.sqlite3")
    archive.write_bytes(gzip.compress(raw))
    store = LocalBackupStore(tmp_path)
    with store.locked():
        old = store.verify(store.inventory()[0])
        broken = bytearray(archive.read_bytes())
        broken[-8] ^= 1
        other = tmp_path / "replacement.gz"
        other.write_bytes(broken)
        os.utime(other, ns=(archive.stat().st_atime_ns, archive.stat().st_mtime_ns))
        os.replace(other, archive)
        (item,) = store.inventory()
        assert not item.verified
        for stale in (old, replace(item, verified=True)):
            with pytest.raises(ValueError):
                store.remove(stale)
        with pytest.raises(ValueError):
            store.verify(item)
        assert archive.read_bytes() == broken
        assert not store.inventory()[0].verified


def test_failed_recheck_revokes_cached_success(tmp_path, monkeypatch):
    def fail(*args):
        raise sqlite3.DatabaseError("unreadable")

    store = LocalBackupStore(tmp_path)
    _database(tmp_path / RAW)
    with store.locked():
        saved = store.compress(store.inventory()[0])
        monkeypatch.setattr(backup_store, "_validate", fail)
        with pytest.raises(ValueError):
            store.verify(saved)
        assert not store.inventory()[0].verified
        with pytest.raises(ValueError):
            store.remove(saved)
        assert (tmp_path / GZ).exists()


@pytest.mark.parametrize("fault", ["not_sqlite", "not_studio", "truncated", "corrupt", "trailing"])
def test_invalid_database_never_published_or_deleted(tmp_path, fault):
    path = tmp_path / RAW
    data = _database(path)
    if fault == "not_sqlite":
        data = b"x" * 4096
    elif fault == "not_studio":
        with closing(sqlite3.connect(path)) as db:
            db.execute("DROP TABLE characters")
        data = path.read_bytes()
    elif fault == "truncated":
        data = data[:-1024]
    elif fault == "corrupt":
        # Keep the schema readable but invalidate the root page of the kv table.
        page_size = int.from_bytes(data[16:18], "big")
        data = data[:page_size] + b"\x00" + data[page_size + 1 :]
    elif fault == "trailing":
        data += b"trailing"
    path.write_bytes(data)
    store = LocalBackupStore(tmp_path)
    with store.locked():
        (item,) = store.inventory()
        for action in (store.verify, store.compress, store.remove):
            with pytest.raises(ValueError):
                action(item)
        assert path.read_bytes() == data
        assert not (tmp_path / GZ).exists()
        assert not store.inventory()[0].verified


@pytest.mark.parametrize("sidecar", ["-wal", "-shm", "-journal"])
def test_sidecar_blocks_import_and_retirement(tmp_path, sidecar):
    path = tmp_path / RAW
    raw = _database(path)
    store = LocalBackupStore(tmp_path)
    with store.locked():
        item = store.verify(store.inventory()[0])
        (tmp_path / (RAW + sidecar)).write_bytes(b"pending")
        with pytest.raises(ValueError):
            store.ingest(path, OTHER)
        with pytest.raises(ValueError):
            store.compress(item)
        (blocked,) = store.inventory()
        assert blocked.problem and not blocked.verified
        assert path.read_bytes() == raw


def test_preserve_unknown_names_conflicting_copies_and_links(tmp_path):
    for name in [
        "pre-deploy-aaa-20261217T170436Z.sqlite3",
        RAW + ".bak",
        "rescue.sqlite3",
        RAW.replace("1217", "1232"),
        RAW.upper() + ".GZIP",
    ]:
        (tmp_path / name).write_bytes(b"unknown")
    path = tmp_path / RAW
    raw = _database(path)
    store = LocalBackupStore(tmp_path)
    with store.locked():
        item = store.verify(store.inventory()[0])
        archive = tmp_path / GZ
        archive.write_bytes(b"other")
        (conflict,) = store.inventory()
        assert conflict.problem and not conflict.verified
        with pytest.raises(ValueError):
            store.compress(item)
        assert archive.read_bytes() == b"other" and path.read_bytes() == raw
        archive.unlink()
        os.link(path, tmp_path / "hardlink")
        (linked,) = store.inventory()
        assert linked.problem and not linked.verified
        with pytest.raises(ValueError):
            store.ingest(path, OTHER)
        with pytest.raises(ValueError):
            store.compress(item)
        assert path.read_bytes() == raw


def test_linked_backup_or_root_is_never_followed(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    raw = _database(outside / RAW)
    try:
        (tmp_path / RAW).symlink_to(outside / RAW)
        (tmp_path / "link").symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("symlink creation unavailable")
    (item,) = LocalBackupStore(tmp_path).inventory()
    assert item.problem and not item.verified
    with pytest.raises(ValueError):
        with LocalBackupStore(tmp_path / "link").locked():
            pytest.fail("linked directory was accepted")
    assert (outside / RAW).read_bytes() == raw


def test_nonblocking_lock_releases_on_failure(tmp_path):
    first, second = LocalBackupStore(tmp_path), LocalBackupStore(tmp_path)
    with pytest.raises(RuntimeError):
        with first.locked():
            with pytest.raises(ValueError, match="正在维护"):
                with second.locked():
                    pytest.fail("concurrent writer")
            raise RuntimeError("interrupted")
    with second.locked():
        assert second.inventory() == []


@pytest.mark.parametrize("race", ["source", "target", "published"])
def test_concurrent_changes_keep_original(tmp_path, monkeypatch, race):
    path = tmp_path / RAW
    archive = tmp_path / GZ
    data = _database(path)
    store = LocalBackupStore(tmp_path)
    validate = backup_store._validate
    sync = backup_store._sync_directory

    def change(*args):
        validate(*args)
        if race == "source":
            path.write_bytes(b"changed")
        elif race == "target":
            archive.write_bytes(b"other")

    def swap(root):
        sync(root)
        if race == "published" and archive.exists():
            archive.write_bytes(b"other")

    monkeypatch.setattr(backup_store, "_validate", change)
    monkeypatch.setattr(backup_store, "_sync_directory", swap)
    with store.locked():
        with pytest.raises(ValueError):
            store.compress(store.inventory()[0])
        assert path.read_bytes() == (b"changed" if race == "source" else data)
        if race != "source":
            assert archive.read_bytes() == b"other"
