"""Actual ASGI authorization, persistence and evidence workflow; no live platform writes."""

import json
import time

import pytest
from fastapi.testclient import TestClient

from tests.support.operations_helpers import ControlledModel, ControlledPlatform
from tuber_studio.app import create_app


class ControlledMessages:
    async def sessions(self):
        return "100", []

    async def history(self, uid):
        return []

    async def send(self, uid, text, **kwargs):
        raise AssertionError("These API boundary tests must not submit private messages")

    async def close(self):
        pass


def make_app(settings):
    # Only transport/model inference is controlled. Routes, authorization,
    # SQLite, workers, evidence storage and cancellation are production code.
    app = create_app(settings, ControlledPlatform(), message_adapter=ControlledMessages())
    app.state.runtime.operation_llm = ControlledModel()
    app.state.bilibili_account.credentials = {"sessdata": "controlled-session", "csrf": "controlled-csrf"}
    app.state.browsing.read_interval = 0
    return app


@pytest.fixture
def client(settings):
    with TestClient(make_app(settings)) as value:
        yield value


@pytest.fixture
def admin(client, settings):
    assert client.post("/api/v1/system/auth/login", json={"token": settings.admin_token}).status_code == 200
    return client


READS = ["/automation", "/tasks", "/rounds", "/intents", "/inbox", "/discovery", "/discovery/records"]
WRITES = [
    ("PUT", "/automation/settings", {}),
    ("POST", "/automation/preflight", {}),
    ("POST", "/automation/enable", {"enabled": False}),
    ("POST", "/automation/round", {"preview": True}),
    ("POST", "/automation/stop", {"emergency": True}),
    ("POST", "/automation/reset-stop", {}),
    ("POST", "/intents/missing/review", {"action": "approve"}),
    ("POST", "/intents/missing/publish", {}),
    ("POST", "/tasks/missing/reread", {}),
]


def test_browsing_close_failure_still_closes_runtime_and_store(settings):
    import sqlite3

    app = make_app(settings)
    original = app.state.browsing.close

    async def fail_after_close():
        await original()
        raise ValueError("browsing cleanup failed")

    app.state.browsing.close = fail_after_close
    with pytest.raises(ValueError, match="browsing cleanup failed"), TestClient(app):
        pass
    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
        app.state.store.one("SELECT 1")


def test_application_attaches_and_closes_owned_visual_provider(settings):
    from tuber_studio.infra.inference.video_vision import ApiVideoEvidenceProvider

    owned = []

    def factory(runtime):
        provider = ApiVideoEvidenceProvider(runtime, runtime.settings.video_config, api_key=runtime.settings.provider_key("omni"))
        owned.append(provider)
        return provider

    app = create_app(
        settings,
        ControlledPlatform(),
        message_adapter=ControlledMessages(),
        video_evidence_factory=factory,
    )
    assert owned[0].runtime is app.state.runtime
    with TestClient(app) as client:
        assert client.post("/api/v1/system/auth/login", json={"token": settings.admin_token}).status_code == 200
        response = client.get("/api/v1/operations/automation").json()
        assert not response["vision"]["available"] and not response["vision"]["admitted"]
        assert app.state.browsing.evidence.visual is owned[0]
        assert not app.state.bilibili_account.adapter.sent
    assert owned[0].api.client.is_closed and not owned[0]._active


@pytest.mark.parametrize(("method", "suffix", "body"), [("GET", suffix, None) for suffix in READS] + WRITES)
def test_every_automation_api_requires_admin_not_overlay(client, settings, method, suffix, body):
    assert client.post("/api/v1/system/auth/overlay", json={"token": settings.overlay_token}).status_code == 200
    response = client.request(method, "/api/v1/operations" + suffix, json=body)
    assert response.status_code == 401
    assert client.app.state.bilibili_account.adapter.sent == []
    assert client.app.state.browsing.rounds() == []


def test_all_automation_writes_enforce_same_origin(admin):
    for method, suffix, body in WRITES:
        response = admin.request(
            method, "/api/v1/operations" + suffix, json=body, headers={"Origin": "https://foreign.example"}
        )
        assert response.status_code == 403, suffix
    assert (
        admin.post(
            "/api/v1/operations/automation/enable", json={"enabled": False}, headers={"Origin": "http://testserver"}
        ).status_code
        == 200
    )
    assert not admin.get("/api/v1/operations/automation").json()["policy"]["enabled"]
    assert admin.app.state.bilibili_account.adapter.sent == []


def test_automation_defaults_to_off_with_configured_unprobed_omni_vision(admin):
    status = admin.get("/api/v1/operations/automation").json()
    assert status["policy"]["enabled"] is False
    assert status["policy"]["emergency"] is False
    assert "visual_enabled" not in status["settings"] and "inspect_limit" not in status["settings"]
    assert status["vision"]["available"] is False
    assert status["vision"]["images"] is True
    assert status["vision"]["admitted"] is False
    assert status["vision"]["reason"] == ""
    assert status["automatic_sending_ready"] is False
    assert "审核" in status["sending_note"]
    assert not status["effective"]["dynamics"].get("enabled", False)
    assert status["active_round"] is None
    assert status["startup_check"] == "pending" and status["blockers"] == []


def test_startup_check_reports_failure_then_recovers(admin, monkeypatch):
    browsing = admin.app.state.browsing
    check_model = browsing.check_browsing_model

    async def failing_model():
        raise ValueError("测试端点不可用")

    monkeypatch.setattr(browsing, "check_browsing_model", failing_model)
    failed = admin.post("/api/v1/operations/automation/preflight").raise_for_status().json()
    assert failed["startup_check"] == "failed"
    assert failed["blockers"] == ["模型不可用：测试端点不可用"]
    assert not failed["automatic_sending_ready"]
    monkeypatch.setattr(browsing, "check_browsing_model", check_model)
    recovered = admin.post("/api/v1/operations/automation/preflight").raise_for_status().json()
    assert recovered["startup_check"] == "ready" and recovered["blockers"] == []


@pytest.mark.parametrize("patch", [{"enabled": False, "automatic": True}, {"enabled": "true"}, {}])
def test_enable_rejects_unknown_fields_and_non_boolean_authority(admin, patch):
    assert admin.post("/api/v1/operations/automation/enable", json=patch).status_code == 400
    assert not admin.get("/api/v1/operations/automation").json()["policy"]["enabled"]


def test_unknown_settings_cannot_install_an_unsafe_policy(admin):
    settings = admin.get("/api/v1/operations/automation").json()["settings"]
    response = admin.put("/api/v1/operations/automation/settings", json=settings | {"send_without_review": True})
    assert response.status_code == 400
    assert admin.get("/api/v1/operations/automation").json()["settings"] == settings


@pytest.mark.parametrize(
    "body",
    [
        {"preview": False},
        {"preview": "true"},
        {"preview": True, "automatic": True},
        {"preview": True, "auto_authorized": True},
    ],
)
def test_manual_round_body_cannot_escalate_to_automatic_authority(admin, body):
    assert admin.post("/api/v1/operations/automation/round", json=body).status_code == 400
    assert admin.get("/api/v1/operations/rounds").json() == []
    assert admin.get("/api/v1/operations/intents").json() == []
    assert admin.app.state.bilibili_account.adapter.sent == []


def wait_round(client, identity):
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        rows = client.get("/api/v1/operations/rounds").json()
        row = next(item for item in rows if item["id"] == identity)
        if row["status"] not in {"queued", "running"}:
            return row
        time.sleep(0.01)
    pytest.fail("The controlled bounded round did not reach a terminal API state")


def test_real_api_preview_evidence_and_approval_do_not_implicitly_submit(admin):
    config = admin.get("/api/v1/operations/automation").json()["settings"]
    assert admin.put("/api/v1/operations/automation/settings", json=config | {"top_level_enabled": True}).status_code == 200
    preflight = admin.post("/api/v1/operations/automation/preflight").json()
    assert preflight["account_id"] == "100" and preflight["blockers"] == []
    assert preflight["startup_check"] == "ready"
    response = admin.post("/api/v1/operations/automation/round", json={"preview": True})
    assert response.status_code == 200
    assert wait_round(admin, response.json()["id"])["status"] == "completed"
    task = admin.get("/api/v1/operations/tasks").json()[0]
    assert task["subtitle_tracks"][0]["is_ai"] is True
    assert task["subtitle_tracks"][0]["cid"] == "11"
    assert task["evidence"][0]["id"] == "11:0"
    intent = admin.get("/api/v1/operations/intents").json()[0]
    assert intent["status"] == "pending_review" and not intent["auto_authorized"]
    assert admin.post(f"/api/v1/operations/intents/{intent['id']}/publish").status_code == 400
    assert (
        admin.post(
            f"/api/v1/operations/intents/{intent['id']}/review",
            json={"action": "approve", "automatic": True},
        ).status_code
        == 400
    )
    response = admin.post(
        f"/api/v1/operations/intents/{intent['id']}/review", json={"action": "approve", "text": intent["text"]}
    )
    assert response.status_code == 200 and response.json()["status"] == "approved"
    assert admin.app.state.bilibili_account.adapter.sent == []
    status = admin.get("/api/v1/operations/automation").json()
    assert status["automatic_sending_ready"] is True
    assert not status["semantic_validation"].get("passed", False)


def test_comment_workbench_combines_public_drafts_and_redacts_handoff(admin):
    store = admin.app.state.store
    now = time.time()
    for identity, status in enumerate(("pending_review", "publish_uncertain", "private_handoff"), 1):
        store.execute(
            "INSERT INTO comments(id,video_id,comment_id,thread_id,content,imported_at) VALUES(?,?,?,?,?,?)",
            (identity, "BV1d8pU6xEZX", str(identity), str(identity), "公开来源", now),
        )
        store.execute(
            "INSERT INTO drafts(id,comment_id,text,status,created_at,updated_at) VALUES(?,?,?,?,?,?)",
            (identity, identity, "PRIVATE" if status == "private_handoff" else "草稿", status, now, now),
        )
    admin.put("/api/v1/operations/automation/settings", json={"top_level_enabled": True}).raise_for_status()
    preview = admin.post("/api/v1/operations/automation/round", json={"preview": True}).raise_for_status().json()
    assert wait_round(admin, preview["id"])["status"] == "completed"
    queue = "/api/v1/operations/comments/workbench"
    review = admin.get(queue).raise_for_status().json()
    assert review["total"] == 2
    assert {row["channel"] for row in review["items"]} == {"comments", "browsing"}
    row = next(item for item in review["items"] if item["channel"] == "browsing")
    assert admin.get(f"{queue}/browsing/{row['id']}").json()["evidence_segments"][0]["id"] == "11:0"
    assert admin.get(f"{queue}?view=verify").json()["items"][0]["id"] == "2"
    assert admin.get(f"{queue}/comments/3").json() == {"id": 3, "status": "private_handoff"}
    assert admin.get(f"{queue}?view=history").json()["items"][0]["excerpt"] == ""
    assert admin.get(f"{queue}?offset=999").json()["offset"] == 0
    assert admin.get(f"{queue}/comments/4").status_code == 404
    assert not admin.app.state.bilibili_account.adapter.sent


@pytest.mark.parametrize("clear_account_cache", [False, True])
def test_unified_operations_requires_explicit_restart_activation(settings, clear_account_cache):
    with TestClient(make_app(settings)) as first:
        first.post("/api/v1/system/auth/login", json={"token": settings.admin_token}).raise_for_status()
        path = "/api/v1/operations/discovery"
        first.put("/api/v1/operations/automation/settings", json={
            "discovery_enabled": True,
            "top_level_enabled": True,
            "top_level_auto_publish": True,
        }).raise_for_status()
        assert first.put(path, json={"enabled": True}).status_code == 405
        response = first.post("/api/v1/operations/automation/enable", json={"enabled": True}).raise_for_status().json()
        assert response["policy"]["enabled"]
        for _ in range(100):
            if any(row["status"] == "published" for row in first.get("/api/v1/operations/intents").json()):
                break
            time.sleep(0.01)
        intent = first.get("/api/v1/operations/intents").json()[0]
        assert intent["status"] == "published"
        queue = "/api/v1/operations/comments/workbench"
        assert first.get(f"{queue}?view=review").raise_for_status().json()["total"] == 0
        assert any(
            item["id"] == intent["id"]
            and item["status"] == "published"
            and item["video_id"] == intent["target"]["bvid"]
            for item in first.get(f"{queue}?view=history").raise_for_status().json()["items"]
        )
        if clear_account_cache:
            first.app.state.browsing.store.set("browsing_discovery_account", None)
    with TestClient(make_app(settings)) as second:
        second.post("/api/v1/system/auth/login", json={"token": settings.admin_token}).raise_for_status()
        state = second.get(path).json()
        assert state["state"] == "off" and not state["enabled"]
        assert state["last_round"] and state["sent"] == 1
        activity = second.get(path + "/records?recent=true").json()["activity"]
        assert any(row["status"] == "published" and row["title"] == "盐水实验" for row in activity)
        assert not second.get("/api/v1/operations/automation").json()["active_round"]
        assert second.get("/api/v1/operations/intents").json()[0]["status"] == "published"
        assert not second.app.state.bilibili_account.adapter.sent
        second.app.state.bilibili_account.credentials = {"sessdata": "another-session", "csrf": "another-csrf"}
        second.app.state.bilibili_account.adapter.account = "101"
        assert second.get(path).json()["last_round"] is None
        assert second.get(path + "/records?recent=true").json()["activity"] == []


def test_discovery_source_api_validates_and_uses_explicit_selection(admin):
    path = "/api/v1/operations/automation/settings"
    admin.put(path, json={"autonomous_topics": True, "keywords": []}).raise_for_status()
    for selection in (
        {"mode": "search", "keywords": [], "watch_videos": []},
        {"mode": "specified", "keywords": [], "watch_videos": ["bad-id"]},
    ):
        assert admin.put(path, json={"discovery_source": selection}).status_code == 400
    selection = {"mode": "popular", "keywords": ["旧词"], "watch_videos": []}
    response = admin.put(path, json={"discovery_source": selection})
    assert response.raise_for_status().json()["source"]["mode"] == "popular"
    settings = admin.get("/api/v1/operations/automation").json()["settings"]
    assert (
        settings["sources"] == ["popular"] and not settings["keywords"] and not settings["autonomous_topics"]
    )


def test_public_inbox_only_links_to_private_area_without_private_body(admin):
    assert admin.post("/api/v1/operations/automation/preflight").json()["account_id"] == "100"
    store = admin.app.state.store
    now = time.time()
    store.execute(
        "INSERT INTO browsing_events(id,account_id,kind,source_key,timestamp,status,payload,error,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
        (
            "public-event",
            "100",
            "mention",
            "source-1",
            now,
            "historical",
            json.dumps({"source_text": "公开问候"}),
            None,
            now,
        ),
    )
    for kind in ("user", "unknown"):
        store.execute(
            "INSERT INTO dm_inbox(platform,message_id,platform_user_id,display_name,content,sent_at,character_id,"
            "received_at,account_id,source_kind) VALUES(?,?,?,?,?,?,?,?,?,?)",
            ("bilibili", f"private-{kind}", "300", "用户", "PRIVATE_INBOX_SENTINEL", now, "whale", now, "100", kind),
        )
    inbox = admin.get("/api/v1/operations/inbox").json()
    assert inbox["items"][0]["kind"] == "mention"
    assert inbox["private_count"] == 1 and inbox["private_href"] == "#messages"
    assert "PRIVATE_INBOX_SENTINEL" not in json.dumps(inbox)
    assert "content" not in inbox


def test_parent_start_preserves_permissions_and_uses_latest_saved_settings(admin):
    assert (
        admin.put(
            "/api/v1/operations/automation/settings",
            json={"reply_enabled": False, "reply_auto_publish": False, "max_per_hour": 2},
        ).status_code
        == 200
    )
    assert admin.post("/api/v1/operations/automation/enable", json={"enabled": True}).status_code == 200
    during = admin.get("/api/v1/operations/automation").json()["effective"]["comments"]
    assert during["auto_reply"] is False and during["base"]["auto_reply"] is False
    assert during["automation_override"] is True
    assert admin.put("/api/v1/operations/automation/settings", json={"max_per_hour": 1}).status_code == 200
    message_base = admin.get("/api/v1/operations/messages").json()["policy"]["base"]
    assert admin.put("/api/v1/operations/messages/policy", json=message_base | {"max_per_hour": 3}).status_code == 200
    assert admin.post("/api/v1/operations/automation/enable", json={"enabled": False}).status_code == 200
    status = admin.get("/api/v1/operations/automation").json()
    assert status["base"]["comments"]["max_replies_per_hour"] == 1
    assert status["effective"]["comments"]["auto_reply"] is False
    assert status["base"]["messages"]["max_per_hour"] == 3
    assert status["effective"]["messages"]["auto_send"] is False
    assert admin.app.state.bilibili_account.adapter.sent == []


def test_emergency_stop_survives_app_recreation_and_blocks_base_automatic_flags(settings):
    with TestClient(make_app(settings)) as first:
        first.post("/api/v1/system/auth/login", json={"token": settings.admin_token}).raise_for_status()
        first.put("/api/v1/operations/automation/settings", json={"reply_enabled": True, "reply_auto_publish": True}).raise_for_status()
        assert first.post("/api/v1/operations/automation/stop", json={"emergency": True}).status_code == 200
        policy = first.get("/api/v1/operations/automation").json()["effective"]["comments"]
        assert policy["base"]["auto_reply"] is True and policy["auto_reply"] is False
    with TestClient(make_app(settings)) as second:
        second.post("/api/v1/system/auth/login", json={"token": settings.admin_token}).raise_for_status()
        status = second.get("/api/v1/operations/automation").json()
        assert status["policy"]["emergency"] is True and status["policy"]["enabled"] is False
        assert status["base"]["comments"]["auto_reply"] is True
        assert status["effective"]["comments"]["auto_reply"] is False
        assert status["effective"]["messages"]["auto_send"] is False
        assert second.post("/api/v1/operations/automation/enable", json={"enabled": True}).status_code == 400
        assert second.get("/api/v1/operations/rounds").json() == []
        assert second.post("/api/v1/operations/automation/reset-stop").status_code == 200
        restored = second.get("/api/v1/operations/automation").json()
        assert restored["policy"]["emergency"] is False and restored["policy"]["enabled"] is False
        assert restored["effective"]["comments"]["auto_reply"] is False
        assert restored["base"]["comments"]["auto_reply"] is True
        assert second.app.state.bilibili_account.adapter.sent == []


def test_automation_settings_accepts_permission_matrix_with_extra_keys(admin):
    # Tests that frontend matrix auto-save filters extra parameters
    # and correctly saves the automatic release permission tiers.
    payload = {
        "top_level_enabled": True,
        "top_level_auto_publish": True,
        "reply_enabled": True,
        "reply_auto_publish": True,
        "video_like_enabled": True,
        "video_like_auto_publish": True,
        "video_fav_enabled": False,
        "video_fav_auto_publish": False,
        "max_replies_per_video": 3,
        "max_per_day": 25,
    }
    response = admin.put("/api/v1/operations/automation/settings", json=payload)
    assert response.status_code == 200
    data = response.json()
    assert data["settings"]["top_level_auto_publish"] is True
    assert data["settings"]["reply_auto_publish"] is True
    assert data["settings"]["video_like_auto_publish"] is True
    assert data["settings"]["max_per_day"] == 25


@pytest.mark.parametrize(
    ("per_video", "hourly", "daily", "message_hourly", "message_daily"),
    [(50, 100, 500, 80, 400), (0, 0, 0, 0, 0)],
)
def test_configured_send_quotas_round_trip(admin, per_video, hourly, daily, message_hourly, message_daily):
    account = {"max_per_hour": hourly, "max_per_day": daily}
    browsing = account | {"max_replies_per_video": per_video}
    messages = {"max_per_hour": message_hourly, "max_per_day": message_daily}
    admin.put("/api/v1/operations/automation/settings", json=browsing).raise_for_status()
    admin.put("/api/v1/operations/messages/policy", json=messages).raise_for_status()

    status = admin.get("/api/v1/operations/automation").json()
    assert {key: status["settings"][key] for key in browsing} == browsing
    assert {key: status["policy"][key] for key in account} == account
    assert {key: status["base"]["messages"][key] for key in messages} == messages


def test_removed_comment_policy_routes_cannot_change_permissions_or_credentials(admin):
    before = admin.get("/api/v1/operations/automation").json()["settings"]
    for method in ("GET", "PUT"):
        response = admin.request(method, "/api/v1/operations/comments/policy", json={"auto_reply": True})
        assert response.status_code == 404
    assert admin.get("/api/v1/operations/automation").json()["settings"] == before
