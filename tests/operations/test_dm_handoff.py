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


async def _legacy_gap(svc, queue, store):
    source = incoming(svc, account_id="100", timestamp=time.time() - 86400)
    identity = svc.enqueue("message", source, automatic=True, continuous=True)
    row = await dm_finished(svc, identity)
    audit = json.loads(row["answer_check"])
    assert audit.pop("dm_delivery_route")["state"] == "queue"
    queue.withdraw("messages", identity)
    store.execute(
        "UPDATE dm_drafts SET answer_check=?,updated_at=?,text=? WHERE id=?",
        (json.dumps(audit), time.time() - 86300, "原稿只归档，不发送", identity),
    )
    return store.one("SELECT * FROM dm_drafts WHERE id=?", (identity,))


async def test_audited_same_character_revision_reconsidered_once_with_unrelated_uncertain(browsing, monkeypatch):
    svc, queue, store = await setup(browsing, monkeypatch)
    try:
        old = await _legacy_gap(svc, queue, store)
        current = store.save_character(store.character())
        assert current["version"] > old["character_version"]
        assert not svc._draft_view(old)["may_reconsider"]
        policy = svc.operations.configure({"enabled": True}, account_id="100", character=current)
        assert policy["epoch"] != json.loads(old["trigger_source"])["automatic_epoch"]
        token = svc.operations.reserve("100", current, "video-unknown", "comments")
        svc.operations.finish(token, "uncertain")
        await svc.resume_pending()
        assert not store.one("SELECT 1 FROM dm_reassessment_audit")
        assert svc._draft_view(old)["may_reconsider"]
        with pytest.raises(ValueError):
            svc.reconsider(old["id"], old["updated_at"] - 1)
        svc.reconsider(old["id"], old["updated_at"])
        queued = store.one("SELECT * FROM dm_drafts WHERE id=?", (old["id"],))
        assert queued["character_version"] == current["version"] and not queued["text"]
        with pytest.raises(ValueError):
            svc.reconsider(old["id"], old["updated_at"])
        await asyncio.wait_for(svc.queue.join(), 6)
        audit = store.one("SELECT * FROM dm_reassessment_audit WHERE draft_id=?", (old["id"],))
        assert audit["original_text"] == old["text"] and audit["original_check"] == old["answer_check"]
        assert audit["original_trigger"] == old["trigger_source"]
        assert audit["new_version"] == current["version"] and audit["epoch"] == policy["epoch"]
        assert store.one("SELECT text FROM dm_drafts WHERE id=?", (old["id"],))["text"] != old["text"]
        assert store.all("SELECT character_version,epoch FROM operation_send_queue WHERE channel='messages'") == [
            {"character_version": current["version"], "epoch": policy["epoch"]}
        ]
        assert svc.operations.get_attempt(token)["status"] == "uncertain"
        assert not store.one("SELECT 1 FROM dm_attempts")
        assert not queue.faults.pending()
    finally:
        await svc.close()


@pytest.mark.parametrize("case", ["same_recipient_uncertain", "operator", "revoked", "different_character"])
async def test_legacy_reassessment_rejects_unsafe_transition(browsing, monkeypatch, case):
    svc, queue, store = await setup(browsing, monkeypatch)
    try:
        old = await _legacy_gap(svc, queue, store)
        if case == "operator":
            store.execute(
                "INSERT INTO dm_operator_replies(platform,account_id,platform_user_id,message_id,content,sent_at,"
                "character_id) VALUES(?,?,?,?,?,?,?)",
                (old["platform"], "100", old["platform_user_id"], "manual", "接手", time.time(), old["character_id"]),
            )
        elif case == "same_recipient_uncertain":
            token = svc.operations.reserve("100", store.character(), "dm-unknown", "messages",
                                           recipient=old["platform_user_id"])
            svc.operations.finish(token, "uncertain")
        elif case == "different_character":
            other = store.save_character(store.character() | {"id": "other-role"})
            store.set("active_character", other["id"])
            svc.operations.configure({"enabled": True}, account_id="100", character=other)
        else:
            svc.operations.configure({"enabled": False})
        assert not svc._draft_view(old)["may_reconsider"]
        with pytest.raises(ValueError):
            svc.reconsider(old["id"], old["updated_at"])
        assert not store.one("SELECT 1 FROM dm_reassessment_audit")
        assert not store.one("SELECT 1 FROM operation_send_queue WHERE channel='messages'")
        assert store.one("SELECT text FROM dm_drafts WHERE id=?", (old["id"],))["text"] == old["text"]
    finally:
        await svc.close()


async def test_unclassified_requires_exact_original_and_explicit_recovery(browsing, monkeypatch):
    from tuber_studio.operations.channels.attachments import image_scope
    from tuber_studio.operations.channels.attachments.images import scope_key
    from tuber_studio.operations.channels.direct_messages.handoff import may_reconsider

    svc, queue, store = await setup(browsing, monkeypatch)
    try:
        old = await _legacy_gap(svc, queue, store)
        identity = old["id"]
        generation = store.one(
            "SELECT * FROM operation_continuations WHERE channel='generation.direct_message' AND entity_id GLOB ?",
            (f"dm:{identity}:*",),
        )
        text = json.loads(generation["current_output"])["spoken_text"]
        check = json.loads(old["answer_check"])
        check.setdefault("output", {})["visible_utf8_bytes"] = len(text.encode("utf-8"))
        store.execute("UPDATE operation_draft_dispositions SET protected=1,reason='legacy_unclassified',updated_at=? "
                      "WHERE channel='messages' AND draft_id=?", (old["updated_at"], str(identity)))
        store.execute("INSERT INTO operation_image_jobs(job_id,scope,request_key,material,status,created) "
                      "VALUES('fixture',?,'key','{}','gallery',?)", (scope_key(image_scope("messages", old)), time.time()))
        store.execute("UPDATE dm_drafts SET text=?,answer_check=?,image_ref=? WHERE id=?",
                      (text, json.dumps(check), json.dumps({"job_id": "fixture"}), identity))
        row = store.one("SELECT * FROM dm_drafts WHERE id=?", (identity,))
        assert may_reconsider(svc, row)
        assert not may_reconsider(svc, row, explicit=False)
        assert not may_reconsider(svc, row | {"text": "x" * len(text.encode("utf-8"))})
        store.execute("UPDATE operation_draft_dispositions SET reason='owner_review' WHERE channel='messages'")
        with pytest.raises(ValueError):
            svc.reconsider(identity, old["updated_at"])
        store.execute("UPDATE operation_draft_dispositions SET reason='legacy_unclassified' WHERE channel='messages'")
        svc.reconsider(identity, old["updated_at"])
        await asyncio.wait_for(svc.queue.join(), 6)
        assert store.one("SELECT COUNT(*) n FROM operation_continuations WHERE channel='generation.direct_message' "
                         "AND entity_id GLOB ?", (f"dm:{identity}:*",))["n"] == 2
        assert store.one("SELECT COUNT(*) n FROM operation_send_queue WHERE channel='messages'")["n"] == 1
        assert not store.one("SELECT 1 FROM dm_attempts")
    finally:
        await svc.close()
