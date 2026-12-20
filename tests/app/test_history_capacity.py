"""Deterministic 30-day synthetic storage replay. Never accepts an existing database or credentials."""

import json
import math
import random
import sqlite3
import time
from types import SimpleNamespace
from uuid import UUID

import pytest

from tests.support.agent_helpers import studio_tasks
from tuber_studio.app import create_app, history_storage
from tuber_studio.core.history_storage import HistoryConfirmation, HistoryRequest
from tuber_studio.core.store import dump
from tuber_studio.operations.channels.comments.timeline import comment_activity, ensure_comment_timeline
from tuber_studio.operations.kernel.draft_governance import register_draft
from tuber_studio.operations.kernel.event_archive import event_row, recent_event_rows

DAY = 86400
START = 1704067200
PER_DAY = 100
ACCOUNT = "fixture"
BV = "BV1ab411c7mD"
COLD = {"agent_task_archives", "browsing_event_archive", "comment_visit_archives", "operation_draft_archives"}


def _sample(day, index):
    # Every record differs. Mix repeated conversation structure and non-repeating measurements.
    rng = random.Random(day * PER_DAY + index)
    items = [
        {"name": f"读者{n}", "text": f"样本 {n} 的读数为 {rng.randrange(10**8):08d}，待复查温度、时间和实验条件。"}
        for n in range(20)
    ]
    return {"items": items, "source_text": items[0]["text"]}


def _day(store, tasks, day):
    character = store.character()["id"]
    at = START + (day - 0.5) * DAY
    task = tasks.create(str(UUID(int=day)), "核对模拟读数")
    material = dump([_sample(day, n) for n in range(36)])
    step = {"id": "evidence", "revision": 1, "tool": "web_page", "approved": True, "arguments": {},
            "approval": {"source": "owner"}, "result": {"raw": material, "receipt": f"sample-{day}"}}
    rnd = f"fixture-{day:02d}"
    with store.db as db:
        db.execute("UPDATE agent_tasks SET status='completed',steps=?,updated=? WHERE id=?",
                   (dump([step]), at, task["id"]))
        db.execute("INSERT INTO browsing_rounds(id,account_id,character_id,character_version,status,preview,config,"
                   "created_at,updated_at) VALUES(?,?,?,1,'completed',0,'{}',?,?)", (rnd, ACCOUNT, character, at, at))
        for index in range(PER_DAY):
            comment = str(1000 + index)
            identity = f"{rnd}-{index:03d}"
            payload = _sample(day, index) | {
                "character_id": character, "account_id": ACCOUNT, "bvid": BV, "event_id": identity,
                "kind": "comment_visit", "comment_id": comment, "root": "21",
            }
            db.execute("INSERT INTO browsing_events VALUES(?,?,'comment_visit',?,?,'archived',?,NULL,?)",
                       (identity, ACCOUNT, comment, at, dump(payload), at))
            db.execute("INSERT INTO browsing_comment_observations VALUES(?,?,?,?,?,'comment_visit',?,?)",
                       (ACCOUNT, character, BV, "21", comment, rnd, at))
            if day == 1:
                db.execute("INSERT INTO browsing_comment_timeline VALUES(?,?,?,'21',?,'21','31','读者',?,?,NULL)",
                           (ACCOUNT, character, BV, comment, payload["source_text"], at))
        body = f"第 {day} 日，" + "继续核对每组实验条件和温度变化。" * 20
        for duplicate in (False, True):
            draft = db.execute(
                "INSERT INTO dynamic_posts(character_id,character_version,account_id,content,source_ids,sources,"
                "status,created_at,updated_at,content_hash,manual) VALUES(?,1,?,?,?,'[]','pending_review',?,?,?,0)",
                (character, ACCOUNT, body, dump([rnd]), at, at, rnd),
            ).lastrowid
            assert register_draft(db, "dynamics", draft, autonomous=True) is duplicate
        db.execute("UPDATE operation_draft_dispositions SET retired_at=? WHERE channel='dynamics' AND draft_id=?",
                   (at, str(draft)))
    return task["id"], material, draft, body


def _space(store):
    db = store.db
    busy, frames, checked = db.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
    assert not busy and frames == checked
    size = store.one("PRAGMA page_size")["page_size"]
    pages = store.one("PRAGMA page_count")["page_count"]
    free = store.one("PRAGMA freelist_count")["freelist_count"]
    # Name is a table for WITHOUT ROWID b-trees. Count separately allocated index objects only.
    usage = {"index": 0, "cold": 0, "other": 0}
    try:
        for name, total, kind in db.execute(
            "SELECT d.name,SUM(d.pgsize),s.type FROM dbstat d LEFT JOIN sqlite_schema s ON s.name=d.name "
            "GROUP BY d.name,s.type"
        ):
            usage["index" if kind == "index" else "cold" if name in COLD else "other"] += total
    except sqlite3.OperationalError as exc:
        if "no such table: dbstat" not in str(exc):
            raise
        usage = {"dbstat": "unavailable"}
    else:
        assert sum(usage.values()) <= size * (pages - free)
        usage["event_slack"] = db.execute(
            "SELECT SUM(unused) FROM dbstat WHERE name='browsing_events'"
        ).fetchone()[0]
    return dict(used=size * (pages - free), free=size * free, **usage)


def _p95(values):
    return round(sorted(values)[math.ceil(0.95 * len(values)) - 1], 3)


def _read_ms(call):
    durations = []
    for _ in range(100):
        start = time.perf_counter_ns()
        call()
        durations.append((time.perf_counter_ns() - start) / 1e6)
    return _p95(durations)


async def _apply(service, action, domain):
    preview = await service.preview(HistoryRequest(domain=domain, action=action), b"owner")
    return (await service.apply(HistoryConfirmation(token=preview.token, confirm=True), b"owner")).processed


@pytest.mark.parametrize("maintain", [False, True], ids=["unmaintained", "maintained"])
async def test_thirty_days(settings, monkeypatch, maintain):
    app = create_app(settings)
    store = app.state.store
    service = app.state.runtime.history_storage
    tasks = studio_tasks(store)
    character = store.character()["id"]
    clock = SimpleNamespace(time=lambda: now)
    monkeypatch.setattr(history_storage, "time", clock)
    now = START
    try:
        assert store.one("PRAGMA journal_mode")["journal_mode"] == "wal"
        ensure_comment_timeline(store)
        assert {m.id for m in service.registry.list_meta()} == {
            "agent_tasks", "archived_events", "comment_visits", "retired_drafts",
        }
        assert (await service.status()).hot_days == 7
        samples = {0: _space(store)}
        work_ms, wal, sentinels = [], [], {}
        for day in range(1, 31):
            now = START + day * DAY
            sentinels[day] = _day(store, tasks, day)
            if maintain:
                start = time.perf_counter_ns()
                await service.maintain()
                work_ms.append((time.perf_counter_ns() - start) / 1e6)
                assert not service.error
            state = await service.status()
            assert not any(item.error for item in state.items)
            counts = {item.id: item.archived for item in state.items}
            aged = max(0, day - 7)
            expected = {
                "archived_events": aged * PER_DAY, "comment_visits": aged * PER_DAY,
                "agent_tasks": aged, "retired_drafts": day,
            }
            assert counts == (expected if maintain else dict.fromkeys(expected, 0))
            wal.append(state.wal_bytes)
            samples[day] = _space(store)
            assert samples[day]["free"] == state.reusable_bytes
            assert samples[day]["used"] + state.reusable_bytes == service.path.stat().st_size

        def rate(start, end):
            return round((samples[end]["used"] - samples[start]["used"]) * 1000 / ((end-start) * PER_DAY))
        if maintain:
            assert rate(7, 30) < rate(0, 7)
            assert all(0 < item.stored_bytes < item.original_bytes for item in state.items)
        latencies = {}
        for day in (1, 30):
            task, material, _, _ = sentinels[day]
            event_id = f"fixture-{day:02d}-000"

            def read_event():
                return event_row(store, ACCOUNT, character, event_id)
            assert json.loads(read_event()["payload"])["items"] == _sample(day, 0)["items"]
            assert event_row(store, ACCOUNT, "other", event_id) is None
            assert event_row(store, "other", character, event_id) is None
            latencies[f"event_day{day}"] = _read_ms(read_event)
            assert tasks.current(task)["steps"][0]["result"]["raw"] == material
            latencies[f"task_day{day}"] = _read_ms(lambda: tasks.current(task))
            at = START + (day - 1) * DAY

            def read_visits():
                return comment_activity(store, ACCOUNT, character, start=at, end=at + DAY,
                                        round_id=f"fixture-{day:02d}")
            assert read_visits()
            latencies[f"visits_day{day}"] = _read_ms(read_visits)
        events = recent_event_rows(store, ACCOUNT, character, limit=30 * PER_DAY)
        assert len(events) == 30 * PER_DAY
        assert json.loads(events[-1]["payload"])["items"] == _sample(1, 0)["items"]
        assert not recent_event_rows(store, "other", character)
        assert not recent_event_rows(store, ACCOUNT, "other")
        captured = []
        store.db.set_trace_callback(captured.append)
        try:
            assert len(recent_event_rows(store, ACCOUNT, character, limit=20)) == 20
        finally:
            store.db.set_trace_callback(None)
        query = next(sql for sql in captured if "FROM browsing_events e" in sql)
        plan = [row["detail"] for row in store.all("EXPLAIN QUERY PLAN " + query)]
        latencies["recent_events_20"] = _read_ms(lambda: recent_event_rows(store, ACCOUNT, character, limit=20))
        compact = settings.runtime / "isolated-vacuum.sqlite3"
        store.execute("VACUUM INTO ?", (str(compact),))
        compact_size = compact.stat().st_size
        compact.unlink()
        print(json.dumps({
            "plan": plan, "vacuum_size": compact_size,
            "maintenance": maintain, "sqlite": sqlite3.sqlite_version, "days": {d: samples[d] for d in (0, 7, 14, 21, 30)},
            "wal_max": max(wal), "wal_last": wal[-1], "bytes_per_1000": [rate(0, 7), rate(7, 30), rate(0, 30)],
            "p95_ms": latencies, "maintenance_p95_ms": _p95(work_ms) if work_ms else None,
            "archives": {i.id: [i.archived, i.original_bytes, i.stored_bytes] for i in state.items},
        }))
        if maintain:
            first = sentinels[1][0]
            service.registry.set_enabled("archived_events", False)
            assert event_row(store, ACCOUNT, character, events[-1]["id"]) == events[-1]
            assert event_row(store, "other", character, events[-1]["id"]) is None
            service.registry.set_enabled("archived_events", True)
            assert tasks.executable(first) is not None
            store.set("browsing_discovery_account", {"account_id": "other"})
            assert tasks.executable(first) is None
            assert not recent_event_rows(store, "other", character)
            assert await _apply(service, "prune", "retired_drafts") == 23
            assert await _apply(service, "restore", "retired_drafts") == 7
            for day, (_, _, identity, body) in sentinels.items():
                saved = store.one("SELECT content FROM dynamic_posts WHERE id=?", (identity,))
                assert saved["content"] == (body if day > 23 else "")
            assert await _apply(service, "prune", "comment_visits") == 2300
            assert not comment_activity(store, ACCOUNT, character, start=START, end=START + DAY, round_id="fixture-01")
            assert store.one("SELECT count(*) n FROM browsing_comment_timeline")["n"] == PER_DAY
            assert await _apply(service, "restore", "agent_tasks") == 23
            assert tasks.executable(first) is None
            assert await _apply(service, "restore", "archived_events") == 2300
            assert recent_event_rows(store, ACCOUNT, character, limit=30 * PER_DAY) == events
            assert not store.one("SELECT 1 FROM operation_draft_archives")
        assert store.one("PRAGMA integrity_check")["integrity_check"] == "ok"
    finally:
        store.close()
