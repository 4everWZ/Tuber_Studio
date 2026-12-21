"""Inviting a participant requires a verified public event and a deliberate selection."""

import json
from types import SimpleNamespace

import pytest

from tests.support.operations_helpers import browsing as browsing
from tests.support.operations_helpers import service as service
from tuber_studio.infra.inference.responses_provider import (
    FunctionCall,
    IncompleteResponseOutput,
    ResponseTurn,
)
from tuber_studio.infra.platforms.bilibili.mentions import dynamic_contents
from tuber_studio.operations.channels.comments.timeline import observe_thread
from tuber_studio.operations.channels.dynamics.mention_intent import (
    bind_invitations,
    invitation_options,
    retained_selection,
    validate_dynamic_mentions,
)
from tuber_studio.operations.channels.dynamics.turns import DYNAMIC_DRAFT_TOOL
from tuber_studio.operations.channels.mentions import retained_mentions

RESOURCE = "BV00TEST1234"
SOURCE_ID = f"comment:{RESOURCE}:42:42"
AUTHOR = {"uid": "20", "name": "小林"}
SOURCE = {"id": SOURCE_ID, "type": "public_comment", "participants": [AUTHOR], "text": "尾巴像小扇子"}
INVITATION = {"source_id": SOURCE_ID, "label": "@小林", "uid": "20", "reason": "请她看看修补后的尾巴"}
CAPTION = "这条尾巴又能扇风了。@小林 这回像不像一把小扇子？"


def _setup(service, monkeypatch, tier):
    service.account.display_account_id = lambda: "100"
    service.account.credentials = {"sessdata": "test", "csrf": "test"}
    char = service._character()
    service.operations.configure({"enabled": True}, account_id="100", character=char)
    profile = {"tier": tier}

    def relation(character_id, platform, uid, *, account_id):
        assert (character_id, platform, account_id) == (char["id"], "bilibili", "100")
        return profile if uid == "20" else {"tier": "STRANGER"}

    monkeypatch.setattr(service.runtime.relationships, "view", relation)
    observe_thread(
        service.store, {"account_id": "100", "character_id": char["id"], "round_id": "read"}, RESOURCE,
        [{"comment_id": "42", "user_id": "20", "username": "小林", "text": SOURCE["text"]},
         {"comment_id": "52", "user_id": "21", "username": "小林", "text": "另一个人也叫小林"}],
        via="test",
    )
    return profile


@pytest.mark.parametrize("case", ["quote", "invite", "stranger", "swapped", "bad_reason", "unselected", "bad_uid"])
async def test_native_event_invitation_survives_only_with_a_verified_binding(browsing, monkeypatch, case):
    dynamics = browsing.dynamics
    profile = _setup(dynamics, monkeypatch, "STRANGER" if case == "stranger" else "FAMILIAR")
    sends, prompts = [], []
    monkeypatch.setattr(browsing.sends, "enqueue", lambda *args: sends.append(args))
    invitation = INVITATION.copy()
    if case == "swapped":
        invitation["uid"] = "21"
    if case == "bad_reason":
        invitation["reason"] = " "
    if case == "unselected":
        invitation["source_id"] = f"comment:{RESOURCE}:52:52"
    if case == "bad_uid":
        invitation["uid"] = "invalid"
    content = "看到 @小林 说尾巴像小扇子，我真的扇了两下。" if case == "quote" else CAPTION
    submission = {
        "content": content,
        "sources": [{"source_id": SOURCE_ID, "source_excerpt": SOURCE["text"], "caption_excerpt": "小扇子"}],
        "invitations": [] if case == "quote" else [invitation],
    }

    async def respond(inputs, **options):
        if any(t["name"] == "decide_dynamic_editorial" for t in options["tools"]):
            return ResponseTurn("editorial", (FunctionCall("ed-1", "decide_dynamic_editorial", {
                "decision": "draft", "reason": "聊聊修补后的小扇子尾巴",
                "source_ids": [SOURCE_ID], "angle": "修补后的尾巴又能扇风了",
                "opening_approach": "", "next_evaluation_seconds": 1800,
            }),), "", {})
        prompts.append(json.dumps(inputs, ensure_ascii=False))
        tool = next(t for t in options["tools"] if t["name"] == "submit_dynamic_draft")
        assert ("invitations" in tool["parameters"]["properties"]) == (case != "stranger")
        assert "pattern" not in json.dumps(tool["parameters"])
        return ResponseTurn("draft", (FunctionCall("draft-1", "submit_dynamic_draft", submission),), "", {})

    dynamics.runtime.operation_responses = SimpleNamespace(create=respond)
    automatic = case not in {"quote", "invite"}
    if automatic:
        await dynamics.set_policy({"enabled": True})
    decision = await dynamics.evaluate(manual=not automatic)
    assert len(prompts) == 1 and not sends
    assert ("可邀请参与话题的当事人" in prompts[0]) == (case != "stranger")
    assert "（UID 20）" not in prompts[0] and "（UID 21）" not in prompts[0]
    assert decision["post_id"], decision
    post = dynamics._post(decision["post_id"])
    assert post["content"] == content and post["source_ids"] == [SOURCE_ID]
    assert post["status"] == "pending_review"
    rich = dynamic_contents(content, post["mentions"])
    if case == "quote":
        assert post["mentions"] == [] and not post["error"]
        assert rich == [{"type": 1, "raw_text": content, "biz_id": ""}]
        validate_dynamic_mentions(dynamics, post)
    elif case == "invite":
        assert post["presentation"]["invitations"] == [INVITATION]
        assert [part["biz_id"] for part in rich if part["type"] == 2] == ["20"]
        validate_dynamic_mentions(dynamics, post)
        moved = dynamics.review(post["id"], "edit", text="刚才，" + content)
        assert moved["mentions"][0]["start"] == moved["content"].index("@小林")
        validate_dynamic_mentions(dynamics, moved)
        profile["tier"] = "STRANGER"
        with pytest.raises(ValueError, match="邀请"):
            validate_dynamic_mentions(dynamics, dynamics._post(post["id"]))
        removed = dynamics.review(post["id"], "edit", text="这条尾巴又能扇风了。")
        assert removed["mentions"] == removed["presentation"]["invitations"] == []
        validate_dynamic_mentions(dynamics, removed)
    else:
        assert post["mentions"] == [] and "邀请" in post["error"]
        assert post["presentation"]["requested_invitations"] == [invitation]
        assert dynamics.runtime.continuations.get(decision["generation_continuation_id"])["state"] == "awaiting_review"
        with pytest.raises(ValueError, match="邀请"):
            validate_dynamic_mentions(dynamics, post)
        cleared = dynamics.review(post["id"], "edit", mention_selection={"mentions": [], "pending_mentions": []})
        assert cleared["content"] == content and not cleared["presentation"]["mention_review"]
        validate_dynamic_mentions(dynamics, cleared)


def test_reply_receipt_is_scoped_to_the_active_account_and_the_real_recipient(service):
    character = service._character()
    reply = {
        "id": "reply:15", "type": "published_reply", "reply_account_uid": "100", "receipt_id": "95",
        "original_comment": {"id": "42"}, "original_author": AUTHOR,
        "participants": [{"uid": "21", "name": "小林"}],
    }
    request = INVITATION | {"source_id": reply["id"]}
    expected = {"source_id": reply["id"], "uid": "20", "label": "@小林"}
    assert invitation_options(service, [reply], "100", character) == [expected]
    assert not invitation_options(service, [reply], "101", character)
    assert not invitation_options(service, [reply | {"receipt_id": ""}], "100", character)
    assert not invitation_options(service, [reply | {"original_comment": {}}], "100", character)
    assert not invitation_options(service, [reply | {"reply_account_uid": "20"}], "20", character)
    mentions = bind_invitations(service, CAPTION, [request], [reply], "100", character)
    assert [item["uid"] for item in mentions] == ["20"]
    service.runtime.relationships = SimpleNamespace(view=lambda *args, **kwargs: {})
    assert not invitation_options(service, [reply], "100", character)


async def test_receipted_direct_exchange_can_enter_auto_queue_but_opt_out_stops_it(browsing, monkeypatch):
    dynamics = browsing.dynamics
    dynamics.account.display_account_id = lambda: "100"
    dynamics.account.credentials = {"sessdata": "test", "csrf": "test"}
    char = dynamics._character()
    dynamics.operations.configure({"enabled": True}, account_id="100", character=char)
    target = {
        "resource_type": "video", "bvid": RESOURCE, "root": "42", "parent": "42",
        "recipient": "20", "recipient_name": "小林", "source_text": SOURCE["text"],
    }
    dynamics.store.execute(
        "INSERT INTO browsing_intents(id,account_id,character_id,character_version,source_key,kind,status,text,"
        "target,receipt,updated_at) VALUES('reply20','100',?,?,'reply20','reply_public','published',?,?,?,1)",
        (char["id"], char["version"], "我来修修看", json.dumps(target), '{"rpid":"77"}'),
    )
    source_id = "reply:browsing:reply20"
    submission = {
        "content": CAPTION,
        "sources": [{"source_id": source_id, "source_excerpt": SOURCE["text"], "caption_excerpt": "小扇子"}],
        "invitations": [INVITATION | {"source_id": source_id}],
    }

    async def respond(inputs, **options):
        if any(t["name"] == "decide_dynamic_editorial" for t in options["tools"]):
            return ResponseTurn("editorial", (FunctionCall("ed-1", "decide_dynamic_editorial", {
                "decision": "draft", "reason": "接续修补尾巴的互动",
                "source_ids": [source_id], "angle": "修补后的尾巴又能扇风了",
                "opening_approach": "", "next_evaluation_seconds": 1800,
            }),), "", {})
        return ResponseTurn("draft", (FunctionCall("draft-1", "submit_dynamic_draft", submission),), "", {})

    sends = []
    monkeypatch.setattr(browsing.sends, "enqueue", lambda *args: sends.append(args))
    dynamics.runtime.operation_responses = SimpleNamespace(create=respond)
    await dynamics.set_policy({"enabled": True})
    decision = await dynamics.evaluate()
    assert sends == [("dynamics", decision["post_id"])], decision
    row = dynamics._post(decision["post_id"])
    assert row["mentions"][0]["uid"] == "20"
    validate_dynamic_mentions(dynamics, row)
    dynamics.runtime.relationships.apply_audience_opt_out(
        "100", char["id"], "bilibili", "20", enabled=False, source_id="comment:opt-out",
    )
    with pytest.raises(ValueError, match="邀请"):
        dynamics.review(row["id"], "approve")
    assert not dynamics._post(row["id"])["attempted_at"]


async def test_recall_unlocks_only_verified_invitations_and_survives_capacity_resume(browsing, monkeypatch):
    dynamics = browsing.dynamics
    _setup(dynamics, monkeypatch, "FAMILIAR")
    original = dynamics._sources
    # Only a history lookup can see this older discussion.
    monkeypatch.setattr(
        dynamics, "_sources",
        lambda *, bound_ids=(), query=None: (
            original(bound_ids=bound_ids, query=query) if bound_ids or (query and query.terms) else []
        ),
    )

    requests = []

    async def respond(inputs, **options):
        tool = next(t for t in options["tools"] if t["name"] == "submit_dynamic_draft")
        requests.append(tool)
        if len(requests) == 1:
            return ResponseTurn("recall", (FunctionCall("old", "recall_history", {"query": "小扇子"}),), "", {})
        if len(requests) == 2:
            raise IncompleteResponseOutput(options["max_output_tokens"], None, {})
        return ResponseTurn("draft", (FunctionCall("end", "submit_dynamic_draft", {
            "content": CAPTION,
            "sources": [{"source_id": SOURCE_ID, "source_excerpt": SOURCE["text"], "caption_excerpt": "小扇子"}],
            "invitations": [INVITATION],
        }),), "", {})

    dynamics.runtime.operation_responses = SimpleNamespace(create=respond)
    saved = await dynamics.evaluate(manual=True)
    assert saved["status"] == "checkpoint" and not dynamics.list_posts(), saved
    resumed = await dynamics.resume_continuation(f"generation:{saved['id']}", saved["continuation"]["id"])
    assert "invitations" not in requests[0]["parameters"]["properties"]
    assert requests[1:] == [DYNAMIC_DRAFT_TOOL, DYNAMIC_DRAFT_TOOL]
    post = dynamics._post(resumed["decision"]["post_id"])
    assert post["status"] == "pending_review" and post["mentions"][0]["uid"] == "20"


@pytest.mark.parametrize("caption", [CAPTION + "@小林", CAPTION.replace("@小林 ", "@小林同学 "), "小林，这回呢？"])
def test_ambiguous_or_mismatched_labels_never_acquire_a_notification(service, caption):
    service.runtime.relationships = SimpleNamespace(view=lambda *args, **kwargs: {"tier": "CLOSE"})
    with pytest.raises(ValueError, match="邀请"):
        bind_invitations(service, caption, [INVITATION], [SOURCE], "100", service._character())


async def test_compatibility_provider_and_rechecks_use_the_same_invitation_policy(service):
    service.account.display_account_id = lambda: "100"
    service.runtime.relationships = SimpleNamespace(view=lambda *args, **kwargs: {"tier": "FAMILIAR"})
    decision = {
        "action": "post", "reason": "回访", "source_ids": [SOURCE_ID], "content": CAPTION,
        "invitations": [INVITATION], "next_evaluation_seconds": 1800,
    }
    schema = service.decision_schema([SOURCE])["properties"]["invitations"]
    assert schema == DYNAMIC_DRAFT_TOOL["parameters"]["properties"]["invitations"]
    presentation = await service._presentation(service._parse(decision, [SOURCE]), [SOURCE])
    row = {"content": CAPTION, "sources": [SOURCE], "account_id": "100", "presentation": presentation}
    assert presentation["mentions"][0]["uid"] == "20"
    validate_dynamic_mentions(service, row)
    with pytest.raises(ValueError, match="邀请"):
        validate_dynamic_mentions(service, row | {"sources": []})
    old = {"mentions": presentation["mentions"]}
    with pytest.raises(ValueError, match="重新选择"):
        validate_dynamic_mentions(service, row | {"presentation": old})
    validate_dynamic_mentions(service, row | {"presentation": old | {"mention_origin": "operator"}})
    changed = "只想说 @小青 也来了。"
    assert retained_selection(changed, presentation) == {"mentions": [], "invitations": []}
    assert retained_mentions(changed, presentation["mentions"]) == []
    legacy = decision | {"invitations": [], "mentions": [{"account": "20", "label": "@小林"}]}
    selection = await service._presentation(service._parse(legacy, [SOURCE]), [SOURCE])
    assert not selection["mentions"] and selection["pending_mentions"][0]["account"] == "20"
