"""An explicit preview selects its own source without advancing autonomous discovery or Inbox."""

import httpx
import pytest
from fastapi import FastAPI

from tests.support.operations_helpers import BV, finished
from tests.support.operations_helpers import browsing as browsing
from tuber_studio.app.routes.operations import register_browsing_routes
from tuber_studio.operations.kernel.control import canonical_intent

TARGET = "BV1xx411c7mD"  # The recommendation fixture returns a different video.


async def test_round_api_and_reread_only_load_the_requested_video_with_unresolved_root(browsing, monkeypatch):
    await browsing.configure({"autonomous_topics": True, "sources": ["recommend"], "keywords": []})
    await browsing.preflight()
    browsing.adapter.calls.clear()
    actor = browsing.runtime.character
    key = canonical_intent("bilibili", TARGET, "top-level", actor["id"])
    original = browsing.operations.reserve("100", actor, key, "comments")
    browsing.operations.finish(original, "uncertain")
    inbox_calls = []

    async def poll(*args, **kwargs):
        inbox_calls.append(args)

    monkeypatch.setattr(browsing, "sync_notifications", poll)
    app = FastAPI()
    register_browsing_routes(app, browsing, lambda: True)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://studio.example") as api:
        response = await api.post("/api/v1/operations/automation/round", json={"preview": True, "video": TARGET})
        for attempt in range(2):
            run = response.raise_for_status().json()
            assert run["preview"] and not run["reused"]
            if task := browsing.active.get(run["id"]):
                await task
            result = await api.get("/api/v1/operations/tasks", params={"round_id": run["id"]})
            tasks = result.raise_for_status().json()
            assert [item["bvid"] for item in tasks] == [TARGET]
            row = browsing.repo.round(run["id"])
            assert row["status"] == "completed"
            assert row["config"]["video_only"] and row["config"]["force_read"]
            assert not row["config"]["autonomous_topics"]
            assert not any(name == "BrowsePlan" for name, _ in browsing.runtime.operation_llm.calls)
            assert not inbox_calls
            assert not any(call[0] == "discover" for call in browsing.adapter.calls)
            assert ("metadata", TARGET) in browsing.adapter.calls
            if not attempt:
                browsing.adapter.calls.clear()
                response = await api.post(f"/api/v1/operations/tasks/{tasks[0]['id']}/reread")
    assert browsing.configured()["autonomous_topics"]
    assert not browsing.adapter.sent
    assert browsing.store.all("SELECT token,resolved_status FROM operation_write_attempts") == [
        {"token": original, "resolved_status": "uncertain"}
    ]
    assert not browsing.store.one("SELECT 1 FROM browsing_watch_starts")


async def test_operator_preview_selection_is_request_bound_and_does_not_replace_autonomous_sources(browsing):
    await browsing.configure({"sources": ["recommend"], "autonomous_topics": True})
    await browsing.preflight()
    browsing.adapter.calls.clear()
    request = dict(preview=True, video_only=True, request_id="operator-preview", keywords=["浮力"])
    row = await finished(browsing, **request)
    assert row["status"] == "completed"
    assert row["config"]["sources"] == ["search"] and not row["config"]["autonomous_topics"]
    assert [call[1:3] for call in browsing.adapter.calls if call[0] == "discover"] == [("search", "浮力")]
    assert (await browsing.run(**request))["reused"]
    with pytest.raises(ValueError):
        await browsing.run(**(request | {"keywords": ["密度"]}))
    with pytest.raises(ValueError):
        await browsing.run(**(request | {"video": TARGET, "keywords": None}))
    with pytest.raises(ValueError):
        await browsing.run(**request, comment_visit=True)
    regular = await finished(browsing, preview=True)
    assert regular["config"]["autonomous_topics"]
    assert [name for name, _ in browsing.runtime.operation_llm.calls].count("BrowsePlan") == 1
    assert not browsing.adapter.sent


async def test_concurrent_preview_reuses_only_same_target_actor_and_mode(browsing):
    await browsing.preflight()
    first = await browsing.run(preview=True, video=TARGET)
    try:
        again = await browsing.run(preview=True, video=TARGET)
        assert again["reused"] and again["id"] == first["id"]
        with pytest.raises(ValueError):
            await browsing.run(preview=True, video=BV)
        with pytest.raises(ValueError):
            await browsing.run(preview=True, keywords=["浮力"])
        with pytest.raises(ValueError):
            await browsing.run(preview=True, video=TARGET, comment_visit=True)
        actor = browsing.runtime.character
        config = browsing.repo.round(first["id"])["config"]
        for other in (actor | {"id": "other"}, actor | {"version": actor["version"] + 1}):
            with pytest.raises(ValueError):
                browsing.repo.create_round("100", other, config, 0, True)
        with pytest.raises(ValueError):
            browsing.repo.create_round("100", actor, config, 0, False)
    finally:
        if task := browsing.active.get(first["id"]):
            await task
    assert [item["bvid"] for item in browsing.tasks(round_id=first["id"])] == [TARGET]
    assert not browsing.adapter.sent


async def test_unfiltered_preview_keeps_video_only_scope_and_does_not_delay_automation(browsing, monkeypatch):
    await browsing.configure({"sources": ["recommend"], "autonomous_topics": True, "keywords": []})
    await browsing.preflight()
    key = f"browsing_next:{browsing.account}:{browsing.runtime.character['id']}"
    browsing.store.set(key, 1234)
    plans = []

    async def wait(messages, schema, *, max_tokens):
        plans.append(schema["title"])
        return {"action": "wait", "keywords": [], "reason": "wait", "delay_seconds": 300}

    monkeypatch.setattr(browsing.runtime.operation_llm, "generate_json", wait)
    first = await browsing.run(preview=True, video_only=True)
    try:
        with pytest.raises(ValueError):
            await browsing.run(preview=True)
    finally:
        if task := browsing.active.get(first["id"]):
            await task
    assert plans == ["BrowsePlan"]
    assert browsing.repo.round(first["id"])["status"] == "completed"
    assert browsing.store.get(key) == 1234
    assert not browsing.adapter.sent
