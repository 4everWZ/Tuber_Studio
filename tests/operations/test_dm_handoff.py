"""Real queue and workflow, synthetic accounts, no platform traffic."""

import asyncio
import json
import time

import pytest

from tests.support.operations_helpers import browsing as browsing
from tests.support.operations_helpers import dm_finished, incoming


async def setup(browsing, monkeypatch):
    await browsing.set_enabled(True)
    svc, queue = browsing.messages, browsing.sends
    await svc.configure({"enabled": True, "auto_send": True})
    await svc.open()
    await queue.close()
    monkeypatch.setattr(queue, "start", lambda: None)
    monkeypatch.setattr(svc, "display_account_id", lambda: "100")
    monkeypatch.setattr(svc, "_processing_authorized", lambda: True)
    svc.store.set(f"message_inbox_cutoff:100:{svc.runtime.character['id']}", 0)
    return svc, queue, svc.store


async def test_handoff_rollback_mail_and_one_reassessment(browsing, monkeypatch):
    svc, queue, store = await setup(browsing, monkeypatch)
    original = queue.stage
    notices = []
    def broken(*args, **kwargs):
        original(*args, **kwargs)
        raise RuntimeError("private detail")
    def notified(letter):
        assert not store.db.in_transaction
        notices.append(queue.faults.letter(letter))
    monkeypatch.setattr(queue.faults, "notify", notified)
    monkeypatch.setattr(queue, "stage", broken)
    source = incoming(svc, account_id="100", text="周末的计划怎么样了？")
    identity = svc.enqueue("message", source, automatic=True, continuous=True)
    row = await dm_finished(svc, identity)
    assert row["status"] == "pending_review" and row["text"]
    assert not store.one("SELECT * FROM operation_send_queue WHERE channel='messages'")
    assert len(notices) == 1 and notices[0]["stage"] == "handoff"
    assert "private detail" not in str(notices[0])
    assert queue.faults.pending() == [{"id": notices[0]["id"]}]
    view = svc._draft_view(row)
    assert view["may_reconsider"] and view["handoff"]["state"] == "blocked"
    monkeypatch.setattr(queue, "stage", original)
    svc.reconsider(identity, row["updated_at"])
    with pytest.raises(ValueError):
        svc.reconsider(identity, row["updated_at"])
    await asyncio.wait_for(svc.queue.join(), 5)
    current = store.one("SELECT * FROM dm_drafts WHERE id=?", (identity,))
    assert not svc._draft_view(current)["may_reconsider"]
    assert json.loads(current["trigger_source"])["reconsidered_at"] >= row["updated_at"]
    assert store.one("SELECT COUNT(*) n FROM operation_send_queue WHERE channel='messages'")["n"] == 1
    assert not store.one("SELECT 1 FROM dm_attempts")
    await svc.close()


async def test_interrupted_queue_resumes_once_without_model_replay(browsing, monkeypatch):
    svc, queue, store = await setup(browsing, monkeypatch)
    original = queue.stage
    calls = []
    def interrupted(*args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("lost handoff")
        return original(*args, **kwargs)
    monkeypatch.setattr(queue, "stage", interrupted)
    source = incoming(svc, account_id="100")
    identity = svc.enqueue("message", source, automatic=True, continuous=True)
    await asyncio.wait_for(svc.queue.join(), 6)
    await svc.resume_pending()
    await svc.resume_pending()
    assert len(calls) == 2
    assert store.one("SELECT COUNT(*) n FROM operation_send_queue WHERE channel='messages'")["n"] == 1
    assert not store.one("SELECT 1 FROM dm_pending_transfer")
    draft = store.one("SELECT * FROM dm_drafts WHERE id=?", (identity,))
    assert svc._draft_view(draft)["handoff"]["state"] == "queue"
    assert not store.one("SELECT 1 FROM dm_attempts")
    await svc.close()


async def test_legacy_gap_rechecks_scope_and_delivery_history(browsing, monkeypatch):
    svc, queue, store = await setup(browsing, monkeypatch)
    source = incoming(svc, account_id="100")
    identity = svc.enqueue("message", source, automatic=True, continuous=True)
    row = await dm_finished(svc, identity)
    audit = json.loads(row["answer_check"])
    assert audit.pop("dm_delivery_route")["state"] == "queue"
    assert not svc._draft_view(row)["may_reconsider"]
    queue.withdraw("messages", identity)
    store.execute("UPDATE dm_drafts SET answer_check=? WHERE id=?", (json.dumps(audit), identity))
    old = store.one("SELECT * FROM dm_drafts WHERE id=?", (identity,))
    assert svc._draft_view(old)["may_reconsider"]
    store.execute("INSERT INTO dm_attempts(draft_id,status,started_at) VALUES(?,'uncertain',?)", (identity,time.time()))
    assert not svc._draft_view(old)["may_reconsider"]
    with pytest.raises(ValueError):
        svc.reconsider(identity, old["updated_at"])
    await svc.close()


async def test_authorization_revoked_during_generation_keeps_review_without_false_alarm(browsing, monkeypatch):
    svc, queue, store = await setup(browsing, monkeypatch)
    original = svc.runtime.generate_reply

    async def revoke(*args, **kwargs):
        response = await original(*args, **kwargs)
        await svc.configure({"enabled": True, "auto_send": False})
        return response

    monkeypatch.setattr(svc.runtime, "generate_reply", revoke)
    draft = svc.enqueue("message", incoming(svc, account_id="100"), automatic=True)
    row = await dm_finished(svc, draft)
    view = svc._draft_view(row)
    assert row["status"] == "pending_review" and view["handoff"]["state"] == "revoked"
    assert not view["may_reconsider"] and not queue.faults.pending()
    assert not store.one("SELECT 1 FROM operation_send_queue WHERE channel='messages'")
    await svc.close()
