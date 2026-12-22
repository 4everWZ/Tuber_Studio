import sqlite3
from contextlib import closing
from types import SimpleNamespace

import pytest

from tuber_studio.core import storage_accounting
from tuber_studio.core.authority import read_business_authority, set_business_authority


def test_candidate_cannot_restore_erased_dialogue_or_omit_withdrawal(tmp_path):
    target = tmp_path / "studio.sqlite3"
    live = tmp_path / "frozen.sqlite3"
    with closing(sqlite3.connect(live)) as db, closing(sqlite3.connect(target)) as candidate:
        db.executescript("""
            CREATE TABLE operator_chat_turns(id PRIMARY KEY,body);
            CREATE TABLE memory_episodic_tombstones(id PRIMARY KEY);
            INSERT INTO operator_chat_turns VALUES(1,'past');
        """)
        db.backup(candidate)
        set_business_authority(tmp_path, "staged", migration_id="case")
        with pytest.raises(ValueError, match="current"):
            set_business_authority(tmp_path, "active", migration_id="case")
        db.executescript("DELETE FROM operator_chat_turns; INSERT INTO memory_episodic_tombstones VALUES(1);")
        for table in ("memory_episodic_tombstones", "operator_chat_turns"):
            with pytest.raises(ValueError, match=table):
                set_business_authority(tmp_path, "active", migration_id="case", current_database=live)
            assert read_business_authority(tmp_path)["state"] == "staged"
            if table.startswith("memory"):
                candidate.executescript("INSERT INTO memory_episodic_tombstones VALUES(1);")
        db.backup(candidate)
        set_business_authority(tmp_path, "active", migration_id="case", current_database=live)
        assert read_business_authority(tmp_path)["state"] == "active"


def test_concurrent_peak_accounting_and_release(tmp_path, monkeypatch):
    path = tmp_path / "db"
    with closing(sqlite3.connect(path)) as db:
        db.executescript("CREATE TABLE memories(id PRIMARY KEY); CREATE TABLE task_archive(id);")
        pages = storage_accounting.page_usage(path)
        if pages:
            assert sum(pages.values()) == path.stat().st_size
            assert {"索引", "记忆与摘要", "冷归档"} <= pages.keys()
    monkeypatch.setattr(storage_accounting.shutil, "disk_usage", lambda _: SimpleNamespace(free=2*path.stat().st_size+100))
    with pytest.raises(RuntimeError), storage_accounting.optional_space(path, 70) as first:
        assert first
        with storage_accounting.optional_space(path, 31) as second:
            assert not second
        raise RuntimeError("abort")
    with storage_accounting.optional_space(path, 100) as retry:
        assert retry
