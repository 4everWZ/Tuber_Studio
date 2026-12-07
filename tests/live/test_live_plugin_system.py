"""Tests for pluggable LivePlugin platform, 2-layer mutex, rotation, chat integration, and mid-match wind-down."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest
from fastapi.testclient import TestClient

from tuber_studio.app import create_app
from tuber_studio.core.control_plane import ControlOp
from tuber_studio.core.live_plugins import (
    GiftResolution,
    LivePluginSessionConfig,
    LiveSessionHost,
    PluginActionSpec,
    PluginEventOutcome,
    PluginManifest,
)
from tuber_studio.core.models import Event, Reply
from tuber_studio.live.facade import LiveControlProvider, live_facade


class ChineseChessPlugin:
    """Standalone zero-core-edit mock turn-based game plugin implementing LivePlugin."""

    manifest = PluginManifest(
        id="chinese_chess",
        name="中国象棋",
        category="game",
        description="观众弹幕走棋的对弈象棋插件",
        exclusive_slots=["stage_activity"],
        can_rotate=True,
        graceful_boundary="round_end",
        default_enabled=True,
        default_layout="game",
        actions=[
            PluginActionSpec(action="new_match", label="开新对局"),
            PluginActionSpec(action="make_move", label="走一步棋"),
            PluginActionSpec(action="resign", label="认输结束"),
        ],
    )

    def __init__(self) -> None:
        self.in_match: bool = False
        self.moves: list[str] = []
        self.turn: str = "viewer"

    def status(self, host: LiveSessionHost) -> dict[str, Any]:
        return {
            "in_match": self.in_match,
            "moves": list(self.moves),
            "turn": self.turn,
        }

    def is_active(self, host: LiveSessionHost) -> bool:
        return self.in_match

    def has_blocking_task(self, host: LiveSessionHost) -> bool:
        return self.in_match

    async def on_activate(self, host: LiveSessionHost) -> dict[str, Any]:
        return {"plugin_id": self.manifest.id, "in_match": self.in_match}

    async def on_deactivate(self, host: LiveSessionHost, *, graceful: bool = True) -> dict[str, Any]:
        if not graceful:
            self.in_match = False
        return {"plugin_id": self.manifest.id, "in_match": self.in_match}

    async def on_event(
        self,
        host: LiveSessionHost,
        event: Any,
        gift_resolution: GiftResolution | None = None,
    ) -> PluginEventOutcome | None:
        ev_type = event.type if hasattr(event, "type") else event.get("type")
        text = str((event.text if hasattr(event, "text") else event.get("text")) or "").strip()
        display_name = str((event.display_name if hasattr(event, "display_name") else event.get("display_name")) or "观众")

        if ev_type == "chat" and text == "#象棋开局":
            if host.state == "winding_down":
                return None
            self.in_match = True
            self.moves.clear()
            return PluginEventOutcome(
                plugin_id=self.manifest.id,
                kind="chess_start",
                needs_llm_reply=True,
                summary=f"{display_name} 发起了象棋对局",
                data={"in_match": True, "starter": display_name},
                fallback_text="象棋对局开始，请红方先走！",
                suppress_further_dispatch=True,
            )

        if ev_type == "chat" and self.in_match:
            if text in {"炮二平五", "马二进三", "车一平二"}:
                self.moves.append(text)
                return PluginEventOutcome(
                    plugin_id=self.manifest.id,
                    kind="chess_move",
                    needs_llm_reply=True,
                    summary=f"{display_name} 走棋：{text}",
                    data={"move": text, "move_count": len(self.moves)},
                    fallback_text=f"收到{display_name}的着法：{text}",
                    suppress_further_dispatch=True,
                )
            if text == "#认输":
                self.in_match = False
                return PluginEventOutcome(
                    plugin_id=self.manifest.id,
                    kind="chess_end",
                    needs_llm_reply=True,
                    summary=f"{display_name} 结束了对局",
                    data={"in_match": False, "moves": len(self.moves)},
                    fallback_text="这盘棋下完啦，多谢指教！",
                    suppress_further_dispatch=True,
                )
        return None

    async def on_tick(self, host: LiveSessionHost, *, now: float | None = None) -> dict[str, Any] | None:
        return None

    async def execute_action(
        self,
        host: LiveSessionHost,
        action: str,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        payload = dict(params or {})
        if action == "new_match":
            self.in_match = True
            self.moves.clear()
            return {"in_match": True}
        if action == "make_move":
            move = str(payload.get("move") or "炮二平五")
            self.in_match = True
            self.moves.append(move)
            return {"in_match": True, "move": move, "moves": list(self.moves)}
        if action == "resign":
            self.in_match = False
            return {"in_match": False}
        raise ValueError(f"未知象棋动作: {action}")

    def prompt_context(self, host: LiveSessionHost, event: Any = None) -> dict[str, Any] | None:
        if not self.in_match:
            return None
        return {"in_match": True, "moves": list(self.moves)}


class _NonRotatableSlotPlugin:
    manifest = PluginManifest(
        id="locked_stage",
        name="独占舞台插件",
        category="show",
        exclusive_slots=["stage_activity"],
        can_rotate=False,
        default_enabled=False,
    )

    def status(self, host): return {}
    def is_active(self, host): return False
    def has_blocking_task(self, host): return False
    async def on_activate(self, host): return {}
    async def on_deactivate(self, host, *, graceful=True): return {}
    async def on_event(self, host, event, gift_resolution=None): return None
    async def on_tick(self, host, *, now=None): return None
    async def execute_action(self, host, action, params=None): return {}
    def prompt_context(self, host, event=None): return None


class _ConflictingPlugin:
    manifest = PluginManifest(
        id="conflict_a",
        name="冲突插件A",
        category="capability",
        exclusive_slots=["none"],
        conflicts_with=["ambient_chat"],
        config_mutex_groups=["group_alpha"],
        requires=["missing_dep"],
        can_rotate=False,
        default_enabled=False,
    )

    def status(self, host): return {}
    def is_active(self, host): return False
    def has_blocking_task(self, host): return False
    async def on_activate(self, host): return {}
    async def on_deactivate(self, host, *, graceful=True): return {}
    async def on_event(self, host, event, gift_resolution=None): return None
    async def on_tick(self, host, *, now=None): return None
    async def execute_action(self, host, action, params=None): return {}
    def prompt_context(self, host, event=None): return None


class _MutexGroupPeerPlugin:
    manifest = PluginManifest(
        id="conflict_b",
        name="冲突插件B",
        category="capability",
        exclusive_slots=["none"],
        config_mutex_groups=["group_alpha"],
        can_rotate=False,
        default_enabled=False,
    )

    def status(self, host): return {}
    def is_active(self, host): return False
    def has_blocking_task(self, host): return False
    async def on_activate(self, host): return {}
    async def on_deactivate(self, host, *, graceful=True): return {}
    async def on_event(self, host, event, gift_resolution=None): return None
    async def on_tick(self, host, *, now=None): return None
    async def execute_action(self, host, action, params=None): return {}
    def prompt_context(self, host, event=None): return None


async def test_chinese_chess_zero_core_edit_live_and_chat_integration(runtime, monkeypatch):
    facade = live_facade(runtime)
    chess = ChineseChessPlugin()
    runtime.live.plugin_registry.register(chess)

    # Dynamic discovery in both live facade and control plane
    games = facade.available_chat_games()
    assert any(item["id"] == "chinese_chess" for item in games)
    actions = facade.available_plugin_actions()
    assert any(a["plugin_id"] == "chinese_chess" and a["action"] == "make_move" for a in actions)

    # ControlPlane can inspect & switch to chinese_chess
    provider = LiveControlProvider()
    await runtime.control("start")
    res = await provider.apply_op(
        runtime,
        ControlOp(domain="live", target="plugins.switch_active", value="chinese_chess"),
        scope="session",
    )
    assert res["plugin_id"] == "chinese_chess"
    assert facade.plugin_config()["active_slot_plugins"]["stage_activity"] == "chinese_chess"

    # Chat move advances match and triggers LLM with live_outcome (never skipped)
    seen_events: list[dict[str, Any]] = []

    async def fake_generate(messages, character, event_id, source_text=None):
        user_msg = next(m for m in messages if m["content"].startswith("当前观众消息："))
        seen_events.append(json.loads(user_msg["content"].split("：", 1)[1]))
        return Reply(spoken_text="好棋，炮二平五直接镇中！", reply_to=[event_id])

    monkeypatch.setattr(runtime.llm, "generate", fake_generate)

    start_res = await runtime.submit(Event(type="chat", display_name="棋手甲", text="#象棋开局"))
    assert start_res["status"] == "queued"
    assert chess.in_match is True

    move_res = await runtime.submit(Event(type="chat", display_name="棋手甲", text="炮二平五"))
    assert move_res["status"] == "queued"
    assert chess.moves == ["炮二平五"]

    # Process queued jobs via worker or wait briefly
    async with asyncio.timeout(3):
        while runtime.live.busy:
            await asyncio.sleep(0.02)

    assert len(seen_events) >= 2
    assert seen_events[0]["live_outcome"]["kind"] == "chess_start"
    assert seen_events[1]["live_outcome"]["kind"] == "chess_move"
    assert seen_events[1]["live_outcome"]["move"] == "炮二平五"


async def test_two_layer_mutex_and_free_composition(runtime):
    facade = live_facade(runtime)
    reg = runtime.live.plugin_registry
    chess = ChineseChessPlugin()
    reg.register(chess)
    reg.register(_NonRotatableSlotPlugin())
    reg.register(_ConflictingPlugin())
    reg.register(_MutexGroupPeerPlugin())

    # Layer 1: conflicts_with + missing_requirement + mutex_group
    bad_cfg = LivePluginSessionConfig(
        enabled_plugins=["ambient_chat", "conflict_a", "conflict_b"],
        active_slot_plugins={},
    )
    val = facade.validate_plugin_config(bad_cfg)
    assert val["valid"] is False
    kinds = {item["kind"] for item in val["conflicts"]}
    assert {"conflicts_with", "missing_requirement", "mutex_group"} <= kinds

    # Layer 1: non-rotatable slot clash
    slot_clash = LivePluginSessionConfig(
        enabled_plugins=["locked_stage", "draw_and_guess"],
        active_slot_plugins={"stage_activity": "locked_stage"},
    )
    val2 = facade.validate_plugin_config(slot_clash)
    assert val2["valid"] is False
    assert any(item["kind"] == "slot_not_rotatable" for item in val2["conflicts"])

    # Free composition 1: pure chat
    pure_chat = facade.save_plugin_config(
        LivePluginSessionConfig(enabled_plugins=["ambient_chat"], active_slot_plugins={}),
        scope="persistent",
    )
    assert pure_chat["enabled_plugins"] == ["ambient_chat"]

    # Free composition 2: single game + coexist capabilities
    single_game = facade.save_plugin_config(
        LivePluginSessionConfig(
            enabled_plugins=["ambient_chat", "overtime", "cold_director", "chinese_chess"],
            active_slot_plugins={"stage_activity": "chinese_chess"},
        ),
        scope="persistent",
    )
    assert single_game["active_slot_plugins"]["stage_activity"] == "chinese_chess"

    # Free composition 3: multi-game rotation pool + Layer 2 runtime mutex during mid-match
    facade.save_plugin_config(
        LivePluginSessionConfig(
            enabled_plugins=["ambient_chat", "overtime", "chinese_chess", "draw_and_guess"],
            active_slot_plugins={"stage_activity": "chinese_chess"},
            rotation_enabled=True,
            rotation_pool=["chinese_chess", "draw_and_guess"],
            rotation_trigger="round_end",
        ),
        scope="persistent",
    )
    await runtime.control("start")
    await facade.execute_plugin_action("chinese_chess", "new_match", request_id="m1")
    assert chess.in_match is True

    # Layer 2 blocks non-forced switch while match is in progress
    with pytest.raises(ValueError, match="阻塞任务"):
        await facade.switch_active_plugin("draw_and_guess", force=False)

    # Rotation defers while blocking task active
    rot_deferred = await reg.maybe_rotate(runtime.live, trigger="round_end")
    assert rot_deferred is not None and rot_deferred["deferred"] is True

    # Ending match allows rotation
    await facade.execute_plugin_action("chinese_chess", "resign", request_id="m2")
    rot_done = await reg.maybe_rotate(runtime.live, trigger="round_end")
    assert rot_done is not None and rot_done["rotated"] is True
    assert rot_done["plugin_id"] == "draw_and_guess"


async def test_mid_match_winding_down_waits_for_finish_then_farewells(runtime):
    facade = live_facade(runtime)
    chess = ChineseChessPlugin()
    runtime.live.plugin_registry.register(chess)
    await runtime.control("start")
    await facade.execute_plugin_action("chinese_chess", "new_match")

    wd = await facade.request_wind_down(reason="时间到了准备下播", source="manual")
    assert wd["active"] is True
    assert runtime.live.state == "winding_down"
    assert any(item["id"] == "chinese_chess" for item in wd["blocking_tasks"])

    # New rounds or songs are blocked during winding_down
    song_blocked = await runtime.submit(Event(type="song", display_name="路人", text="晴天"))
    assert song_blocked["status"] == "filtered"
    await runtime.submit(Event(type="chat", display_name="路人", text="#海龟汤"))
    assert runtime.live.turtle_soup.is_active() is False

    # Active match move still works
    move_res = await runtime.submit(Event(type="chat", display_name="棋手", text="炮二平五"))
    assert move_res["status"] == "queued"

    # Finish match -> worker completes wind-down automatically with farewell -> stopped
    await runtime.submit(Event(type="chat", display_name="棋手", text="#认输"))
    async with asyncio.timeout(3):
        while runtime.live.state != "stopped":
            await asyncio.sleep(0.02)

    assert runtime.live.state == "stopped"
    assert runtime.live._last_farewell_text


def test_live_plugin_rest_routes(settings):
    with TestClient(create_app(settings)) as client:
        assert client.get("/api/v1/live/plugins").status_code == 401
        client.post("/api/v1/system/auth/login", json={"token": settings.admin_token}).raise_for_status()

        listing = client.get("/api/v1/live/plugins").raise_for_status().json()
        assert listing["plugins"]
        assert "enabled_plugins" in listing["config"]
        assert listing["available_games"]
        assert listing["available_actions"]

        val_res = client.post(
            "/api/v1/live/plugins/validate",
            json={"enabled_plugins": ["ambient_chat", "draw_and_guess"], "active_slot_plugins": {"stage_activity": "draw_and_guess"}},
        ).raise_for_status().json()
        assert val_res["valid"] is True

        put_res = client.put(
            "/api/v1/live/plugins/config",
            json={
                "enabled_plugins": ["ambient_chat", "draw_and_guess", "stardew_valley"],
                "active_slot_plugins": {"stage_activity": "stardew_valley"},
                "rotation_enabled": True,
                "rotation_pool": ["stardew_valley", "draw_and_guess"],
            },
        ).raise_for_status().json()
        assert put_res["config"]["rotation_enabled"] is True

        client.post("/api/v1/live/start").raise_for_status()
        act_res = client.post(
            "/api/v1/live/plugins/draw_and_guess/activate",
            json={"force": False},
        ).raise_for_status().json()
        assert act_res["plugin_id"] == "draw_and_guess"

        action_res = client.post(
            "/api/v1/live/plugins/draw_and_guess/action",
            json={"action": "start_round", "params": {"use_llm": False}, "request_id": "req-1"},
        ).raise_for_status().json()
        assert action_res["status"] == "started"

        # Sibling direct show start route MUST reject disabled plugin AND respect Layer 2 stage_activity mutex & winding_down
        blocked_disabled = client.post(
            "/api/v1/live/shows/turtle-soup/start",
            json={"use_llm": False},
        )
        assert 400 <= blocked_disabled.status_code < 500
        assert "未启用" in blocked_disabled.json()["message"]

        client.post("/api/v1/live/draw-and-guess/stop").raise_for_status()
        client.put(
            "/api/v1/live/plugins/config",
            json={
                "enabled_plugins": ["ambient_chat", "draw_and_guess", "turtle_soup"],
                "active_slot_plugins": {"stage_activity": "draw_and_guess"},
                "rotation_enabled": True,
                "rotation_pool": ["draw_and_guess", "turtle_soup"],
            },
        ).raise_for_status()
        client.post(
            "/api/v1/live/draw-and-guess/start",
            json={"use_llm": False},
        ).raise_for_status()
        blocked_slot = client.post(
            "/api/v1/live/shows/turtle-soup/start",
            json={"use_llm": False},
        )
        assert 400 <= blocked_slot.status_code < 500
        assert "占用槽位" in blocked_slot.json()["message"]

        client.post("/api/v1/live/wind_down", json={"reason": "测试下播"}).raise_for_status()
        blocked_wd = client.post(
            "/api/v1/live/shows/turtle-soup/start",
            json={"use_llm": False},
        )
        assert 400 <= blocked_wd.status_code < 500
        client.post("/api/v1/live/stop").raise_for_status()
