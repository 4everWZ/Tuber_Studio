"""Exercise real lifecycle isolation, source visibility, and privileged cleanup."""

import gzip
import shutil
import sqlite3
import time
from contextlib import closing
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from tuber_studio.agent.chat.lookup.workshop_lookup import _comments
from tuber_studio.app import create_app
from tuber_studio.app.history_maintenance import maintain
from tuber_studio.core.authority import BusinessAuthorityError, acquire_business_writer
from tuber_studio.core.history_storage import HistoryConfirmation, HistoryRequest, pack, unpack
from tuber_studio.operations.channels.comments.timeline import comment_activity, ensure_comment_timeline
from tuber_studio.operations.kernel.visit_archive import _ELIGIBLE

ROOT = "/api/v1/system/history-storage"
BV = "BV1ab411c7mD"


def seed(store):
    ensure_comment_timeline(store)
    now = time.time()
    old = now - 10 * 86400
    for account, character, rnd, seen, status, via in [
        ("one", "fish", "old", old, "completed", "comment_visit"),
        ("one", "fish", "last", now, "completed", "comment_visit"),
        ("one", "other", "other", old, "completed", "comment_visit"),
        ("two", "fish", "two", old, "completed", "comment_visit"),
        ("one", "fish", "paused", old, "paused", "comment_visit"),
        ("one", "fish", "receipt", old, "completed", "submission_check"),
    ]:
        store.execute(
            "INSERT INTO browsing_rounds(id,account_id,character_id,character_version,status,preview,config,"
            "created_at,updated_at) VALUES(?,?,?,1,?,0,'{}',?,?)", (rnd, account, character, status, seen, seen),
        )
        store.execute(
            "INSERT INTO browsing_comment_observations VALUES(?,?,?,?,?,?,?,?)",
            (account, character, BV, "21", "22", via, rnd, seen),
        )
    store.execute(
        "INSERT INTO browsing_comment_timeline VALUES('one','fish',?,'21','22','21','31','观众','海边',?,NULL)",
        (BV, old),
    )
    return old


def test_api_owner_session_replay_and_changed_scope(settings):
    app = create_app(settings)
    store = app.state.store
    seed(store)
    auth = {"Authorization": "Bearer " + settings.admin_token}
    with TestClient(app, base_url="http://studio.example") as api:
        data = {"domain": "comment_visits", "action": "archive"}
        assert api.get(ROOT).status_code == 401
        assert api.post(ROOT + "/preview", json=data).status_code == 401
        assert api.post(ROOT + "/apply", json={"token": "a" * 32, "confirm": True}).status_code == 401

        def preview(action):
            return api.post(ROOT + "/preview", json=data | {"action": action}, headers=auth).json()

        def apply(token, **values):
            return api.post(ROOT + "/apply", json={"token": token, "confirm": True} | values, headers=auth)

        plan = preview("archive")
        assert plan["count"] == 1
        assert apply(plan["token"]).json() == {"processed": 1}
        assert apply(plan["token"]).status_code == 400
        purge = preview("prune")
        assert purge["count"] == 1 and "永久" in purge["description"]
        assert apply(purge["token"], confirm=False).status_code == 400
        old = preview("prune")
        assert apply(preview("restore")["token"]).json()["processed"] == 1
        assert apply(preview("archive")["token"]).json()["processed"] == 1
        # Same count, different archive. Never apply the old grant to the new block.
        assert apply(old["token"]).status_code == 400
        no_newer = preview("prune")
        store.execute("UPDATE browsing_comment_observations SET observed_at=0 WHERE round_id='last'")
        assert apply(no_newer["token"]).status_code == 400
        assert store.one("SELECT COUNT(*) AS n FROM comment_visit_archives")["n"] == 1
        store.execute("UPDATE browsing_comment_observations SET observed_at=? WHERE round_id='last'", (time.time(),))
        assert apply(preview("prune")["token"]).json()["processed"] == 1
        assert {r["round_id"] for r in store.all("SELECT round_id FROM browsing_comment_observations")} == {
            "last", "two", "other", "paused", "receipt",
        }
        assert store.one("SELECT text FROM browsing_comment_timeline")["text"] == "海边"


async def test_maintenance_keeps_day_round_scope_and_restore(settings, monkeypatch):
    app = create_app(settings)
    store = app.state.store
    hs = app.state.runtime.history_storage
    old = seed(store)
    # Isolate the dated visit from the paused round and the unrelated receipt.
    store.execute("UPDATE browsing_comment_observations SET observed_at=? WHERE round_id IN ('paused','receipt')",
                  (old - 3600,))
    args = SimpleNamespace(identity=None, terms=[])
    window = dict(day="old", start_at=old - 1, next_at=old + 1)

    def lookup():
        return (_comments(store, "one", "fish", args, window),
                comment_activity(store, "one", "fish", start=old - 1, end=old + 1, round_id="old"))

    plan = store.all("EXPLAIN QUERY PLAN SELECT o.rowid " + _ELIGIBLE + " ORDER BY o.rowid LIMIT 1024",
                     {"cutoff": time.time()})
    assert any("SEARCH newer" in row["detail"] and "comment_id=?" in row["detail"] for row in plan)
    before = lookup()
    assert before[0] and before[1]
    try:
        broken = hs.registry.get("archived_events")

        def crash(db, *args):
            db.execute("DELETE FROM browsing_comment_timeline")
            raise RuntimeError("test failure")

        monkeypatch.setattr(broken, "process", crash)
        await hs.maintain()
        assert hs.error and any(h.status == "degraded" for h in hs.registry.list_health())
        assert lookup() == before
        assert not comment_activity(store, "two", "fish", start=old - 1, end=old + 1, round_id="old")
        assert store.one("SELECT COUNT(*) AS n FROM comment_visit_archives")["n"] == 1
        action = HistoryRequest(action="restore", domain="comment_visits")
        plan = await hs.preview(action, b"owner")
        with pytest.raises(ValueError):
            await hs.apply(HistoryConfirmation(token=plan.token, confirm=True), b"other")
        plan = await hs.preview(action, b"owner")
        hs.registry.set_enabled("comment_visits", False)
        hs.registry.set_enabled("comment_visits", True)
        with pytest.raises(ValueError):
            await hs.apply(HistoryConfirmation(token=plan.token, confirm=True), b"owner")
        plan = await hs.preview(action, b"owner")
        await hs.apply(HistoryConfirmation(token=plan.token, confirm=True), b"owner")
        await hs.maintain()
        assert lookup() == before
        assert store.one("SELECT COUNT(*) AS n FROM comment_visit_archives")["n"] == 0
    finally:
        store.close()


def test_archive_truncation_and_extra_stream_are_not_valid():
    data = pack(b"important")
    assert unpack(data) == b"important"
    for invalid in (data[:-1], data + data, b"", b"corrupt"):
        with pytest.raises(ValueError):
            unpack(invalid)


def test_offline_exclusive_compaction_and_reversible_legacy_rollback(settings):
    root = settings.runtime
    backup = root / "before.sqlite3.gz"
    with TestClient(create_app(settings)) as client:
        seed(client.app.state.store)
        with pytest.raises(BusinessAuthorityError):
            maintain(root, "archive", backup)
    assert not backup.exists()
    result = maintain(root, "archive", backup, compact=True)
    assert result["processed"]["comment_visits"] == 1
    assert result["backup_bytes"] < result["before"]
    with pytest.raises(ValueError):
        maintain(root, "restore", backup)
    with pytest.raises(ValueError):
        maintain(root, "prune", root / "not-allowed.sqlite3.gz")
    output = root / "replay.sqlite3"
    with gzip.open(backup, "rb") as saved, output.open("xb") as target:
        shutil.copyfileobj(saved, target)
    with closing(sqlite3.connect(output)) as restored:
        assert restored.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        original = restored.execute("SELECT * FROM browsing_comment_observations ORDER BY round_id").fetchall()
    reverted = maintain(root, "restore", root / "after.sqlite3.gz")
    assert reverted["processed"]["comment_visits"] == 1
    with acquire_business_writer(root), closing(sqlite3.connect(root / "studio.sqlite3")) as current:
        assert current.execute("SELECT * FROM browsing_comment_observations ORDER BY round_id").fetchall() == original
        assert current.execute("SELECT count(*) FROM comment_visit_archives").fetchone()[0] == 0
