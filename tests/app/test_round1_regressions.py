"""Regression tests for Round 1 app, system, persona, and chat/heartbeat fixes."""

from __future__ import annotations

import json
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient

from tuber_studio.app import create_app
from tuber_studio.core.config import Settings
from tuber_studio.core.models import BilibiliOwner


def test_chat_sessions_and_heartbeat_digest_endpoints(settings):
    with TestClient(create_app(settings)) as client:
        headers = {"Authorization": "Bearer " + settings.admin_token}
        runtime = client.app.state.runtime

        # CCH-001: /api/v1/agent/chat/sessions returns active session and grouped turn counts
        initial = client.get("/api/v1/agent/chat/sessions", headers=headers)
        assert initial.status_code == 200, initial.text
        init_data = initial.json()
        assert init_data["character_id"] == runtime.character["id"]
        assert init_data["active_conversation_id"]
        assert len(init_data["sessions"]) == 1
        assert init_data["sessions"][0]["active"] is True
        assert init_data["sessions"][0]["turn_count"] == 0

        # Insert a turn and verify session aggregation
        now = time.time()
        char = runtime.character
        conv_id = init_data["active_conversation_id"]
        runtime.store.execute(
            "INSERT INTO operator_chat_turns VALUES (?,?,?,?,?,?)",
            (
                "11111111-1111-4111-8111-111111111111",
                char["id"],
                char["version"],
                "今天状态怎么样？",
                json.dumps(
                    {
                        "reply_text": "挺好的呀。",
                        "account_id": "",
                        "conversation_id": conv_id,
                    },
                    ensure_ascii=False,
                ),
                now,
            ),
        )
        populated = client.get("/api/v1/agent/chat/sessions", headers=headers)
        assert populated.status_code == 200
        pop_data = populated.json()
        assert pop_data["sessions"][0]["conversation_id"] == conv_id
        assert pop_data["sessions"][0]["turn_count"] == 1
        assert pop_data["sessions"][0]["last_message"] == "今天状态怎么样？"

        # CCH-002: /api/v1/system/heartbeat/digest returns 200 valid JSON without error
        digest = client.get("/api/v1/system/heartbeat/digest", headers=headers)
        assert digest.status_code == 200, digest.text
        digest_data = digest.json()
        assert digest_data["character_id"] == char["id"]
        assert "daily_digest_enabled" in digest_data
        assert "daily_digest_time" in digest_data
        assert set(digest_data["delivered"]) == {"replies", "dms", "dynamics", "likes", "coins"}
        assert isinstance(digest_data["summary"], str) and digest_data["summary"]


def test_stale_262144_stripped_in_model_card_mode_and_system_settings_surfaces_verified_131072(
    tmp_path, monkeypatch
):
    config_path = tmp_path / "studio.json"
    defaults = Settings(runtime=tmp_path)
    stale = json.loads(json.dumps(defaults.data))
    stale["omni"].update(
        context_source="model_card",
        context_tokens=262144,
        native_context_tokens=262144,
        auto_compact_token_limit=235929,
    )
    config_path.write_text(json.dumps(stale, ensure_ascii=False), encoding="utf-8")

    loaded = Settings(runtime=tmp_path)
    assert "context_tokens" not in loaded.data["omni"]
    assert "native_context_tokens" not in loaded.data["omni"]
    assert "auto_compact_token_limit" not in loaded.data["omni"]

    from tests.support.fake_providers import OfflineChat
    from tuber_studio.app import runtime as runtime_module

    class _ModelCardChat(OfflineChat):
        uses_model_card = True
        profile_error = None
        capacity_source = "model_card"
        server_tokens = 131072
        capacity_window = 131072

    monkeypatch.setattr(runtime_module, "create_llm", lambda current: _ModelCardChat())
    monkeypatch.setattr(runtime_module, "create_chat_llm", lambda current: _ModelCardChat())
    monkeypatch.setattr(runtime_module, "create_operation_llm", lambda current: _ModelCardChat())

    with TestClient(create_app(loaded)) as client:
        headers = {"Authorization": "Bearer " + loaded.admin_token}
        res = client.get("/api/v1/system/settings", headers=headers)
        assert res.status_code == 200, res.text
        omni = res.json()["omni"]
        assert omni["context_tokens"] == 131072
        assert omni["native_context_tokens"] == 131072
        assert "auto_compact_token_limit" not in omni
        window = client.get("/api/v1/system/status", headers=headers).raise_for_status().json()["context"]
        assert window["verified"] and window["configured_tokens"] == 131072


@pytest.mark.parametrize("awaiting_model_card", [False, True])
def test_context_status_and_settings_when_no_gateway_window_has_been_reported(tmp_path, monkeypatch, awaiting_model_card):
    from tests.support.fake_providers import OfflineChat
    from tuber_studio.app import runtime as runtime_module

    monkeypatch.setenv("TUBER_CONFIG", str(tmp_path / "studio.json"))
    settings = Settings(runtime=tmp_path)

    class UnreportedChat(OfflineChat):
        config = {}
        uses_model_card = awaiting_model_card
        server_tokens = None

    for name in ("create_llm", "create_chat_llm", "create_operation_llm"):
        monkeypatch.setattr(runtime_module, name, lambda current: UnreportedChat())

    with TestClient(create_app(settings)) as client:
        headers = {"Authorization": "Bearer " + settings.admin_token}
        system = client.get("/api/v1/system/settings", headers=headers).raise_for_status().json()
        assert "context_tokens" not in system["omni"] and "native_context_tokens" not in system["omni"]
        status = client.get("/api/v1/system/status", headers=headers).raise_for_status().json()
        window = status["context"]
        assert not window["verified"]
        for field in ("configured_tokens", "server_tokens", "native_tokens", "retained_user_token_budget", "occupancy_percent"):
            assert window[field] is None
        brain = client.get("/api/v1/live/brain", headers=headers).raise_for_status().json()["cognitive_brain"]
        assert brain["configured_tokens"] is None and brain["occupancy_percent"] is None


def test_artwork_references_concurrent_thumbnails_never_return_400_and_owner_alt_uids_roundtrip(
    settings,
):
    from io import BytesIO

    from PIL import Image

    buf = BytesIO()
    Image.new("RGBA", (32, 32), (10, 120, 220, 255)).save(buf, "PNG")
    png_bytes = buf.getvalue()

    with TestClient(create_app(settings)) as client:
        headers = {"Authorization": "Bearer " + settings.admin_token}
        for variant in ("q", "mature"):
            up = client.put(
                f"/api/v1/persona/artwork-references/whale/{variant}",
                headers=headers | {"Content-Type": "image/png"},
                content=png_bytes,
            )
            assert up.status_code == 200, up.text

        listing = client.get("/api/v1/persona/artwork-references/whale", headers=headers)
        assert listing.status_code == 200, listing.text
        variants = listing.json()["variants"]
        urls = [
            variants[name]["thumbnail_url"]
            for name in ("q", "mature")
            if variants.get(name, {}).get("available") and variants[name].get("thumbnail_url")
        ]
        assert len(urls) == 2

        # BUG-R1-01: Concurrent thumbnail requests must all return 200 PNG without Store race 400s
        def fetch_one(url: str) -> int:
            return client.get(url, headers=headers).status_code

        with ThreadPoolExecutor(max_workers=6) as pool:
            statuses = list(pool.map(fetch_one, urls * 4))
        assert statuses == [200] * len(urls) * 4

        # persona-01: bilibili_owner.alt_uids persists cleanly on PUT /characters/{id}
        runtime = client.app.state.runtime

        async def fake_owner_profile(account=None):
            return BilibiliOwner(uid="672516515", name="愛染橋", avatar_url=None)

        runtime.account.owner_profile = fake_owner_profile
        card = client.get("/api/v1/persona/characters/whale", headers=headers).json()
        card["bilibili_owner"] = {
            "uid": "672516515",
            "name": "愛染橋",
            "alt_uids": ["111222333", "444555666"],
        }
        updated = client.put("/api/v1/persona/characters/whale", headers=headers, json=card)
        assert updated.status_code == 200, updated.text
        assert updated.json()["bilibili_owner"]["alt_uids"] == ["111222333", "444555666"]

        # Updating alt_uids alone while primary uid matches previous_owner preserves alt_uids
        card2 = updated.json()
        card2["bilibili_owner"]["alt_uids"] = ["999888777"]
        updated2 = client.put("/api/v1/persona/characters/whale", headers=headers, json=card2)
        assert updated2.status_code == 200, updated2.text
        assert updated2.json()["bilibili_owner"]["alt_uids"] == ["999888777"]
