"""Keep public fictional stories distinct from real activity and withdrawn sources."""

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from tests.support.operations_helpers import service as service
from tuber_studio.infra.inference.responses_provider import ResponseTurn
from tuber_studio.persona.control_specs import PERSONA_FICTIONAL_LIFE_ENABLED_KEY
from tuber_studio.persona.memory.fictional_life import FictionalLifeService, LifeSource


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
        return ResponseTurn("story-final", (), "今晚才把纸鲸的尾巴修好，还挺有成就感。", {})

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
