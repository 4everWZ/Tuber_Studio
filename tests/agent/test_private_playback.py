"""Ordinary private playback works without a conversation entry point or real Omni."""

import json
import subprocess
import sys
from uuid import uuid4

import httpx
from fastapi import FastAPI

from tests.support.fake_comment_assignment import Channel, bind_studio
from tuber_studio.agent.tasks.history import history_preference
from tuber_studio.agent.voice import private_call
from tuber_studio.agent.voice.guard import CallUse
from tuber_studio.app import create_app
from tuber_studio.app.routes.agent_voice import register_voice_routes


def test_voice_imports_do_not_load_chat():
    subprocess.run([sys.executable, "-c", (
        "import sys, tuber_studio.agent.voice.playback; "
        "assert 'tuber_studio.agent.chat' not in sys.modules"
    )], check=True)


async def test_private_receipts_are_scoped_to_one_live_ticket(settings, monkeypatch):
    channel = Channel()
    studio = create_app(settings, adapter=channel)
    bind_studio(studio.state, channel, monkeypatch)
    runtime = studio.state.runtime
    key = "local-fixture"
    monkeypatch.setattr(settings, "provider_key", lambda *_: key)
    monkeypatch.setattr(private_call, "private_service", lambda *_: ("https://voice.example", key))

    async def mint(*_):
        return uuid4().hex

    monkeypatch.setattr(private_call, "mint_ticket", mint)
    app = FastAPI()
    guards = {}
    register_voice_routes(app, runtime, lambda: None, guards)
    path = "/api/v1/agent/private-call"
    watch = next(route.endpoint for route in app.routes if route.path == path + "/memory-watch")
    # ASGITransport buffers infinite streams. Consume the real handler's first
    # record directly; all tickets and player requests travel through HTTP.
    async def connect(client):
        data = (await client.post(path + "/ticket", json={"topic_turn": str(uuid4())})).raise_for_status().json()
        assert data.get("topic_source") is None
        stream = (await watch(CallUse.model_validate(data["call_use"]))).body_iterator
        active = json.loads(await anext(stream))
        return data, stream, active["guard"]

    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://127.0.0.1") as client:
            first, stream, guard = await connect(client)
            ticket = first["voice_context"]
            temporary = (await client.post(path + "/ticket", json={"temporary": True})).json()
            assert temporary["call_use"] is None and temporary["voice_context"] is None
            assert (await client.post(path + "/work/status", json=ticket)).json() == {"tasks": []}
            assert (await client.post(path + "/memory-watch", json=first["call_use"])).status_code == 409

            async def report(**patch):
                return await client.post(path + "/playback", json={
                    "guard": guard, "call": ticket, "response_id": "reply", "item_id": "voice",
                    "content_index": 0, "epoch": 3, "segment": 0, "end_ms": 2300, "played_ms": 2300,
                    "transcript": "仅本通话。不要公开！", **patch,
                })

            assert (await report(played_ms=2299)).status_code == 409
            assert (await report(segment=1)).status_code == 409
            assert (await report(call={**ticket, "scope_signature": "a" * 64})).status_code == 409
            assert not runtime.store.all("SELECT * FROM private_voice_playback")
            accepted = (await report()).raise_for_status().json()
            assert accepted == {"sentences": ["仅本通话。", "不要公开！"], "duplicate": False}
            assert (await report()).json()["duplicate"]
            assert (await report(transcript="不一致")).status_code == 409
            assert (await report(epoch=2)).status_code == 409
            assert (await report(segment=1)).status_code == 409
            rows = runtime.store.all("SELECT * FROM private_voice_playback")
            assert len(rows) == 1 and rows[0]["sentence_count"] == 2
            assert "仅本通话" not in str(rows)
            assert not runtime.store.one("SELECT * FROM operator_chat_turns WHERE result LIKE '%仅本通话%'")
            await stream.aclose()
            assert guard not in guards
            assert (await report()).status_code == 409

            history_preference(runtime, False)
            second, stream, other = await connect(client)
            assert "仅本通话" not in second["instructions"]
            assert (await report(guard=other)).status_code == 409
            assert (await report(guard=other, call=second["voice_context"])).status_code == 200
            runtime.daily_memory.set_preference(runtime.memory_organizer.scope(), False)
            assert (await report(guard=other, call=second["voice_context"], epoch=4)).status_code == 409
            assert runtime.store.all("SELECT * FROM private_voice_playback") == rows
            await stream.aclose()
    finally:
        await studio.state.browsing.close()
        await runtime.close()
        await channel.close()
        runtime.store.close()
