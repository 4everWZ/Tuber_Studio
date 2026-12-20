"""Cold comment visits retain their immutable source, identity and queue semantics."""

import json
import sqlite3
import time

import pytest

from tests.support.operations_helpers import BV, comment
from tests.support.operations_helpers import browsing as browsing
from tuber_studio.core.history_storage import MAX_BLOCK_BYTES
from tuber_studio.core.models import content_hash
from tuber_studio.operations.discovery.comments.cursor import enqueue_comment_visit
from tuber_studio.operations.kernel.event_archive import EventArchive, event_row, recent_event_rows


def _payload(identity, *, text="盐水里的鸡蛋从杯底一点点升起来，反复核对每种浓度和加盐顺序。", preview=False):
    return {
        "event_id": identity, "kind": "comment_visit", "account_id": "100", "character_id": "whale",
        "review_session_id": "preview" if preview else None, "type": 1, "resource_type": "video", "oid": 42,
        "bvid": BV, "root": "601", "parent": "601", "comment_id": "601", "sender_uid": 300,
        "sender_name": "匿名读者", "source_text": text, "resource_author_uid": "200", "visit_task_id": "task",
        "grouped_ids": ["602"], "extra_legacy": {"source": "old-schema"},
        "items": [comment(str(601 + index), "601") | {"content": text * 4, "attachments": [{"url": "mock"}]}
                  for index in range(16)],
    }


def _insert(db, identity, payload, *, timestamp=10, created_at=10, status="archived", kind="comment_visit", error=None):
    if isinstance(payload, dict):
        payload = json.dumps(payload, ensure_ascii=False, indent=2)
    db.execute("INSERT INTO browsing_events VALUES(?, '100', ?, '601', ?, ?, ?, ?, ?)",
               (identity, kind, timestamp, status, payload, error, created_at))
    return payload


@pytest.fixture
def archive_db():
    with sqlite3.connect(":memory:") as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("CREATE TABLE browsing_events(id TEXT PRIMARY KEY,account_id TEXT,kind TEXT,source_key TEXT,"
                   "timestamp REAL,status TEXT,payload TEXT,error TEXT,created_at REAL)")
        EventArchive().setup(db)
        yield db


def _process(db, action, *, cutoff=100, limit=10):
    with db:
        db.execute("BEGIN IMMEDIATE")
        return EventArchive().process(db, action, cutoff, limit)


def test_screened_rows_do_not_block_archiving_and_identity_is_unchanged(archive_db):
    db = archive_db
    with db:
        small = _insert(db, "tiny", {"items": [{"text": "短句"}]}, timestamp=1, created_at=1)
        original = _insert(db, "archived", _payload("archived"))
        # Every excluded scope or unresolved state retains the entire original payload.
        originals = {
            "new-created": _insert(db, "new-created", _payload("new-created"), created_at=101),
            "new-source": _insert(db, "new-source", _payload("new-source"), timestamp=101),
            "unknown-time": _insert(db, "unknown-time", _payload("unknown-time"), timestamp=0),
            "pending": _insert(db, "pending", _payload("pending"), status="received"),
            "checkpoint": _insert(db, "checkpoint", _payload("checkpoint"), status="checkpoint"),
            "private-review": _insert(db, "private-review", _payload("private-review", preview=True)),
            "unresolved": _insert(db, "unresolved", _payload("unresolved"), error='{"generation_continuation_id":"pending"}'),
            "notification": _insert(db, "notification", _payload("notification"), kind="reply"),
            "bad-json": _insert(db, "bad-json", "invalid"),
            "oversized": _insert(db, "oversized", json.dumps({"items": ["x" * MAX_BLOCK_BYTES]})),
        }
    initial = EventArchive().stats(db, 100)
    assert initial == {"eligible": 6, "archived": 0, "original_bytes": 0, "stored_bytes": 0, "prunable": 0}
    assert _process(db, "archive", limit=1) == 0
    assert EventArchive().stats(db, 100)["eligible"] == initial["eligible"] - 1
    assert _process(db, "archive", limit=10) == 1
    stats = EventArchive().stats(db, 100)
    assert stats["archived"] == 1 and not stats["eligible"]
    assert stats["original_bytes"] == len(original.encode())
    event = dict(db.execute("SELECT * FROM browsing_events WHERE id='archived'").fetchone())
    hot = json.loads(event["payload"])
    assert event | {"payload": None} == {"id": "archived", "account_id": "100", "kind": "comment_visit",
                                           "source_key": "601", "timestamp": 10, "status": "archived",
                                           "payload": None, "error": None, "created_at": 10}
    raw = json.loads(original)
    for key in raw.keys() - {"source_text", "items"}:
        assert hot[key] == raw[key]
    assert "source_text" not in hot and "items" not in hot
    assert len(event["payload"].encode()) + stats["stored_bytes"] < stats["original_bytes"]
    assert db.execute("SELECT payload FROM browsing_events WHERE id='tiny'").fetchone()[0] == small
    for identity, previous in originals.items():
        assert db.execute("SELECT payload FROM browsing_events WHERE id=?", (identity,)).fetchone()[0] == previous
    assert _process(db, "prune") == 0
    assert _process(db, "restore", limit=1) == 1
    assert db.execute("SELECT payload FROM browsing_events WHERE id='archived'").fetchone()[0] == original
    assert not EventArchive().stats(db, 100)["archived"]


def test_archive_and_restore_are_transactional_and_corrupt_cold_data_fails_closed(archive_db):
    db = archive_db
    with db:
        original = _insert(db, "event", _payload("event"))
    with pytest.raises(RuntimeError, match="interrupted"):
        with db:
            db.execute("BEGIN IMMEDIATE")
            assert EventArchive().process(db, "archive", 100, 1) == 1
            assert db.in_transaction
            raise RuntimeError("interrupted")
    assert db.execute("SELECT payload FROM browsing_events WHERE id='event'").fetchone()[0] == original
    assert EventArchive().stats(db, 100)["archived"] == 0
    assert _process(db, "archive") == 1
    for statement in ("UPDATE browsing_events SET status='received' WHERE id='event'",
                      "UPDATE browsing_events SET payload='{}' WHERE id='event'", "DELETE FROM browsing_events WHERE id='event'"):
        with pytest.raises(sqlite3.IntegrityError, match="先还原"):
            with db:
                db.execute(statement)
    with pytest.raises(RuntimeError, match="interrupted"):
        with db:
            db.execute("BEGIN IMMEDIATE")
            assert EventArchive().process(db, "restore", 100, 1) == 1
            raise RuntimeError("interrupted")
    assert EventArchive().stats(db, 100)["archived"] == 1
    with db:
        db.execute("UPDATE browsing_event_archive SET digest=? WHERE event_id='event'", (bytes(32),))
    hot = db.execute("SELECT payload FROM browsing_events WHERE id='event'").fetchone()[0]
    with pytest.raises(ValueError, match="校验失败"):
        _process(db, "restore")
    assert db.execute("SELECT payload FROM browsing_events WHERE id='event'").fetchone()[0] == hot
    assert EventArchive().stats(db, 100)["archived"] == 1


def test_reopened_database_restores_original_bytes_and_rescreens_changed_payloads(tmp_path):
    path = tmp_path / "events.sqlite3"
    db = sqlite3.connect(path)
    try:
        db.row_factory = sqlite3.Row
        db.execute("CREATE TABLE browsing_events(id TEXT PRIMARY KEY,account_id TEXT,kind TEXT,source_key TEXT,"
                   "timestamp REAL,status TEXT,payload TEXT,error TEXT,created_at REAL)")
        EventArchive().setup(db)
        with db:
            original = _insert(db, "old", _payload("old"))
            _insert(db, "small", {"items": [{"text": "短句"}]})
        assert _process(db, "archive") == 1
        assert EventArchive().stats(db, 100)["eligible"] == 0
    finally:
        db.close()

    db = sqlite3.connect(path)
    try:
        db.row_factory = sqlite3.Row
        EventArchive().setup(db)
        assert EventArchive().stats(db, 100)["archived"] == 1
        assert _process(db, "restore") == 1
        assert db.execute("SELECT payload FROM browsing_events WHERE id='old'").fetchone()[0] == original
        changed = json.dumps(_payload("small"), ensure_ascii=False)
        with db:
            db.execute("UPDATE browsing_events SET payload=? WHERE id='small'", (changed,))
        assert EventArchive().stats(db, 100)["eligible"] == 2
        assert _process(db, "archive") == 2
        assert _process(db, "restore") == 2
        assert db.execute("SELECT payload FROM browsing_events WHERE id='small'").fetchone()[0] == changed
    finally:
        db.close()


def test_historical_inbox_rehydrates_and_revisit_dedup_stays_terminal(browsing):
    store = browsing.store
    browsing.account = "100"
    character = browsing.runtime.character
    identity = "visit:" + content_hash(["100", character["id"], None, "42", "601"])
    payload = _payload(identity) | {"character_id": character["id"]}
    now = time.time()
    old = now - 8 * 86400
    with store.db:
        raw = _insert(store.db, identity, payload, timestamp=old, created_at=old)
        EventArchive().setup(store.db)
    assert _process(store.db, "archive", cutoff=now - 7 * 86400) == 1
    assert event_row(store, "100", character["id"], identity)["payload"] == raw
    for account, role, key in [("200", character["id"], identity), ("100", "other", identity),
                               ("100", character["id"], ""), ("100", character["id"], "missing")]:
        assert event_row(store, account, role, key) is None
    before, = [row for row in browsing.inbox()["items"] if row["id"] == identity]
    assert before["payload"] == json.loads(raw)
    assert before["status"] == "archived" and not browsing.adapter.sent
    row = {"account_id": "100", "character_id": character["id"], "character_version": character["version"],
           "preview": False, "config": {"review_session_id": None}}
    browsing.discovery.remember_account("100")
    metadata = {"bvid": BV, "aid": 42, "owner_uid": "200"}
    with store.db:
        enqueue_comment_visit(browsing, row, "task", metadata, [comment() | {"created_at": old}])
    assert store.one("SELECT count(*) AS n FROM browsing_events")["n"] == 1
    assert store.one("SELECT status FROM browsing_events WHERE id=?", (identity,))["status"] == "archived"
    assert not browsing.adapter.sent
    assert _process(store.db, "restore", cutoff=now) == 1
    assert store.one("SELECT payload FROM browsing_events WHERE id=?", (identity,))["payload"] == raw
    after, = [row for row in browsing.inbox()["items"] if row["id"] == identity]
    assert before == after

def test_scoped_recent_order_uses_index_and_exact_lookup_survives_paging(browsing):
    store = browsing.store
    with store.db as db:
        EventArchive().setup(db)
        for key in ("first", "second", "third"):
            _insert(db, key, _payload(key))
    sql = []
    store.db.set_trace_callback(sql.append)
    try:
        assert [row["id"] for row in recent_event_rows(store, "100", "whale", limit=2)] == ["third", "second"]
    finally:
        store.db.set_trace_callback(None)
    statement = next(line for line in sql if "FROM browsing_events e" in line)
    plan = [row["detail"] for row in store.all("EXPLAIN QUERY PLAN " + statement)]
    assert any("browsing_events_history_scope" in step for step in plan)
    assert not any("TEMP B-TREE" in step for step in plan)
    assert event_row(store, "100", "whale", "first")["id"] == "first"
