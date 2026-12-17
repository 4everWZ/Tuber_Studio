"""Regression test for POSIX fcntl lock preservation after AuthSessions.__init__."""

import os
import sqlite3
import subprocess
import sys

import pytest

from tuber_studio.core.auth import AuthSessions
from tuber_studio.core.store import Store


@pytest.mark.skipif(os.name != "posix", reason="POSIX fcntl close()-drops-locks hazard only exists on POSIX")
def test_auth_sessions_preserves_sqlite_wal_locks_across_external_close(settings):
    db_path = settings.runtime / "studio.sqlite3"
    wal_path = settings.runtime / "studio.sqlite3-wal"
    AuthSessions.prepare_runtime(settings)
    store = Store(
        db_path,
        [
            {
                "id": "fixture",
                "name": "fixture",
                "core": {},
                "style": {},
                "voice_profile": "fixture",
            }
        ],
    )
    try:
        AuthSessions(settings, store)
        store.set("lock_probe_1", "v1")
        assert wal_path.exists()

        # An external process opening and closing the WAL DB must see the parent's
        # shared/DMS locks intact and must not unlink -wal/-shm.
        subprocess.run(
            [
                sys.executable,
                "-c",
                (
                    "import sqlite3, sys; "
                    "c = sqlite3.connect(sys.argv[1]); "
                    "assert c.execute('SELECT COUNT(*) FROM kv').fetchone()[0] >= 1; "
                    "c.close()"
                ),
                str(db_path),
            ],
            check=True,
        )
        assert wal_path.exists(), "external close unlinked live -wal because parent lost POSIX locks"

        store.set("lock_probe_2", "v2")
        out = subprocess.run(
            [
                sys.executable,
                "-c",
                (
                    "import sqlite3, sys; "
                    "c = sqlite3.connect(sys.argv[1]); "
                    "r = c.execute(\"SELECT value FROM kv WHERE key='lock_probe_2'\").fetchone(); "
                    "c.close(); "
                    "print(r[0] if r else 'MISSING')"
                ),
                str(db_path),
            ],
            check=True,
            capture_output=True,
            text=True,
        )
        assert out.stdout.strip() == '"v2"'
        # Verify an external read-only connection also sees the committed WAL write cleanly.
        ro = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            row = ro.execute("SELECT value FROM kv WHERE key='lock_probe_2'").fetchone()
        finally:
            ro.close()
        assert row and row[0] == '"v2"'
    finally:
        store.close()
