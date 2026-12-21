"""Keep public fictional stories distinct from real activity and withdrawn sources."""

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from tests.support.operations_helpers import browsing as browsing
from tests.support.operations_helpers import service as service
from tuber_studio.infra.inference.responses_provider import FunctionCall, ResponseTurn
from tuber_studio.infra.platforms.bilibili.urls import comment_href
from tuber_studio.operations.channels.comments.timeline import observe_thread
from tuber_studio.persona.control_specs import PERSONA_FICTIONAL_LIFE_ENABLED_KEY
from tuber_studio.persona.memory.fictional_life import FictionalLifeService, LifeSource

PAPER_WHALE_CAPTION = (
    "纸鲸的尾巴断过一次，折痕那会儿软得像薯片，我用旧包装纸裁了条细长的补在背面，胶水干得慢，只好把它立在窗缝边上晾着。"
    "补完从旁边看确实更像小扇子了——我账号底下就有一条这样的留言，越看越觉得说得对，本来只是想让它继续往前游，结果游起来还带摆尾。\n\n"
    "现在它站在那儿晒太阳，我蹲在旁边顺便低功耗保鲜，冬天窗台凉，胶水也乖，不流得到处都是。"
)


@pytest.mark.parametrize("receipt", ["bare", "bound", "invalid", "independent", "skip"])
async def test_native_draft_preserves_caption_and_binds_selected_comment_in_its_one_response(browsing, monkeypatch, receipt):
    service = browsing.dynamics
    account_id = "100"
    service.account.display_account_id = lambda: account_id
    service.account.credentials = {"sessdata": "test", "csrf": "test"}
    char = service._character()
    service.operations.configure({"enabled": True}, account_id=account_id, character=char)
    sends = []
    monkeypatch.setattr(browsing.sends, "enqueue", lambda *args: sends.append(args))
    story = service.runtime.fictional_life = FictionalLifeService(service.store)

    async def public(_):
        return {"event": "窗台纸鲸的尾巴折坏了，我用旧纸把它小心修好"}

    approved = await story.advance(
        now=datetime.now(UTC), account_id=account_id, character=char, timezone="Asia/Taipei",
        still_authorized=lambda: True, generator=public,
    )
    service.store.set(PERSONA_FICTIONAL_LIFE_ENABLED_KEY, True)
    resource = "BV00TEST1234"
    comment = "纸鲸的尾巴看起来像小扇子"
    observe_thread(
        service.store, {"account_id": account_id, "character_id": char["id"], "round_id": "first-read"}, resource,
        [{"comment_id": "42", "user_id": "20", "username": "小林", "text": comment},
         {"comment_id": "52", "user_id": "21", "username": "小青", "text": "晾衣架太高了，我放了一个矮凳。"}],
        via="test",
    )
    source_id = f"comment:{resource}:42:42"
    calls = []
    original = (
        "傍晚窗帘被风吹了一下，好像整间房也跟着伸了个懒腰。"
        if receipt == "independent" else PAPER_WHALE_CAPTION
    )

    async def respond(inputs, **options):
        tools = {tool["name"]: tool for tool in options["tools"]}
        if "decide_dynamic_editorial" in tools:
            return ResponseTurn("editorial", (FunctionCall("ed-1", "decide_dynamic_editorial", {
                "decision": "draft", "reason": "聊聊纸鲸尾巴修补的小插曲",
                "source_ids": [source_id], "angle": "修补纸鲸尾巴像小扇子的细节",
                "opening_approach": "", "next_evaluation_seconds": 1800,
            }),), "", {})
        calls.append(options)
        prompt = json.dumps(inputs, ensure_ascii=False)
        assert source_id in prompt and comment in prompt and "晾衣架太高了" in prompt
        assert options["tool_choice"] == "required"
        assert set(tools["submit_dynamic_draft"]["parameters"]["required"]) == {"content", "sources", "disposition"}
        if receipt == "bare":
            return ResponseTurn("previous-isolated-replay", (), original, {})
        if receipt == "skip":
            return ResponseTurn("skip", (FunctionCall("wait-1", "skip_reply", {"reason": "defer", "explanation": "留到明天"}),), "", {})
        evidence = {"source_id": source_id,
                    "source_excerpt": comment if receipt == "bound" else "没有出现在原评论里的片段",
                    "caption_excerpt": "补完从旁边看确实更像小扇子了"}
        submission = {"content": original, "sources": [] if receipt == "independent" else [evidence]}
        return ResponseTurn("dynamic", (FunctionCall("draft-1", "submit_dynamic_draft", submission),), "", {})

    service.runtime.operation_responses = SimpleNamespace(create=respond)
    automatic = receipt in {"bare", "invalid"}
    if automatic:
        await service.set_policy({"enabled": True})
    decision = await service.evaluate(manual=not automatic)
    assert len(calls) == 1 and not sends
    if receipt == "skip":
        assert decision["action"] == "wait" and not decision["post_id"]
        return
    assert decision["post_id"], (decision["status"], decision["error"], decision["continuation"])
    post = service._post(decision["post_id"])
    assert post["status"] == "pending_review" and post["content"] == original
    assert f"comment:{resource}:52:52" not in decision["source_ids"]
    if receipt == "bound":
        assert decision["source_ids"] == [source_id]
        source, = post["sources"]
        assert source["text"] == comment
        assert source["memory_dependencies"][0]["id"] == f"fictional_life:{approved['event_id']}"
        assert post["presentation"]["points"] == [{"text": "补完从旁边看确实更像小扇子了", "source_ids": [source_id]}]
        assert post["presentation"]["link_source_ids"] == [source_id]
        assert service._outgoing_text(post, original) == original + "\n\n原评论：" + comment_href(resource, "42")
        assert service._valid_sources(post)
        service.store.execute("DELETE FROM browsing_comment_timeline WHERE comment_id='42'")
        with pytest.raises(ValueError, match="来源"):
            service.review(post["id"], "approve")
    else:
        assert decision["source_ids"] == [] and service._outgoing_text(post, original) == original
        if automatic:
            assert ("没有结构化素材回执" if receipt == "bare" else "片段未能核对") in post["error"]
            assert service.runtime.continuations.get(decision["generation_continuation_id"])["state"] == "awaiting_review"
            service._automatic_post_id = post["id"]
            with pytest.raises(ValueError, match="诊断尚待审核"):
                service._check_automatic_draft(post, service.policy())
        else:
            assert not post["error"]


async def test_dynamic_reads_only_public_fiction_and_rejects_withdrawn_story(service):
    service.account.display_account_id = lambda: "100"
    story = service.runtime.fictional_life = FictionalLifeService(service.store)
    char = service._character()
    now = datetime.now(UTC)

    async def private(_):
        return {"event": "私人的旧故事，请自己保留这一页。"}

    async def public(_):
        return {"event": "窗台边的纸鲸尾巴折坏了，我找了些旧纸给它修好。"}

    common = {"account_id": "100", "character": char, "timezone": "Asia/Taipei", "still_authorized": lambda: True}
    await story.advance(
        now=now - timedelta(days=1), generator=private,
        sources=(LifeSource(id="owner:42", text="不要从聊天取这句", scope="owner"),), **common,
    )
    approved = await story.advance(now=now, generator=public, **common)
    service.store.set(PERSONA_FICTIONAL_LIFE_ENABLED_KEY, True)

    async def respond(inputs, **_):
        prompt = json.dumps(inputs, ensure_ascii=False)
        assert "角色故事 · 虚构" in prompt and "纸鲸尾巴折坏了" in prompt
        assert "私人的旧故事" not in prompt and "不要从聊天取这句" not in prompt
        return ResponseTurn("story", (), "今晚终于把折纸弄好了。小心翼翼修补东西的感觉还挺治愈。", {})

    service.runtime.operation_responses = SimpleNamespace(create=respond)
    decision = await service.evaluate(manual=True)
    post = service._post(decision["post_id"])
    dependency, = json.loads(post["context_sources"])
    assert dependency["id"] == f"fictional_life:{approved['event_id']}"
    assert dependency["fictional"] and dependency["revision"] == 1
    assert service._valid_sources(post)

    service.store.set(PERSONA_FICTIONAL_LIFE_ENABLED_KEY, False)
    assert service._valid_sources(post)
    assert service.review(post["id"], "approve")["status"] == "approved"

    story.set_visibility(approved["event_id"], account_id="100", character_id=char["id"], public_allowed=False)
    with pytest.raises(ValueError, match="来源"):
        service.review(post["id"], "approve")
    assert not service.sent


async def test_story_disable_holds_inflight_generation_and_its_explicit_resume(service):
    service.account.display_account_id = lambda: "100"
    story = service.runtime.fictional_life = FictionalLifeService(service.store)
    char = service._character()

    async def public(_):
        return {"event": "在故事里补好了纸鲸的尾巴。"}

    await story.advance(
        now=datetime.now(UTC), account_id="100", character=char, timezone="Asia/Taipei",
        still_authorized=lambda: True, generator=public,
    )
    service.store.set(PERSONA_FICTIONAL_LIFE_ENABLED_KEY, True)
    calls = []

    async def respond(inputs, **_):
        prompt = json.dumps(inputs, ensure_ascii=False)
        assert "在故事里补好了纸鲸的尾巴" in prompt
        calls.append(prompt)
        service.store.set(PERSONA_FICTIONAL_LIFE_ENABLED_KEY, False)
        args = {"content": "今晚才把纸鲸的尾巴修好，还挺有成就感。", "sources": []}
        return ResponseTurn("story-final", (FunctionCall("story-final-1", "submit_dynamic_draft", args),), "", {})

    service.runtime.operation_responses = SimpleNamespace(create=respond)
    result = await service.evaluate(manual=True)
    assert result["status"] == "checkpoint" and not result["post_id"]
    identity = result["generation_continuation_id"]
    entry = f"generation:{result['id']}"
    with pytest.raises(ValueError, match="角色虚构日常已关闭"):
        await service.resume_continuation(entry, identity)
    assert len(calls) == 1
    assert service.runtime.continuations.get(identity)["state"] == "checkpoint"

    service.store.set(PERSONA_FICTIONAL_LIFE_ENABLED_KEY, True)
    resumed = await service.resume_continuation(entry, identity)
    assert resumed["decision"]["id"] == result["id"]
    assert resumed["decision"]["post_id"] and len(calls) == 1
    assert service._valid_sources(service._post(resumed["decision"]["post_id"]))
    assert not service.sent
