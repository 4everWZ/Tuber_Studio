import json
import sqlite3
from types import SimpleNamespace
from uuid import uuid4

import pytest

from tests.support.agent_helpers import studio_tasks
from tuber_studio.agent.goals.followups import FOLLOWUP_SOURCE, previous_observation
from tuber_studio.agent.tasks.history import TaskHistory
from tuber_studio.agent.tasks.task_archive import TaskArchive
from tuber_studio.core.store import Store, dump

ARCHIVE = TaskArchive()


def seed(tasks, status="completed", *, updated=1, plan=True, pending=False, unresolved=False):
    ARCHIVE.setup(tasks.store.db)
    task = tasks.create(str(uuid4()), "核对上次的公开资料")
    step = {
        "id": str(uuid4()), "revision": 1, "tool": "web_page", "approved": True,
        "arguments": {"web_fetch": "https://example.org"}, "approval": {"source": "owner"},
        "result": {"excerpt": "已核对", "raw": "合成资料" * 6000, "receipt": "original"},
    }
    if unresolved:
        step.pop("result")
    raw_plan = dump({"backend": "responses", "prior_goals": [], "draft": "候选" * 5000}) if plan else None
    tasks.store.execute(
        "UPDATE agent_tasks SET steps=?,plan=?,status=?,message=?,updated=?,pending_control=? WHERE id=?",
        (json.dumps([step], indent=2, ensure_ascii=False), raw_plan, status, "交付原文", updated,
         dump({"status": "cancelled"}) if pending else None, task["id"]),
    )
    return task["id"]


def process(store, action, *, limit=20):
    with store.db as db:
        db.execute("BEGIN IMMEDIATE")
        count = ARCHIVE.process(db, action, 10, limit)
        assert db.in_transaction
        return count


def test_task_archive_eligibility_lossless_old_version_restore_and_rollback(store):
    tasks = studio_tasks(store)
    first = seed(tasks)
    second = seed(tasks, "cancelled", plan=False, updated=2)
    for status in ("failed", "awaiting_approval", "waiting", "running", "queued", "paused", "scheduled", "needs_input"):
        seed(tasks, status)
    seed(tasks, pending=True)
    seed(tasks, unresolved=True)
    seed(tasks, updated=10)
    small = tasks.create(str(uuid4()), "短任务")
    store.execute("UPDATE agent_tasks SET updated=0,status='cancelled' WHERE id=?", (small["id"],))
    before = store.all("SELECT * FROM agent_tasks ORDER BY id")
    assert ARCHIVE.stats(store.db, 10)["eligible"] == 2
    with pytest.raises(RuntimeError), store.db as db:
        db.execute("BEGIN IMMEDIATE")
        assert ARCHIVE.process(db, "archive", 10, 1) == 1
        raise RuntimeError
    assert before == store.all("SELECT * FROM agent_tasks ORDER BY id")
    assert process(store, "archive", limit=1) == 1
    assert process(store, "archive") == 1
    assert process(store, "archive") == process(store, "prune") == 0
    totals = ARCHIVE.stats(store.db, 10)
    assert (totals["eligible"], totals["archived"], totals["prunable"]) == (0, 2, 0)
    assert 0 < totals["stored_bytes"] < totals["original_bytes"]
    for identity in (first, second):
        assert tasks.current(identity)["steps"][0]["result"]["receipt"] == "original"
        assert store.one("SELECT json_extract(steps,'$[0].tool') AS tool FROM agent_tasks WHERE id=?", (identity,)) == {
            "tool": "web_page"
        }
    snapshot = store.one("SELECT * FROM agent_tasks WHERE id=?", (first,))
    assert process(store, "restore") == 2
    assert tasks._decode(snapshot) == tasks.current(first)
    assert process(store, "restore") == 0
    assert before == store.all("SELECT * FROM agent_tasks ORDER BY id")


async def test_task_archive_restart_resteer_and_revoked_authority(store, tmp_path):
    tasks = studio_tasks(store)
    editable, revoked = seed(tasks), seed(tasks)
    original = tasks.current(editable)
    assert process(store, "archive") == 2
    path = tmp_path / "archived.sqlite3"
    db = sqlite3.connect(path)
    try:
        store.db.backup(db)
    finally:
        db.close()
    restored = Store(path, [])
    try:
        tasks = studio_tasks(restored)
        assert tasks.current(editable) == tasks.executable(editable) == original
        updated = await tasks.control(editable, 1, "steer", "请继续核对")
        assert updated["steps"] == original["steps"] and updated["revision"] == 2
        assert updated["plan"]["prior_goals"] == [original["goal"]]
        assert not tasks._save(original, status="failed")
        restored.set("browsing_discovery_account", {"account_id": "second"})
        assert tasks.current(revoked)["steps"][0]["approval"] == {"source": "owner"}
        assert tasks.executable(revoked) is None
        with pytest.raises(ValueError, match="授权已失效"):
            await tasks.control(revoked, 1, "steer", "继续")
        assert ARCHIVE.stats(restored.db, 10)["archived"] == 1
    finally:
        restored.close()


def test_task_archive_reads_for_poll_history_and_periodic_observations(store, monkeypatch):
    tasks = studio_tasks(store)
    identity = seed(tasks)
    tasks.workspace.promote(tasks.current(identity))
    store.execute("UPDATE agent_tasks SET source_key=? WHERE id=?", (FOLLOWUP_SOURCE, identity))
    task = tasks.current(identity)
    history = TaskHistory(SimpleNamespace(store=store, tasks=tasks))
    with store.db as db:
        tasks.workspace.record_delivery(db, task, "验收版原文")
    observation = previous_observation(store.db, identity)
    assert observation and observation[1]["web_page", "https://example.org"]["excerpt"] == "已核对"
    assert process(store, "archive") == 1
    assert previous_observation(store.db, identity) == observation
    assert tasks.current(identity) == task
    monkeypatch.setattr(tasks, "_decode", lambda row: pytest.fail("列表或成果检索解码了大步骤"))
    assert tasks.activity()[0]["status"] == "completed"
    assert history.candidates(f"{identity} r1 v1")[0]["artifact"]["edition"] == 1
    assert history.read(identity)["delivery"]["body"] == "验收版原文"


def test_corrupt_cold_receipt_fails_closed_and_never_overwrites_the_task(store):
    tasks = studio_tasks(store)
    identity = seed(tasks)
    assert process(store, "archive") == 1
    with pytest.raises(sqlite3.IntegrityError, match="还原"):
        store.execute("UPDATE agent_tasks SET status='queued' WHERE id=?", (identity,))
    store.execute("UPDATE agent_task_archives SET payload=? WHERE task_id=?", (b"invalid", identity))
    with pytest.raises(ValueError, match="归档"):
        tasks.current(identity)
    with pytest.raises(ValueError, match="归档"):
        process(store, "restore")
    assert tasks.activity()[0]["id"] == identity
    assert ARCHIVE.stats(store.db, 10)["archived"] == 1


def test_activity_rechecks_legacy_delivery_and_submitter_grant_before_and_after_archiving(store):
    tasks = studio_tasks(store)
    legacy = seed(tasks, plan=False)
    steps = tasks.current(legacy)["steps"]
    steps[0]["result"]["error"] = "回执无效"
    store.execute("UPDATE agent_tasks SET steps=? WHERE id=?", (dump(steps), legacy))
    pending = seed(tasks, "running", unresolved=True)
    tasks.tools["web_page"] = SimpleNamespace(review=None, checkpoint_submission=True)
    assert tasks.activity(identity=legacy)[0]["status"] == "failed"
    assert tasks.activity(identity=pending)[0]["status"] == "running"
    assert process(store, "archive") == 1
    store.set("browsing_discovery_account", {"account_id": "another"})
    for identity, expected in ((legacy, "failed"), (pending, "waiting")):
        assert tasks.activity(identity=identity)[0]["status"] == tasks.view(tasks.current(identity))["status"] == expected
