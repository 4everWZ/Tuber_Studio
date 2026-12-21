"""Desktop state ingress and consumer isolation through the Studio application."""

import asyncio
import json
import time
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from tests.support.fake_bilibili import ControlledPlatform
from tuber_studio.agent.heartbeat.digest import _select_window_highlights
from tuber_studio.agent.heartbeat.observation_hook import collect_and_record_observations
from tuber_studio.app import create_app
from tuber_studio.core.observations import DESKTOP_PERCEPTION, DesktopObservationEvent, ObservationItem
from tuber_studio.core.store import editable_character
from tuber_studio.operations.facade import promote_observation_to_dynamic_draft
from tuber_studio.persona.memory.observations import SaliencyGate, observation_policy
from tuber_studio.persona.memory.recall import RecallQuery, RecallSession, search_public

OBSERVATIONS = "/api/v1/agent/observations"
DESKTOP = OBSERVATIONS + "/desktop"


@pytest.fixture
def studio(settings):
    platform = ControlledPlatform()
    app = create_app(settings, adapter=platform)
    # Exercise the real routes and auth middleware without starting background workers.
    client = TestClient(app, base_url="http://studio.example")
    try:
        yield client, app.state, platform
        assert platform.sent == []
    finally:
        client.close()
        app.state.store.close()


def _login(client, settings):
    client.post("/api/v1/system/auth/login", json={"token": settings.admin_token}).raise_for_status()


def _event(state="active"):
    return {"event_id": str(uuid4()), "state": state}


def test_desktop_observation_validates_auth_payload_and_current_identity(studio, settings, monkeypatch):
    client, app, platform = studio
    event = _event()
    assert client.post(DESKTOP, json=event).status_code == 401
    _login(client, settings)
    assert client.get(DESKTOP).status_code == 405
    assert client.post(DESKTOP, json=event, headers={"Origin": "http://external.example"}).status_code == 403

    asyncio.run(app.runtime.account.account_id())
    assert client.post(DESKTOP, params={"account_id": "999"}, json=event).status_code == 422
    for key in ("id", "character_id", "account_id", "title", "text", "screenshot", "path", "model", "time",
                "permissions", "scope", "kind", "source_plugin_id", "fictional", "surface_policy"):
        response = client.post(DESKTOP, json=event | {key: "untrusted-data"})
        assert response.status_code == 422, key
        assert "untrusted-data" not in response.text
    for body in ({}, [], {"event_id": event["event_id"]}, event | {"event_id": "bad"}, event | {"state": True},
                 event | {"state": "unknown"}):
        assert client.post(DESKTOP, json=body).status_code == 422

    account = app.runtime.account
    account.verified_credential = None
    monkeypatch.setattr(app.browsing.discovery, "history_scope", lambda: (platform.account, "whale"))
    monkeypatch.setattr(app.runtime.heartbeat, "_last_snapshot", {"account_id": platform.account})
    assert client.post(DESKTOP, json=event).status_code == 409
    platform.account = "unknown"
    asyncio.run(account.account_id())
    assert client.post(DESKTOP, json=event).status_code == 409
    platform.account = "100"
    asyncio.run(account.account_id())
    app.store.set("active_character", "")
    assert client.post(DESKTOP, json=event).status_code == 409
    assert app.store.all("SELECT id FROM observation_items") == []


def test_desktop_observation_idempotency_and_exact_owner_scope(studio, settings, monkeypatch):
    client, app, platform = studio
    _login(client, settings)
    account = app.runtime.account
    asyncio.run(account.account_id())
    event = _event()
    record_id = DesktopObservationEvent.model_validate(event).record_id

    def listed(**filters):
        return client.get(OBSERVATIONS, params={"kind": DESKTOP_PERCEPTION} | filters).raise_for_status().json()["items"]

    assert client.post(DESKTOP, json=event).raise_for_status().json() == {"ok": True, "inserted": True}
    assert client.post(DESKTOP, json=event).raise_for_status().json() == {"ok": True, "inserted": False}
    assert client.post(DESKTOP, json=event | {"state": "idle"}).status_code == 409
    row, = listed(scope="owner")
    assert row["id"] == record_id and row["evidence"] == event
    assert (row["scope"], row["fictional"], row["surface_policy"]) == ("owner", False, "silent_store")
    assert row["kind"] == row["source_plugin_id"] == DESKTOP_PERCEPTION
    assert row["character_id"] == app.store.character()["id"] and row["account_id"] == "100"
    assert row["occurred_at"] == row["observed_at"] > 0
    assert listed(scope="public") == []
    ledger = app.runtime.observation_ledger
    assert ledger.query_owner(include_desktop=True) == []
    assert ledger.query_owner(character_id=row["character_id"], include_desktop=True) == []
    assert ledger.query_owner(account_id=row["account_id"], include_desktop=True) == []

    platform.account = "200"
    asyncio.run(account.account_id())
    assert listed() == []
    assert client.post(DESKTOP, json=event).status_code == 409
    other_event = _event("idle")
    assert client.post(DESKTOP, json=other_event).raise_for_status().json()["inserted"]
    assert [item["evidence"] for item in listed()] == [other_event]

    account.verified_credential = None
    monkeypatch.setattr(app.browsing.discovery, "history_scope", lambda: ("100", row["character_id"]))
    assert listed() == []
    monkeypatch.setattr(app.browsing.discovery, "history_scope", lambda: ("", ""))
    assert listed() == []

    platform.account = "100"
    asyncio.run(account.account_id())
    other_char = app.store.save_character(editable_character(app.store.character()) | {"id": "other_char"})
    app.store.activate(other_char["id"])
    assert listed() == []
    assert client.post(DESKTOP, json=event).status_code == 409
    app.store.activate(row["character_id"])
    assert listed() == [row]
    assert app.store.all("SELECT account_id FROM observation_items ORDER BY account_id") == [
        {"account_id": "100"}, {"account_id": "200"},
    ]


def test_desktop_observation_does_not_displace_existing_list_results(studio, settings):
    client, app, _ = studio
    _login(client, settings)
    asyncio.run(app.runtime.account.account_id())

    def drop(scope):
        return client.post(OBSERVATIONS + "/drop", json={
            "title": scope, "plain_fact": f"已有的 {scope} 观察。", "scope": scope,
        }).raise_for_status().json()["item"]

    def listed(**filters):
        return client.get(OBSERVATIONS, params={"limit": 1} | filters).raise_for_status().json()["items"]

    public = drop("public")
    owner = drop("owner")
    baseline = listed()
    event = _event()
    client.post(DESKTOP, json=event).raise_for_status()

    assert listed() == baseline
    assert listed(scope="owner") == [owner]
    assert listed(scope="public") == [public]
    desktop, = listed(source_plugin_id=DESKTOP_PERCEPTION)
    assert desktop["evidence"] == event
    assert listed(scope="owner", kind=DESKTOP_PERCEPTION) == [desktop]
    assert listed(scope="public", source_plugin_id=DESKTOP_PERCEPTION) == []
    assert listed(kind="operator_drop", source_plugin_id=DESKTOP_PERCEPTION) == []


def test_ordinary_observations_cannot_claim_desktop_ids_or_dedup_keys(studio, settings):
    client, app, _ = studio
    _login(client, settings)
    account_id = asyncio.run(app.runtime.account.account_id())
    ledger = app.runtime.observation_ledger
    event = _event()
    record_id = DesktopObservationEvent.model_validate(event).record_id
    now = time.time()
    ordinary = ObservationItem(
        id="  ordinary-id  ", source_plugin_id="operator_drop", kind="operator_drop", scope="public",
        title="普通观察", plain_fact="验证普通观察仍可入库。", self_relevance=0.5, novelty=0.5,
        dedup_key="ordinary-dedup", occurred_at=now, observed_at=now,
        character_id=app.store.character()["id"], account_id=account_id,
    )

    for update in ({"id": f" \t{record_id}\n "}, {"dedup_key": record_id}):
        with pytest.raises(ValueError, match="桌面"):
            ledger.record(ordinary.model_copy(update=update))
    assert app.store.all("SELECT id FROM observation_items") == []

    saved = ledger.record(ordinary)
    assert saved["inserted"] and saved["item"]["id"] == "ordinary-id"
    assert client.post(DESKTOP, json=event).raise_for_status().json() == {"ok": True, "inserted": True}
    assert client.post(DESKTOP, json=event).raise_for_status().json() == {"ok": True, "inserted": False}


def test_desktop_observation_respects_plugin_enablement_and_isolates_failed_writes(studio, settings, monkeypatch):
    client, app, _ = studio
    _login(client, settings)
    asyncio.run(app.runtime.account.account_id())
    registry = app.runtime.plugins.get_registry("observation")
    event = _event()
    registry.set_enabled(DESKTOP_PERCEPTION, False)
    assert client.post(DESKTOP, json=event).status_code == 403
    registry.set_enabled(DESKTOP_PERCEPTION, True)

    def fail(_item):
        raise RuntimeError("isolated ledger failure")

    with monkeypatch.context() as patch:
        patch.setattr(app.runtime.observation_ledger, "record", fail)
        response = client.post(DESKTOP, json=event)
        assert response.status_code == 503
        assert "isolated ledger failure" not in response.text
        assert {health.plugin_id: health.status for health in registry.list_health()}[DESKTOP_PERCEPTION] == "degraded"
    assert app.store.all("SELECT id FROM observation_items") == []
    assert client.post(DESKTOP, json=event).raise_for_status().json()["inserted"]


async def test_desktop_observation_is_excluded_from_recall_digest_dynamics_and_video(studio, settings):
    client, app, platform = studio
    _login(client, settings)
    await app.runtime.account.account_id()
    char = app.store.character()
    event = _event()
    client.post(DESKTOP, json=event).raise_for_status()
    stored_id = DesktopObservationEvent.model_validate(event).record_id
    ledger = app.runtime.observation_ledger
    row = ledger.lookup(app.store, stored_id)
    model = ObservationItem.model_validate({key: value for key, value in row.items() if key != "archived"})
    for update in ({"scope": "public"}, {"id": "forced-id"}, {"account_id": ""}, {"source_plugin_id": "operator_drop"},
                   {"kind": "operator_drop"}, {"evidence": event | {"text": "untrusted"}}, {"fictional": True}):
        with pytest.raises(ValueError):
            ledger.record(model.model_copy(update=update))

    public = client.post(OBSERVATIONS + "/drop", json={
        "title": "公开条目", "plain_fact": "工坊完成可公开的维护工作。", "scope": "public",
    }).raise_for_status().json()["item"]

    registry = app.runtime.plugins.get_registry("observation")
    for meta in registry.list_meta():
        registry.set_enabled(meta.id, meta.id == DESKTOP_PERCEPTION)
    collected = await collect_and_record_observations(
        app.runtime, ledger, account_id=platform.account, character_id=char["id"],
    )
    assert collected["items"] == collected["proactive"] == []

    # Simulate an imported row that claims a public scope and uses an arbitrary source ID.
    forged_id = "spoofed-desktop-row"
    app.store.execute(
        "UPDATE observation_items SET id=?, scope='public', surface_policy='proactive_eligible', self_relevance=1 "
        "WHERE id=?",
        (forged_id, stored_id),
    )
    forged = ledger.lookup(app.store, forged_id)
    assert not SaliencyGate.is_proactive_eligible(forged, policy=observation_policy(app.store))
    assert SaliencyGate.select_digest_highlights([forged, public]) == [public]
    assert [item["id"] for item in _select_window_highlights(
        app.store, character_id=char["id"], account_id=platform.account, since=0, now=time.time(),
    )] == [public["id"]]
    assert client.get(OBSERVATIONS, params={"scope": "public"}).raise_for_status().json()["items"] == [public]

    ref_id = f"obs:{forged_id}"
    assert search_public(app.dynamics, RecallQuery(source_id=ref_id))["items"] == []
    assert public["id"] in {item["id"].removeprefix("obs:") for item in app.dynamics._sources(bound_ids=[ref_id])}
    with pytest.raises(ValueError, match="桌面观察"):
        RecallSession(app.dynamics).restore([{"result": {"items": [{"id": ref_id}]}}])
    assert not app.dynamics._valid_sources({
        "character_id": char["id"], "character_version": char["version"], "manual": True,
        "sources": [{"id": ref_id, "type": "operator_topic"}],
    })
    with pytest.raises(PermissionError):
        promote_observation_to_dynamic_draft(app.dynamics, app.store, observation_id=ref_id)
    for target in ("dynamic", "video"):
        result = client.post(f"/api/v1/agent/digest/2026-12-15/promote-{target}", json={"observation_id": ref_id})
        assert result.status_code == 403
    assert app.store.all("SELECT id FROM dynamic_posts") == []
    assert app.store.all("SELECT id FROM memories") == []
    assert app.store.all("SELECT id FROM daily_highlights") == []

    plan = {
        "title": "来源复核", "summary": "脚本来源复核。", "tags": ["测试"],
        "scenes": [{"scene_id": "s1", "template": "TitleCard", "heading": "测试", "lines": [{"text": "这是测试。"}]}],
        "sources": [{"source_id": ref_id, "kind": "operator_topic", "scope": "public", "title": "伪造声明"}],
    }
    video = app.runtime.remotion_skill
    video.planner_fn = lambda *_: plan
    with pytest.raises(ValueError, match="桌面观察"):
        await video.plan_video_script({"topic": "来源复核"})
    with pytest.raises(ValueError, match="桌面观察"):
        await video.generate_remotion_project({"plan": plan, "tts_mode": "dry_run"})
    assert app.store.all("SELECT id FROM remotion_video_jobs") == []

    app.store.execute(
        "INSERT INTO remotion_video_jobs(id,account_id,character_id,character_version,status,"
        "plan_json,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?)",
        ("forged", platform.account, char["id"], char["version"], "ready_for_review",
         json.dumps(plan), time.time(), time.time()),
    )
    with pytest.raises(ValueError, match="桌面观察"):
        await video.stage_or_publish_bilibili_video({"job_id": "forged", "approved": True})
