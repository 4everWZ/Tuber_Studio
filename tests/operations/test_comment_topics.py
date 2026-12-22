"""Main-comment topic identity across discovery, review, publication and restarts."""

import json

import pytest

from tests.support.operations_helpers import BV, finished, reply, round_row, stamp
from tests.support.operations_helpers import activity_service as activity_service
from tests.support.operations_helpers import browsing as browsing
from tuber_studio.infra.inference.responses_provider import FunctionCall, ResponseTurn
from tuber_studio.operations.activity import activity
from tuber_studio.operations.channels.attachments.attachments import image_scope
from tuber_studio.operations.channels.attachments.images import ImageScope
from tuber_studio.operations.discovery.sources import candidate_view
from tuber_studio.operations.kernel.comment_topics import can_consider_topic, topic_history
from tuber_studio.operations.kernel.control import canonical_intent
from tuber_studio.operations.kernel.models import CommentTopic, ResponseDecision

TARGET = {"type": 1, "oid": "42", "bvid": BV, "root": "0", "parent": "0"}
CLIPS = [
    ("盐水里鸡蛋浮起来了", "浮力还真能把鸡蛋托起来！"),
    ("片尾的猫按下了录制键", "所以这期摄影师是猫吗？"),
    ("换回淡水后鸡蛋又沉了", "换回淡水就沉了，还是密度在起作用。"),
]


def submission(index, previous="", relation="independent"):
    quote, body = CLIPS[index]
    return ResponseDecision(
        action="reply_public", reason="specific_detail", text=body, evidence_ids=[str(index)],
        topic=CommentTopic(relation=relation, reason=quote, previous_intent_id=previous, quote=quote),
    )


@pytest.fixture
async def session(browsing):
    await browsing.configure({"max_replies_per_video": 0, "recipient_cooldown_seconds": 0})
    await browsing.preflight(for_automation=False)
    row, _ = browsing.repo.create_round("100", browsing.runtime.character, browsing.policy(), 0, True)
    segments = [
        {"id": str(i), "start": i * 10, "end": (i + 1) * 10, "text": quote}
        for i, (quote, _) in enumerate(CLIPS)
    ]
    material = {
        "metadata": await browsing.adapter.video_metadata(BV), "coverage": "all_available_cc",
        "parts": [{"cid": "11", "segments": segments, "coverage": {"complete": True}}],
    }
    key, _ = await browsing.evidence._store(material)

    def create(decision, **kwargs):
        return browsing.publication._intent(
            row, "top_level", TARGET, decision, [key], decision.evidence_ids, **kwargs,
        )

    return row, material, create


async def publish(browsing, draft):
    browsing.review(draft["id"], "approve")
    result = await browsing.publish(draft["id"])
    assert result["status"] == "published"


async def test_observed_account_root_is_context_but_never_a_character_topic(browsing, session):
    from tuber_studio.operations.channels.comments.timeline import comment_thread, observe_thread
    from tuber_studio.operations.kernel.comment_topics import verify_topic_copy

    row, _, create = session
    draft = create(submission(0))
    note = {"comment_id": "700", "thread_id": "700", "platform_user_id": "100", "content": "我也试过淡盐水"}
    with browsing.store.db:
        observe_thread(browsing.store, row | {"preview": False}, BV, [note], via="comment_visit")
    history = topic_history(browsing, row, BV)
    manual, = [entry for entry in history if entry["status"] == "same_account"]
    assert manual["text"] == note["content"] and not manual["intent_id"] and not manual["grounded"]
    assert not can_consider_topic([manual], {"items": []}, "100")
    assert not topic_history(browsing, row | {"character_id": "other"}, BV)
    assert not topic_history(browsing, row | {"account_id": "101"}, BV)
    thread = comment_thread(browsing.store, BV, "700", account_id="100", character_id=row["character_id"])
    assert thread["comments"][0]["publication"] == "same_account"
    with pytest.raises(ValueError, match="同账号主评"):
        verify_topic_copy(browsing, draft)
    assert not browsing.adapter.sent


async def test_revisit_requires_a_tool_and_binds_the_new_topic_to_the_original_segment(browsing, session, monkeypatch):
    row, material, create = session
    first = create(submission(0))
    assert first["source_key"] == canonical_intent("bilibili", BV, "top-level", row["character_id"])
    await publish(browsing, first)
    browsing.repo.recover()
    assert candidate_view(browsing, row, {"bvid": BV})["already_commented"]
    context = {"items": [{"comment_id": "900", "platform_user_id": row["account_id"]}]}
    assert can_consider_topic(topic_history(browsing, row, BV), context, row["account_id"])
    reference = submission(1, first["id"])
    calls = []

    async def respond(input, *, tools, tool_choice, **kwargs):
        calls.append((input, tools, tool_choice))
        return ResponseTurn("reply", (FunctionCall(
            "call", "submit_video_comment", {"content": reference.text, "topic": reference.topic.model_dump()},
        ),), "", {})

    monkeypatch.setattr(browsing.runtime.operation_llm, "create", respond)
    decision = await browsing.decisions._response(
        row, material, context, {"0", "1", "2"}, "top_level", {"lock_wait_seconds": 0},
    )
    (packet, tools, choice), = calls
    assert "submit_video_comment" in {tool["name"] for tool in tools}
    assert choice == "required"
    assert first["id"] in str(packet) and CLIPS[0][1] in str(packet)
    assert decision.topic == reference.topic
    second = create(decision)
    assert second["source_key"] != first["source_key"]
    assert second["target"]["topic"]["evidence_id"] == "1"
    assert second["kind"] == "top_level"
    assert image_scope("browsing", first) != image_scope("browsing", second)
    assert ImageScope.model_validate(image_scope("browsing", second)).permits_decision()
    assert not create(decision)
    assert len({r["topic_id"] for r in browsing.store.all("SELECT topic_id FROM browsing_comment_topics")}) == 2


def test_video_image_scope_accepts_old_roots_but_no_arbitrary_extension_or_floor():
    def allowed(target, extra):
        source = json.dumps([1, *ImageScope.video_source(target), *extra])
        return ImageScope(channel="comment", source_id=source, account_id="1", character_id="whale").permits_decision()

    assert allowed(TARGET, [])
    assert not allowed(TARGET, ["not-an-anchor"])
    assert not allowed(TARGET | {"root": "5", "parent": "5"}, ["a" * 64])


async def test_planning_tracks_pending_work_without_sharing_unpublished_text(browsing, session):
    row, material, create = session
    first = submission(0)
    create(first)
    browsing.repo.save_content_progress(row, material, [])
    browsing.repo.save_main_decision(row, BV, first)
    candidate = candidate_view(browsing, row, {"bvid": BV})
    assert candidate["already_commented"]
    assert candidate["main_decision"]["action"] == "reply_public"
    assert candidate["topic_history"][0]["status"] == "pending_review"
    assert first.text not in str(candidate)
    assert not create(submission(1, "other"))


def test_activity_links_each_root_to_its_own_reason_and_receipt_including_delegation(activity_service):
    service = activity_service
    row = round_row(service)
    for number, (quote, _) in enumerate(CLIPS[:2], 1):
        identity = str(number)
        reply(service, row, identity, stamp("2026-11-07T04:00:00+00:00"), kind="top_level")
        target = TARGET | {"topic": {"reason": quote}}
        if number == 2:
            target["delegation_id"] = "one-time"
        service.store.execute(
            "UPDATE browsing_intents SET target=?,round_id=?,source_pipeline=? WHERE id=?",
            (json.dumps(target), target.get("delegation_id", row["id"]), "manual" if number == 2 else "discovery", identity),
        )
    result = activity(service, day="2026-11-07", kind="comments")
    by_id = {item["receipt"]["rpid"]: item for item in result["items"]}
    assert set(by_id) == {"1", "2"}
    for identity, item in by_id.items():
        assert item["reason"] == CLIPS[int(identity) - 1][0]
        assert item["thread"]["root_id"] == identity
    assert by_id["2"]["source_pipeline"] == "manual"


async def test_independence_must_survive_rewording_anchor_scope_and_previous_checks(browsing, session):
    row, _, create = session
    root = create(submission(0))
    await publish(browsing, root)
    previous = root["id"]
    for relation in ("same", "uncertain"):
        assert not create(submission(1, previous, relation))
    for relation in ("independent", "supplement"):
        paraphrase = submission(0, previous, relation)
        paraphrase.text = "蛋浮上去了！"
        assert not create(paraphrase)
        assert not create(submission(1, "stale", relation))
    forged = submission(1, previous)
    forged.topic.quote = "并不存在的原片材料"
    assert not create(forged)
    assert not can_consider_topic(topic_history(browsing, row, BV), {
        "items": [{"comment_id": "123", "platform_user_id": "100"}],
    }, "100")
    assert not topic_history(browsing, row | {"account_id": "200"}, BV)
    assert not topic_history(browsing, row | {"character_id": "other"}, BV)


@pytest.mark.parametrize("status", ["pending_review", "publish_uncertain", "rejected", "published"])
async def test_uncertain_or_unmapped_legacy_root_never_licenses_another_submission(browsing, session, status):
    row, _, create = session
    legacy = canonical_intent("bilibili", BV, "top-level", row["character_id"])
    browsing.store.execute(
        "INSERT INTO browsing_intents(id,account_id,character_id,kind,source_key,target,text,status,receipt) "
        "VALUES('old',?,?,'top_level',?,?,?,?,?)",
        (row["account_id"], row["character_id"], legacy, json.dumps(TARGET), "旧稿", status, '{"rpid":"34"}'),
    )
    history = topic_history(browsing, row, BV)
    assert not can_consider_topic(history, None, row["account_id"])
    if status != "published":
        assert "旧稿" not in str(history)
    assert not create(submission(1, "old"))
    assert not create(submission(2, "old", "supplement"))
    assert browsing.publication.source_intent(row, legacy)["id"] == "old"


async def test_supplement_uses_only_a_confirmed_root_and_cannot_recurse(browsing, session, monkeypatch):
    row, material, create = session
    first = create(submission(0))
    await publish(browsing, first)
    reply = create(submission(2, first["id"], "supplement"))
    assert reply["kind"] == "reply_public" and reply["target"]["root"] == reply["target"]["parent"] == "900"
    assert reply["target"]["source_text"] == first["text"]
    assert not create(submission(2, first["id"], "supplement"))

    async def read_source(target):
        return {"author_uid": row["account_id"], "text": first["text"]}

    monkeypatch.setattr(browsing.adapter, "read_video_reply", read_source, raising=False)
    await publish(browsing, reply)
    assert len(browsing.adapter.sent) == 2
    assert not create(submission(1, reply["id"], "supplement"))
    assert not create(submission(1, first["id"], "supplement"))
    assert not create(submission(2, first["id"]))
    assert len({r["topic_id"] for r in browsing.store.all("SELECT topic_id FROM browsing_comment_topics")}) == 1
    own = {"comment_id": "900", "platform_user_id": row["account_id"], "content": first["text"]}
    assert await browsing.decisions._reply_to_video_comment(row, material, None, set(), own, [own], {}) is None


async def test_supplement_rechecks_the_original_receipt_before_submission(browsing, session, monkeypatch):
    row, _, create = session
    first = create(submission(0))
    await publish(browsing, first)
    reply = create(submission(2, first["id"], "supplement"))

    async def read_source(target):
        browsing.store.execute("UPDATE browsing_intents SET receipt=NULL WHERE id=?", (first["id"],))
        return {"author_uid": row["account_id"], "text": first["text"]}

    monkeypatch.setattr(browsing.adapter, "read_video_reply", read_source, raising=False)
    browsing.review(reply["id"], "approve")
    with pytest.raises(ValueError, match="续谈"):
        await browsing.publish(reply["id"])
    assert len(browsing.adapter.sent) == 1


async def test_topic_race_rechecks_the_ledger_inside_the_insert_transaction(browsing, session, monkeypatch):
    row, _, create = session
    first = create(submission(0))
    await publish(browsing, first)
    decided = submission(1, first["id"])
    queue_image = browsing.publication.channels["queue_image"]
    winners = []

    def competing_writer(*args, **kwargs):
        # A second entry point commits after the model has compared the same snapshot.
        monkeypatch.setitem(browsing.publication.channels, "queue_image", queue_image)
        with browsing.store.db as db:
            db.execute("BEGIN IMMEDIATE")
            winners.append(create(decided, transaction_owned=True, source_pipeline="manual"))
        return None

    monkeypatch.setitem(browsing.publication.channels, "queue_image", competing_writer)
    assert not create(decided)
    assert winners[0] and len(topic_history(browsing, row, BV)) == 2


async def test_reread_of_published_comment_never_reuses_previous_main_decision_as_new(browsing):
    await finished(browsing, preview=True)
    first, = browsing.intents()
    await publish(browsing, first)
    result = await browsing.reread(browsing.tasks()[0]["id"])
    await browsing.active[result["id"]]
    assert [i["id"] for i in browsing.intents()] == [first["id"]]
    assert len(browsing.adapter.sent) == 1


async def test_changing_only_mention_or_editing_back_to_the_original_cannot_open_a_new_topic(browsing, session):
    _, _, create = session
    first = create(submission(0))
    await publish(browsing, first)

    duplicate = submission(1, first["id"])
    duplicate.text = first["text"] + " @同学"
    duplicate._mention_selection = {"mentions": [{
        "start": len(first["text"]) + 1, "end": len(duplicate.text), "name": "同学", "uid": "25",
    }]}
    assert not create(duplicate)

    second = create(submission(1, first["id"]))
    browsing.review(second["id"], "edit", first["text"])
    browsing.review(second["id"], "approve")
    with pytest.raises(ValueError, match="相同评论正文"):
        await browsing.publish(second["id"])
    assert len(browsing.adapter.sent) == 1
    assert len(browsing.store.all("SELECT token FROM account_writes")) == 1
