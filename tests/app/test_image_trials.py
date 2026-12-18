"""Private review of two actual generation receipts through the authenticated Studio surface."""

import json
import time

import pytest
from fastapi.testclient import TestClient

from tests.support.fake_bilibili import ControlledPlatform
from tests.support.fake_image_trials import install_trials
from tests.support.fake_image_trials import render_trial as _render
from tests.support.fake_image_trials import trial_png as _png
from tuber_studio.app import create_app
from tuber_studio.core.observations import ObservationContext
from tuber_studio.operations.channels.attachments import images as ops
from tuber_studio.persona.memory.daily import MemoryChanged

TRIALS = "/api/v1/agent/observations/image-trials"


@pytest.fixture
def studio(settings, monkeypatch):
    platform = ControlledPlatform()
    app = create_app(settings, adapter=platform)
    client = TestClient(app, base_url="http://studio.example")
    store = app.state.store
    runtime = app.state.runtime
    trials = install_trials(runtime, monkeypatch)
    try:
        yield client, runtime, trials
        assert platform.sent == []
    finally:
        client.close()
        store.close()


async def test_authenticated_review_requires_comparable_outputs_and_is_reversible(studio, settings):
    client, runtime, trials = studio
    await runtime.account.account_id()
    registry = runtime.plugins.get_registry("observation")
    who = {"account_id": runtime.account.display_account_id(), "character_id": "whale"}
    first = await _render(runtime, "first")
    start = time.time()
    trials.update(revision="private-v2", png=_png("green"))
    second = await _render(runtime, "second")
    dm = await _render(runtime, "message", channel="direct_message")
    trials.update(prompt="different-prompt", png=_png("blue"))
    other = await _render(runtime, "different")
    first_path = f"{TRIALS}/{first}/review"
    second_path = f"{TRIALS}/{second}/review"
    verdict = {"criterion": "hat", "matches": False}
    assert client.get(TRIALS).status_code == 401
    assert client.get(f"{TRIALS}/{first}/preview").status_code == 401
    assert client.put(first_path, json=verdict).status_code == 401
    client.post("/api/v1/system/auth/login", json={"token": settings.admin_token}).raise_for_status()
    listed = client.get(TRIALS).raise_for_status().json()
    rows = listed["items"]
    assert [row["artifact_id"] for row in rows] == [other, second, first]
    assert [row["prior_artifact_id"] for row in rows] == [None, first, None]
    assert "private-" not in json.dumps(listed)
    assert client.get(rows[-1]["preview_url"]).content == _png("red")
    assert client.get(f"{TRIALS}/{dm}/preview").status_code == 404
    assert client.put(f"{TRIALS}/{dm}/review", json=verdict).status_code == 404
    assert client.put(first_path, json=verdict | {"matches": 1}).status_code == 422
    assert client.put(first_path, json=verdict | {"criterion": "secret"}).status_code == 422
    assert client.put(first_path, json=verdict | {"account_id": "100"}).status_code == 422
    assert client.put(first_path, json=verdict, headers={"Origin": "http://external.example"}).status_code == 403

    def facts(**overrides):
        return registry.owner_experiences(**(who | overrides))

    assert not any(item["kind"] == "comparison" for item in facts())
    client.put(first_path, json=verdict).raise_for_status()
    client.put(second_path, json=verdict | {"criterion": "outfit"}).raise_for_status()
    assert not any(item["kind"] == "comparison" for item in facts())
    response = client.put(second_path, json=verdict | {"matches": True}).raise_for_status().json()
    assert response["items"][1]["review"]["matches"] is True
    repeated = client.put(second_path, json=verdict | {"matches": True}).raise_for_status()
    assert repeated.json() == response and "no-store" in repeated.headers["cache-control"]
    comparison, = [item for item in facts() if item["kind"] == "comparison"]
    assert comparison["source_id"] == f"image:{second}"
    assert "帽子" in comparison["fact"] and "前一张没画对，后一张符合要求" in comparison["fact"]
    assert "private-" not in json.dumps(facts())
    world = runtime.world_state
    context = world.owner_context(runtime.character, who["account_id"])
    assert comparison["fact"] in context.context and comparison["source_id"] not in context.context
    assert not world.owner_context(runtime.character, who["account_id"], temporary=True).audit
    world.validate_experiences(context.audit["owner_experiences"], runtime.character)
    assert facts(account_id="another") == facts(character_id="another") == []
    assert not any(item["kind"] == "comparison" for item in facts(now=start))
    assert runtime.observation_ledger.query_public(**who) == []
    restored = ops.OperationImages(settings, runtime.store)
    assert restored.trials.items(ObservationContext(**who))[1]["review"]["matches"] is True
    runtime.store.set("persona_observation_policy", {"system_evolution_enabled": False})
    assert facts() == client.get(TRIALS).json()["items"] == []
    runtime.store.set("persona_observation_policy", {"system_evolution_enabled": True})
    registry.set_enabled("system_evolution", False)
    assert facts() == client.get(TRIALS).json()["items"] == []
    assert client.get(rows[1]["preview_url"]).status_code == 404
    registry.set_enabled("system_evolution", True)
    revoked = client.put(first_path, json=verdict | {"matches": None}).raise_for_status().json()
    assert revoked["items"][-1]["review"] is None
    with pytest.raises(MemoryChanged):
        world.validate_experiences(context.audit["owner_experiences"], runtime.character)
    assert not any(item["kind"] == "comparison" for item in facts())
    runtime.account.verified_credential = None
    assert client.get(TRIALS).json()["items"] == []
    assert client.put(second_path, json=verdict).status_code == 404


async def test_failed_remote_trial_has_no_completed_output_or_private_error(studio):
    _, runtime, trials = studio
    await runtime.account.account_id()
    trials.update(state="failed")
    job = await _render(runtime, "failed", fail=True)
    registry = runtime.plugins.get_registry("observation")
    fact, = registry.owner_experiences(character_id="whale", account_id=runtime.account.display_account_id())
    assert fact["kind"] == "trial" and fact["source_id"] == f"image_job:{job}"
    assert "失败" in fact["fact"] and "private-" not in str(fact)
    assert not runtime.store.all("SELECT * FROM operation_image_artifacts")
    health, = runtime.plugins.get_registry("image_backend").list_health()
    assert health.status == "degraded" and "private-" not in health.last_error
