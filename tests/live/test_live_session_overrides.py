"""Tests for L0 control plane helpers, live session overrides, presets, schedules, and LiveFacade."""

from __future__ import annotations

import json
import sqlite3

import pytest
from pydantic import ValidationError

from tuber_studio.core.config import ROOT, Settings
from tuber_studio.core.control_plane import (
    ControlOp,
    compute_scope_hash,
    expand_dotted_dict,
    merge_effective_dict,
)
from tuber_studio.core.store import Store
from tuber_studio.live.facade import (
    LIVE_INTERNAL_ONLY_FIELDS,
    LIVE_SESSION_PRESETS,
    LiveControlProvider,
    LiveScheduleCreate,
    LiveSession,
    build_presets,
    build_session_presets,
    create_live_facade,
    live_facade,
)


def _character_seeds() -> list[dict]:
    return json.loads((ROOT / "config/characters.json").read_text(encoding="utf-8"))


class _OverlayRecorder:
    def __init__(self) -> None:
        self.messages: list[dict] = []

    async def send_json(self, message: dict) -> None:
        self.messages.append(message)


def test_control_plane_merge_and_scope_hash():
    expanded = expand_dotted_dict(
        {"scene.oc_variant": "q", "interactive_rules.turtle_soup.enabled": False}
    )
    assert expanded == {
        "scene": {"oc_variant": "q"},
        "interactive_rules": {"turtle_soup": {"enabled": False}},
    }
    base = {
        "scene": {"obs_layout": "game", "oc_variant": "mature"},
        "interactive_rules": {"turtle_soup": {"enabled": True, "min_coin": 10}},
    }
    merged = merge_effective_dict(base, expanded)
    assert merged["scene"] == {"obs_layout": "game", "oc_variant": "q"}
    assert merged["interactive_rules"]["turtle_soup"] == {"enabled": False, "min_coin": 10}
    assert base["scene"]["oc_variant"] == "mature"
    assert compute_scope_hash("acct:char", merged) == compute_scope_hash("acct:char", merged)


@pytest.mark.asyncio
async def test_session_presets_macro_expansion_and_explicit_override(runtime):
    facade = live_facade(runtime)
    provider = facade.control_provider()
    assert isinstance(provider, LiveControlProvider)
    assert set(LIVE_SESSION_PRESETS) == {"chat_only", "karaoke", "game"}
    assert [p["id"] for p in build_presets()] == ["multi_game_chat", "device_and_shows", "late_night_llm"]
    assert [p["id"] for p in build_session_presets()] == ["chat_only", "karaoke", "game"]

    # Base starts with game layout and mature OC
    facade.set_layout(layout="game", locked=False, scope="persistent")
    facade.set_oc_variant("mature", scope="persistent")
    facade.set_music_enabled(True, scope="persistent")

    # chat_only preset
    facade.apply_session_preset("chat_only")
    assert facade.layout_state() == {"active_layout": "chat", "layout_locked": True}
    assert facade.music_enabled() is False
    rules = facade.interactive_rules()
    assert rules["draw_and_guess"]["enabled"] is False
    assert rules["turtle_soup"]["enabled"] is False
    assert rules["roast_radio"]["enabled"] is False
    assert rules["game_livestream"]["enabled"] is False
    assert facade.rundown_status()["plan"]["name"] == "纯闲聊陪伴场"
    # Base untouched
    assert runtime.live.media.base_layout_state() == {"active_layout": "game", "layout_locked": False}
    assert runtime.live.online_songs.base_config()["enabled"] is True

    # karaoke preset
    facade.apply_session_preset("karaoke")
    assert facade.layout_state() == {"active_layout": "karaoke", "layout_locked": True}
    assert facade.music_enabled() is True
    rules = facade.interactive_rules()
    assert rules["draw_and_guess"]["enabled"] is False
    assert rules["turtle_soup"]["enabled"] is False
    assert rules["game_livestream"]["enabled"] is False
    assert facade.rundown_status()["plan"]["name"] == "纯听歌点歌场"

    # game preset
    facade.apply_session_preset("game")
    assert facade.layout_state() == {"active_layout": "game", "layout_locked": False}
    assert facade.interactive_rules()["game_livestream"]["enabled"] is True
    assert facade.rundown_status()["plan"]["name"] == "游戏互动专场"

    # Macro expansion: chat_only + explicit music.enabled=True + scene.oc_variant="q"
    facade.clear_overrides()
    expanded_ops = provider.expand_macros(
        [
            ControlOp(domain="live", target="preset", value="chat_only"),
            ControlOp(domain="live", target="music.enabled", value=True),
            ControlOp(domain="live", target="scene.oc_variant", value="q"),
        ]
    )
    targets = [op.target for op in expanded_ops]
    assert targets.count("music.enabled") == 1
    for op in expanded_ops:
        await provider.apply_op(runtime, op, scope="session")
    assert facade.layout_state() == {"active_layout": "chat", "layout_locked": True}
    assert facade.music_enabled() is True
    assert facade.oc_variant() == "q"
    assert facade.interactive_rules()["turtle_soup"]["enabled"] is False


@pytest.mark.asyncio
async def test_overrides_persist_across_restart_and_auto_clear_on_stop(tmp_path, runtime):
    facade = live_facade(runtime)
    facade.set_oc_variant("mature", scope="persistent")
    facade.set_layout(layout="game", locked=False, scope="persistent")
    facade.set_music_enabled(True, scope="persistent")
    facade.update_live_options({"idle_text": "默认台词"}, scope="persistent")

    # Apply session overrides and stage one for next session as well
    facade.apply_session_preset("chat_only", overrides={"scene.oc_variant": "q"})
    facade.update_live_options({"idle_text": "今晚静静聊"})
    assert facade.active_overrides()["active"] is True

    # Simulate restart by opening a fresh Store + LiveSession on the same sqlite DB
    db_path = tmp_path / "restart.sqlite3"
    seeds = _character_seeds()
    rt_settings = Settings(runtime=tmp_path / "restart_data")
    rt_settings.data["features"]["live_enabled"] = True

    class _DummyRuntime:
        def __init__(self, st, s):
            self.settings = st
            self.store = s
            self.character = s.character()
            self.error = None
            self.daily_memory = runtime.daily_memory
            self.relationships = runtime.relationships
            self.cache = runtime.cache
            self.llm = runtime.llm

        async def control(self, action):
            return await self.live.control(action)

        def status(self):
            return {"state": self.live.state}

    store1 = Store(db_path, seeds)
    try:
        rt1 = _DummyRuntime(rt_settings, store1)
        rt1.live = LiveSession(rt1)
        f1 = create_live_facade(rt1.live)
        f1.set_oc_variant("mature", scope="persistent")
        f1.set_layout(layout="game", locked=False, scope="persistent")
        f1.set_music_enabled(True, scope="persistent")
        f1.apply_session_preset("chat_only", overrides={"scene.oc_variant": "q"})
        f1.update_live_options({"idle_text": "今晚静静聊"})
        assert f1.active_overrides()["active"] is True
    finally:
        store1.close()

    store2 = Store(db_path, seeds)
    try:
        rt2 = _DummyRuntime(rt_settings, store2)
        rt2.live = LiveSession(rt2)
        f2 = create_live_facade(rt2.live)
        assert f2.active_overrides()["active"] is True
        assert f2.active_overrides()["preset_id"] == "chat_only"
        assert f2.oc_variant() == "q"
        assert f2.layout_state() == {"active_layout": "chat", "layout_locked": True}
        assert f2.music_enabled() is False
        assert f2.live_options()["idle_text"] == "今晚静静聊"
    finally:
        store2.close()

    # Test staged override activation on start + auto-clear on stop
    rt2_settings = Settings(runtime=tmp_path / "rt2")
    rt2_settings.data["features"]["live_enabled"] = True
    store_rt = Store(tmp_path / "rt2.sqlite3", seeds)
    try:
        rt = _DummyRuntime(rt2_settings, store_rt)
        rt.live = LiveSession(rt)
        f = create_live_facade(rt.live)
        overlay = _OverlayRecorder()
        rt.live.overlay = overlay

        f.set_oc_variant("mature", scope="persistent")
        f.set_layout(layout="game", locked=False, scope="persistent")
        f.set_music_enabled(True, scope="persistent")

        rt.live.overrides.stage_for_next_session(
            {"scene.obs_layout": "chat", "scene.layout_locked": True, "scene.oc_variant": "q", "music.enabled": False},
            preset_id="chat_only",
        )
        assert f.active_overrides()["active"] is False

        await rt.live.control("start")
        assert f.active_overrides()["active"] is True
        assert f.oc_variant() == "q"
        assert f.layout_state() == {"active_layout": "chat", "layout_locked": True}
        assert f.music_enabled() is False
        assert any(msg.get("type") == "scene" for msg in overlay.messages)

        overlay.messages.clear()
        await rt.live.control("stop")
        assert f.active_overrides()["active"] is False
        assert f.oc_variant() == "mature"
        assert f.layout_state() == {"active_layout": "game", "layout_locked": False}
        assert f.music_enabled() is True
        assert {"type": "scene"} in overlay.messages
    finally:
        store_rt.close()


def test_web_ui_facade_edits_preserve_base_when_override_active(runtime):
    facade = live_facade(runtime)
    facade.set_oc_variant("mature", scope="persistent")
    facade.set_layout(layout="game", locked=False, scope="persistent")
    facade.set_music_enabled(True, scope="persistent")
    facade.update_live_options({"idle_text": "基础台词"}, scope="persistent")
    facade.update_fine_settings({"turtle_soup": {"max_questions": 20}}, scope="persistent")
    facade.save_scene_config({"title": "基础舞台"}, layout="chat", scope="persistent")

    # Enter session override mode
    facade.apply_session_preset("chat_only")

    # Regular facade edits (no scope arg) should update active override, NOT Base
    facade.set_oc_variant("q")
    facade.set_layout(layout="karaoke", locked=False)
    facade.set_music_enabled(True)
    facade.update_live_options({"idle_text": "临时台词"})
    facade.update_interactive_rules({"roast_radio": {"enabled": True}})
    facade.update_fine_settings({"turtle_soup": {"max_questions": 35}})
    facade.save_scene_config({"title": "临时舞台"})

    assert facade.oc_variant() == "q"
    assert facade.layout_state() == {"active_layout": "karaoke", "layout_locked": False}
    assert facade.music_enabled() is True
    assert facade.live_options()["idle_text"] == "临时台词"
    assert facade.interactive_rules()["roast_radio"]["enabled"] is True
    assert facade.fine_settings()["turtle_soup"]["max_questions"] == 35
    assert facade.scene_config()["title"] == "临时舞台"

    # Base in store remains completely unchanged
    assert runtime.live.oc_avatar.get_variant() == "mature"
    assert runtime.live.media.base_layout_state() == {"active_layout": "game", "layout_locked": False}
    assert runtime.live.base_options().idle_text == "基础台词"
    assert runtime.live.base_fine_settings()["turtle_soup"]["max_questions"] == 20
    assert runtime.live.media.base_scene("chat")["title"] == "基础舞台"

    # Explicit scope="persistent" writes Base
    facade.update_live_options({"idle_text": "新基础台词"}, scope="persistent")
    assert runtime.live.base_options().idle_text == "新基础台词"


@pytest.mark.asyncio
async def test_live_schedule_session_override_lifecycle_and_validation(tmp_path, runtime):
    # Verify idempotent ALTER TABLE migration on legacy table without session_override column
    legacy_db = tmp_path / "legacy_sched.sqlite3"
    conn = sqlite3.connect(legacy_db)
    conn.execute(
        """
        CREATE TABLE live_schedules(
            id TEXT PRIMARY KEY, kind TEXT NOT NULL, label TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL, enabled INTEGER NOT NULL DEFAULT 1,
            start_at REAL, end_at REAL, duration_minutes INTEGER,
            start_time TEXT, end_time TEXT, weekdays TEXT NOT NULL DEFAULT '[]',
            timezone TEXT NOT NULL DEFAULT 'Asia/Taipei',
            base_duration_minutes INTEGER NOT NULL DEFAULT 60,
            max_overtime_minutes INTEGER NOT NULL DEFAULT 120,
            extension_step_minutes INTEGER NOT NULL DEFAULT 15,
            auto_pause_operations INTEGER NOT NULL DEFAULT 1,
            paused_operations INTEGER NOT NULL DEFAULT 0,
            paused_ops_snapshot TEXT NOT NULL DEFAULT '{}',
            last_run_key TEXT NOT NULL DEFAULT '', last_error TEXT,
            created_at REAL NOT NULL, updated_at REAL NOT NULL
        )
        """
    )
    conn.commit()
    conn.close()

    legacy_store = Store(legacy_db, _character_seeds())
    try:
        from tuber_studio.live.session.schedules import LiveSchedules

        class _LiveStub:
            def __init__(self, st):
                self.runtime = runtime
                self.store = st
                self.settings = runtime.settings

        LiveSchedules(_LiveStub(legacy_store))
        cols = {r[1] for r in legacy_store.db.execute("PRAGMA table_info(live_schedules)")}
        assert "session_override" in cols
    finally:
        legacy_store.close()

    # Reject unexpected / T2 keys in session_override
    with pytest.raises(ValidationError):
        LiveScheduleCreate(
            kind="duration",
            duration_minutes=60,
            session_override={"system.database_cleanup": True},
        )
    with pytest.raises(ValidationError):
        LiveScheduleCreate(
            kind="duration",
            duration_minutes=60,
            session_override={"operations.auto_publish": True},
        )

    # Full schedule lifecycle: scheduled -> active (applies override) -> ended (clears override)
    facade = live_facade(runtime)
    facade.set_oc_variant("mature", scope="persistent")
    facade.set_layout(layout="game", locked=False, scope="persistent")
    facade.set_music_enabled(True, scope="persistent")
    overlay = _OverlayRecorder()
    runtime.live.overlay = overlay

    t0 = 1_800_000_000.0
    sched = await runtime.live.live_schedules.create(
        LiveScheduleCreate(
            kind="once_window",
            label="今晚纯聊天",
            start_at=t0 + 600,
            end_at=t0 + 3600,
            session_override={"preset": "chat_only", "scene.oc_variant": "q"},
        ),
        now=t0,
    )
    assert sched["status"] == "scheduled"
    assert sched["session_override"]["scene"]["oc_variant"] == "q"
    assert facade.active_overrides()["active"] is False
    assert facade.oc_variant() == "mature"

    # Enter active window
    await runtime.live.live_schedules.tick(now=t0 + 601)
    assert runtime.live.state == "live"
    assert facade.active_overrides()["active"] is True
    assert facade.active_overrides()["scope"] == "schedule"
    assert facade.oc_variant() == "q"
    assert facade.layout_state() == {"active_layout": "chat", "layout_locked": True}
    assert facade.music_enabled() is False

    # Window ends -> enters winding_down -> completes wind-down & restores Base
    await runtime.live.live_schedules.tick(now=t0 + 3601)
    assert runtime.live.state == "winding_down"
    await runtime.live._complete_wind_down_immediately()
    assert runtime.live.state == "stopped"
    assert facade.active_overrides()["active"] is False
    assert facade.oc_variant() == "mature"
    assert facade.layout_state() == {"active_layout": "game", "layout_locked": False}
    assert facade.music_enabled() is True


@pytest.mark.asyncio
async def test_rundown_segment_controls_and_provider_snapshots(runtime):
    facade = live_facade(runtime)
    provider = facade.control_provider()
    assert provider.internal_only_fields() == LIVE_INTERNAL_ONLY_FIELDS

    await runtime.control("start")
    await runtime.live.rundown.start(mode="direct_rundown", now=1000.0)
    before_rem = runtime.live.rundown.state(now=1000.0)["remaining_seconds"]
    facade.extend_rundown_segment(10)
    after_rem = runtime.live.rundown.state(now=1000.0)["remaining_seconds"]
    assert after_rem > before_rem

    await facade.skip_rundown_segment()
    assert runtime.live.rundown.state(now=1000.0)["current_index"] == 1

    await facade.jump_rundown_segment("seg-closing-chat")
    assert runtime.live.rundown.state(now=1000.0)["current_segment"]["id"] == "seg-closing-chat"

    snap = provider.read_snapshot(runtime, scope="session")
    assert "scene" in snap and "music" in snap and "interactive_rules" in snap
    assert provider.read_value(runtime, "scene.oc_variant", scope="session") in {"mature", "q"}

    await runtime.control("stop")
    assert provider.active_overrides(runtime)["active"] is False
