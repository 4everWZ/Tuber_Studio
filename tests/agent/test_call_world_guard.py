"""A voice call with no inherited topic still watches its private instruction sources."""

from datetime import UTC, datetime

import httpx
import pytest

from tests.support.fake_comment_assignment import Channel, bind_studio
from tuber_studio.agent.voice import private_call
from tuber_studio.agent.voice.guard import CallGuard, CallUse
from tuber_studio.app import create_app
from tuber_studio.persona.control_specs import PERSONA_FICTIONAL_LIFE_ENABLED_KEY


@pytest.mark.parametrize("withdraw", ["relationship", "memory", "story", "experience", "preferences"])
async def test_call_without_inherited_topic_reconnects_on_world_change(settings, monkeypatch, withdraw):
    channel = Channel()
    app = create_app(settings, adapter=channel)
    bind_studio(app.state, channel, monkeypatch)
    runtime = app.state.runtime
    monkeypatch.setattr(private_call, "private_service", lambda settings: ("https://voice.example", "test-key"))

    async def mint(*_args):
        return "test-ticket"

    async def story(_material):
        return {"event": "在窗台上放了纸星星", "next_intent": "折一艘纸船"}

    monkeypatch.setattr(private_call, "mint_ticket", mint)
    memory = runtime.unified_memory.add_memory("纪念册是蓝色的", character_id=runtime.character["id"])
    runtime.store.set(PERSONA_FICTIONAL_LIFE_ENABLED_KEY, True)
    await runtime.fictional_life.advance(
        account_id=channel.account, character=runtime.character, timezone="Asia/Taipei",
        now=datetime(2026, 1, 1, 4, tzinfo=UTC), generator=story, still_authorized=lambda: True,
    )
    observed = [{"source_id": "trial", "occurred_at": 1.0, "kind": "trial", "fact": "已试用配音"}]
    monkeypatch.setattr(runtime.plugins.get_registry("observation"), "owner_experiences", lambda **kwargs: observed)
    path = "/api/v1/agent/private-call"
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://127.0.0.1") as client:
            async def ticket(**body):
                return (await client.post(path + "/ticket", json=body)).raise_for_status().json()

            normal = await ticket()
            temporary = await ticket(temporary=True)
            assert normal["memory_use"] is None and temporary["call_use"] is None
            use = normal["call_use"]
            for fact in ("纪念册是蓝色的", "在窗台上放了纸星星", "已试用配音"):
                assert fact in normal["instructions"] and fact not in temporary["instructions"] and fact not in str(use)
            guard = CallGuard(runtime, CallUse.model_validate(use))
            assert guard.state() == "valid"
            (await client.post(path + "/memory-validate", json=use)).raise_for_status()
            if withdraw == "relationship":
                runtime.relationships.apply_audience_opt_out(
                    channel.account, runtime.character["id"], "bilibili", "20",
                    enabled=False, source_id="test", quote="test",
                )
            elif withdraw == "memory":
                runtime.unified_memory.update_memory(memory["id"], active=False)
            elif withdraw == "story":
                runtime.store.set(PERSONA_FICTIONAL_LIFE_ENABLED_KEY, False)
            elif withdraw == "experience":
                observed.clear()
            else:
                runtime.daily_memory.set_preference(runtime.memory_organizer.scope(), False)
            assert guard.state() == "changed"
            assert (await client.post(path + "/memory-validate", json=use)).status_code == 409
            assert (await client.post(path + "/memory-watch", json=use)).status_code == 409
            replacement = await ticket()
            assert replacement["call_use"] != use
            (await client.post(path + "/memory-validate", json=replacement["call_use"])).raise_for_status()
    finally:
        await app.state.browsing.close()
        await runtime.close()
        await channel.close()
        runtime.store.close()
