import asyncio
import json

import pytest

from tests.support.operations_helpers import BV, batch_plan_wire, finished, model_packet, wait_for_sends
from tests.support.operations_helpers import browsing as browsing
from tuber_studio.core.turns import operation_lane


async def enable_comment_choices(browsing, monkeypatch, *, automatic=False, videos=(BV,)):
    await browsing.configure({
        "sources": ["specified"], "watch_videos": list(videos), "discovery_enabled": True,
        "top_level_enabled": True, "top_level_auto_publish": True,
        "reply_enabled": True, "reply_auto_publish": automatic,
        "recent_sample_limit": 0, "max_replies_per_video": 0, "recipient_cooldown_seconds": 0,
    })
    browsing.bilibili_account.credentials = {"sessdata": "test", "csrf": "test"}
    await browsing.set_enabled(True)
    original = browsing.runtime.operation_llm.generate_json
    mode = {"action": "comments"}
    calls = []

    async def choose(messages, schema, *, max_tokens):
        calls.append((schema["title"], operation_lane.get()))
        if schema["title"] == "CandidateBatchPlan":
            candidates = model_packet(messages[-1]["content"])["candidates"]
            return batch_plan_wire([
                {"bvid": item["bvid"], "action": mode["action"], "explanation": "先看看评论里大家用了多少盐，再接着聊"}
                for item in candidates
            ])
        return await original(messages, schema, max_tokens=max_tokens)

    monkeypatch.setattr(browsing.runtime.operation_llm, "generate_json", choose)
    return mode, calls


def comment(identity="601", root="601"):
    return {"comment_id": identity, "thread_id": root, "platform_user_id": "300",
            "display_name": "邻居", "content": "盐水浮鸡蛋要准备多少盐？"}


def attach_comment_source(browsing, monkeypatch):
    item = comment()

    async def fetch(video, max_pages=1):
        return {"items": [item]}

    async def read_reply(target):
        return {"author_uid": "300", "text": item["content"]}

    async def read_thread(target):
        return {
            "target": target,
            "source": {"comment_id": item["comment_id"], "author_uid": item["platform_user_id"], "text": item["content"]},
            "items": [item],
        }

    monkeypatch.setattr(browsing.adapter, "fetch", fetch)
    monkeypatch.setattr(browsing.adapter, "read_video_reply", read_reply, raising=False)
    monkeypatch.setattr(browsing.adapter, "read_video_thread", read_thread, raising=False)


def forbid_video_content(browsing, monkeypatch):
    async def forbidden(*args, **kwargs):
        raise AssertionError("A comment-only task must not read captions/frames or start video processing")

    monkeypatch.setattr(browsing, "_prepare_evidence", forbidden)
    monkeypatch.setattr(browsing.adapter, "subtitles", forbidden)


async def finish_comment_round(browsing):
    row = await finished(browsing, automatic=True, video_only=True)
    assert row["status"] == "completed"
    await wait_for_sends(browsing)
    return row


@pytest.mark.parametrize("automatic", [False, True])
async def test_new_video_can_go_straight_to_real_comments_without_watch_main_reply_or_preference(browsing, monkeypatch, automatic):
    _, calls = await enable_comment_choices(browsing, monkeypatch, automatic=automatic)
    attach_comment_source(browsing, monkeypatch)
    forbid_video_content(browsing, monkeypatch)
    row = await finish_comment_round(browsing)
    assert row["status"] == "completed" and row["metrics"]["failures"] == 0
    assert not browsing.store.all("SELECT * FROM browsing_watch_starts")
    assert not browsing.store.all("SELECT * FROM browsing_video_progress")
    assert not browsing.store.all("SELECT * FROM browsing_read_progress")
    intents = browsing.intents()
    assert len(intents) == 1 and intents[0]["kind"] == "reply_public"
    assert intents[0]["target"]["parent"] == "601"
    assert intents[0]["material_keys"] == [] and intents[0]["evidence"] == ["public:601"]
    assert intents[0]["status"] == ("published" if automatic else "pending_review")
    assert calls == [("CandidateBatchPlan", "background"), ("ResponseDecision", "background")]
    task = browsing.tasks(round_id=row["id"])[0]
    assert task["reason"] == "先看看评论里大家用了多少盐，再接着聊"
    assert task["task_kind"] == "comment_visit" and "video_preference" not in task
    if not automatic:
        browsing.review(intents[0]["id"], "approve")
        assert (await browsing.publish(intents[0]["id"]))["status"] == "published"
    assert len(browsing.adapter.sent) == 1


async def test_full_watch_quota_does_not_block_new_video_comments_and_later_watch_counts_its_first_start(browsing, monkeypatch):
    mode, _ = await enable_comment_choices(browsing, monkeypatch)
    await browsing.configure({"daily_watch_limit": 1})
    assert browsing.repo.quotas.start_watch("other-task", "100", "whale", "BV1xx411c7mD", 1)
    attach_comment_source(browsing, monkeypatch)
    first = await finish_comment_round(browsing)
    assert first["status"] == "completed" and len(browsing.intents()) == 1
    assert not browsing.repo.content_progress(first, BV)
    assert not browsing.store.one("SELECT task_id FROM browsing_watch_starts WHERE bvid=?", (BV,))
    await browsing.configure({"daily_watch_limit": 0})
    mode["action"] = "watch"
    second = await finished(browsing, automatic=True, video_only=True)
    assert second["status"] == "completed"
    assert len(browsing.store.all("SELECT task_id FROM browsing_watch_starts WHERE bvid=?", (BV,))) == 1
    assert browsing.repo.content_progress(second, BV)
    assert len([intent for intent in browsing.intents() if intent["kind"] == "top_level"]) == 1


async def test_comment_only_round_reads_one_newest_page_and_keeps_old_cursor(browsing, monkeypatch):
    await enable_comment_choices(browsing, monkeypatch)
    forbid_video_content(browsing, monkeypatch)
    phase, reads = 1, []

    async def fetch(video, max_pages=1, *, start_page=1, newest=False):
        reads.append((start_page, newest))
        if newest:
            return {"items": [comment()] if phase == 1 else [comment(), comment("602", "602")]}
        return {"items": [comment()] if phase == 1 else [comment("603", "603")], "next_page": start_page + 1}

    monkeypatch.setattr(browsing.adapter, "fetch", fetch)
    first = await finish_comment_round(browsing)
    key = "browsing_comment_page:100:whale:" + BV
    assert first["status"] == "completed" and browsing.store.get(key) is None
    browsing.repo.recover()
    phase = 2
    second = await finish_comment_round(browsing)
    assert second["status"] == "completed" and browsing.store.get(key) is None
    assert reads == [(1, True), (1, True)]
    assert {intent["target"]["parent"] for intent in browsing.intents()} == {"601", "602"}
    assert not browsing.store.all("SELECT * FROM browsing_video_progress")
    assert not browsing.store.all("SELECT * FROM browsing_watch_starts")


async def test_disabled_comment_permission_does_not_read_or_prepare_an_old_comment_task(browsing, monkeypatch):
    await enable_comment_choices(browsing, monkeypatch)
    await browsing.configure({"reply_enabled": False})
    forbid_video_content(browsing, monkeypatch)

    async def forbidden(*args, **kwargs):
        raise AssertionError("Disabled comments must not read metadata or comment pages")

    monkeypatch.setattr(browsing.adapter, "video_metadata", forbidden)
    monkeypatch.setattr(browsing.adapter, "fetch", forbidden)
    config = browsing.effective() | {"autonomous_batch": True}
    row, _ = browsing.repo.create_round("100", browsing.runtime.character, config, browsing.operations.policy()["epoch"], False)
    await browsing._process_discovery_video(row, {"bvid": BV, "task_kind": "comment_visit"}, {"prepared": 0, "failures": 0}, asyncio.Semaphore(1))
    assert {task["status"] for task in browsing.tasks(round_id=row["id"])} == {"comments_checked"}
    assert not browsing.store.all("SELECT * FROM browsing_watch_starts")
    assert not browsing.store.all("SELECT * FROM browsing_video_progress")


async def test_manual_reread_keeps_comment_only_task_kind_and_does_not_start_watching(browsing, monkeypatch):
    await enable_comment_choices(browsing, monkeypatch)
    attach_comment_source(browsing, monkeypatch)
    forbid_video_content(browsing, monkeypatch)
    row = await finish_comment_round(browsing)
    task = browsing.tasks(round_id=row["id"])[0]
    browsing.store.execute("DELETE FROM browsing_intents")
    browsing.store.execute("DELETE FROM browsing_comment_progress")
    await browsing.set_enabled(False)
    result = await browsing.reread(task["id"])
    child = browsing.active.get(result["id"])
    if child:
        await child
    assert browsing.repo.round(result["id"])["status"] == "completed"
    assert not browsing.store.all("SELECT * FROM browsing_watch_starts")
    assert not browsing.store.all("SELECT * FROM browsing_video_progress")
    assert {intent["kind"] for intent in browsing.intents()} == {"reply_public"}
    decision = json.loads(browsing.store.one("SELECT decision FROM browsing_comment_progress")["decision"])
    restored_task = browsing.tasks(round_id=result["id"])[0]
    assert decision["explanation"] and restored_task["reason"] == decision["explanation"]


async def test_comment_visit_reuses_existing_material_without_changing_viewing_decision_or_preference(browsing, monkeypatch):
    mode, calls = await enable_comment_choices(browsing, monkeypatch)
    mode["action"] = "watch"
    first = await finished(browsing, automatic=True, video_only=True)
    assert first["status"] == "completed"
    before = browsing.store.one("SELECT * FROM browsing_video_progress WHERE bvid=?", (BV,))
    assert before["main_decision"]
    watches = browsing.store.all("SELECT * FROM browsing_watch_starts")
    attach_comment_source(browsing, monkeypatch)
    forbid_video_content(browsing, monkeypatch)

    async def forbidden_metadata(*args):
        raise AssertionError("Retained material already supplies the video's verified identity")

    monkeypatch.setattr(browsing.adapter, "video_metadata", forbidden_metadata)
    mode["action"] = "comments"
    calls.clear()
    second = await finish_comment_round(browsing)
    assert second["status"] == "completed"
    assert browsing.store.one("SELECT * FROM browsing_video_progress WHERE bvid=?", (BV,)) == before
    assert browsing.store.all("SELECT * FROM browsing_watch_starts") == watches
    assert calls == [("CandidateBatchPlan", "background"), ("ResponseDecision", "background")]
    assert len([intent for intent in browsing.intents() if intent["kind"] == "top_level"]) == 1
    reply = next(intent for intent in browsing.intents() if intent["kind"] == "reply_public")
    assert reply["material_keys"] and reply["evidence"] == ["public:601"]


async def test_comment_only_agent_can_wait_without_inventing_video_content_or_main_decision(browsing, monkeypatch):
    await enable_comment_choices(browsing, monkeypatch)
    attach_comment_source(browsing, monkeypatch)
    forbid_video_content(browsing, monkeypatch)
    original = browsing.runtime.operation_llm.generate_json

    async def wait(messages, schema, *, max_tokens):
        if schema["title"] == "ResponseDecision":
            return {"action": "wait", "reason": "insufficient_evidence", "text": "", "evidence_ids": [],
                    "explanation": "对方还没说盐水比例，等这层补充再聊"}
        return await original(messages, schema, max_tokens=max_tokens)

    monkeypatch.setattr(browsing.runtime.operation_llm, "generate_json", wait)
    row = await finish_comment_round(browsing)
    assert row["status"] == "completed" and not browsing.intents()
    decision = browsing.store.one("SELECT decision FROM browsing_comment_progress")
    assert decision and '"action": "wait"' in decision["decision"]
    assert not browsing.store.all("SELECT * FROM browsing_video_progress")
    assert not browsing.store.all("SELECT * FROM browsing_watch_starts")


@pytest.mark.parametrize("kind", ["comment_visit", "reply"])
async def test_due_comment_wait_reconsiders_same_source(browsing, monkeypatch, kind):
    await enable_comment_choices(browsing, monkeypatch, automatic=kind == "reply")
    attach_comment_source(browsing, monkeypatch)
    forbid_video_content(browsing, monkeypatch)
    original = browsing.runtime.operation_llm.generate_json
    calls = []

    async def decide(messages, schema, *, max_tokens):
        if schema["title"] != "ResponseDecision":
            return await original(messages, schema, max_tokens=max_tokens)
        calls.append(schema["title"])
        if len(calls) == 3 and kind == "reply":
            return await original(messages, schema, max_tokens=max_tokens)
        action, reason = ("wait", "cooldown") if len(calls) < 3 else ("skip", "no_interest")
        return {"action": action, "reason": reason, "explanation": "保留原判断", "text": ""}

    def event():
        return browsing.store.one("SELECT status,error FROM browsing_events WHERE kind=?", (kind,))

    def progress():
        return json.loads(browsing.store.one("SELECT decision FROM browsing_comment_progress")["decision"])

    monkeypatch.setattr(browsing.runtime.operation_llm, "generate_json", decide)
    if kind == "comment_visit":
        await finish_comment_round(browsing)
    else:
        original_thread = browsing.adapter.read_public_thread

        async def read_public_thread(event):
            result = await original_thread(event)
            return result | {"items": [
                {"comment_id": "501", "thread_id": "501", "platform_user_id": "100", "content": "这组实验有意思。"},
                {"comment_id": "502", "thread_id": "501", "platform_user_id": "300", "parent_comment_id": "501",
                 "content": result["source"]["text"]},
            ]}

        monkeypatch.setattr(browsing.adapter, "read_public_thread", read_public_thread)
        browsing.store.execute(
            "INSERT INTO browsing_events VALUES('notice','100','reply','502',1,'received',?,NULL,1)",
            (json.dumps({"resource_type": "video", "oid": "42", "root": "501", "comment_id": "502"}),),
        )
        await finished(browsing, automatic=True, interaction_only=True)
    generation = progress()["generation"]["id"]
    assert browsing.runtime.continuations.get(generation)["state"] == "deferred"
    for expected in (2, 3):
        browsing.repo.recover()
        before = event()
        assert before["status"] == "received" and json.loads(before["error"])["next_at"]
        await finished(browsing, automatic=True, interaction_only=True)
        assert len(calls) == expected - 1 and event() == before
        browsing.store.execute(
            "UPDATE browsing_events SET error=json_set(error,'$.next_at',?) WHERE kind=?",
            (browsing.runtime.continuations.get(generation)["updated_at"], kind),
        )
        await finished(browsing, automatic=True, interaction_only=True)
        assert len(calls) == expected
    assert event()["status"] == ("skipped" if kind == "comment_visit" else "drafted")
    assert progress()["action"] == ("skip" if kind == "comment_visit" else "reply_public")
    assert progress()["generation"]["id"] == generation
    saved = browsing.runtime.continuations.get(generation)
    assert saved["state"] == "completed"
    assert len({s["episode"] for s in saved["revisions"] if s["phase"] == "generation_model"}) == 3
    await wait_for_sends(browsing)
    await finished(browsing, automatic=True, interaction_only=True)
    await wait_for_sends(browsing)
    assert len(calls) == 3
    assert len(browsing.intents()) == len(browsing.adapter.sent) == (1 if kind == "reply" else 0)


async def test_invalid_comment_keeps_model_selection_reason_and_separate_validation_diagnostic(browsing, monkeypatch):
    await enable_comment_choices(browsing, monkeypatch)
    attach_comment_source(browsing, monkeypatch)
    forbid_video_content(browsing, monkeypatch)
    original = browsing.runtime.operation_llm.generate_json
    calls = []

    async def pause(messages, schema, *, max_tokens):
        calls.append(schema["title"])
        if schema["title"] == "ResponseDecision":
            return {"action": "reply_public", "reason": "specific_detail", "text": "先看 ref:1 盐水浓度有多少？",
                    "explanation": "想问清楚这层用的比例"}
        return await original(messages, schema, max_tokens=max_tokens)

    monkeypatch.setattr(browsing.runtime.operation_llm, "generate_json", pause)
    row = await finish_comment_round(browsing)
    task = browsing.tasks(round_id=row["id"])[0]
    assert task["status"] == "comments_checked"
    assert task["reason"] == "先看看评论里大家用了多少盐，再接着聊"
    diagnostic, = task["repetition_decisions"]
    assert diagnostic["state"] == "invalid" and diagnostic["continuation_id"]
    assert "ref:N" in diagnostic["feedback"]["message"]
    assert calls == ["CandidateBatchPlan", "ResponseDecision"]
    assert not browsing.intents() and not browsing.adapter.sent
    assert not browsing.store.all("SELECT * FROM browsing_video_progress")
    assert not browsing.store.all("SELECT * FROM browsing_watch_starts")


@pytest.mark.parametrize("taken_over", [False, True])
async def test_expired_comment_page_cannot_cancel_sibling_or_advance_cursor(browsing, monkeypatch, taken_over):
    other = "BV1xx411c7mD"
    await enable_comment_choices(browsing, monkeypatch, videos=(BV, other))
    original = browsing.adapter.video_metadata
    store = browsing.store

    async def metadata(video):
        return await original(video) | {"bvid": video, "aid": "242" if video == BV else "243"}

    async def page(row, bvid):
        if bvid == BV:
            task = store.one("SELECT id FROM browsing_tasks WHERE round_id=? AND bvid=?", (row["id"], BV))
            store.execute("UPDATE browsing_tasks SET lease_until=0 WHERE id=?", (task["id"],))
            if taken_over:
                browsing.repo.claim(task["id"], "replacement")
        return {"items": [comment()] if bvid == BV else [],
                "_scroll_progress": {"key": "cursor-" + bvid, "page": 1, "next_page": 2}}

    monkeypatch.setattr(browsing.adapter, "video_metadata", metadata)
    monkeypatch.setattr(browsing, "video_comment_context", page)
    row = await finished(browsing, automatic=True, video_only=True)
    assert row["status"] == "paused" and not row["error"]
    assert row["metrics"]["failures"] == 0 and row["metrics"]["late_results_rejected"] == 1
    assert store.get("cursor-" + BV, 1) == 1 and store.get("cursor-" + other, 1) == 2
    assert not browsing.intents()
    tasks = {t["bvid"]: t for t in store.all("SELECT * FROM browsing_tasks WHERE round_id=?", (row["id"],))}
    assert tasks[other]["status"] == "comments_checked"
    if taken_over:
        assert tasks[BV]["owner"] == "replacement" and tasks[BV]["status"] == "claimed"
    else:
        assert tasks[BV]["status"] == "paused"

        async def next_page(row, bvid):
            assert bvid == BV
            return {"items": [], "_scroll_progress": {"key": "cursor-" + bvid, "page": 1, "next_page": 2}}

        monkeypatch.setattr(browsing, "video_comment_context", next_page)
        resumed = await finish_comment_round(browsing)
        assert resumed["id"] == row["id"] and store.get("cursor-" + BV, 1) == 2
