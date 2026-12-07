"""Tests for dynamic live plugin, gift semantics, and wind-down chat pipeline integration."""

from __future__ import annotations

from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from pydantic import ValidationError

from tests.support.operations_helpers import ControlledPlatform
from tuber_studio.agent.chat import router as turn_router
from tuber_studio.agent.chat.dispatcher import action_handlers, control_handlers
from tuber_studio.agent.chat.models import ChatIntent, TurnRoute
from tuber_studio.agent.tasks.runtime import ToolRequest
from tuber_studio.agent.tasks.tools import live_game_tools
from tuber_studio.agent.tasks.tools import schemas as task_tool_schemas
from tuber_studio.agent.tasks.tools.schemas import GameAction, resolve_game_actions
from tuber_studio.app import create_app
from tuber_studio.core.control_plane import ControlOp
from tuber_studio.core.live_plugins import PluginActionSpec, PluginManifest
from tuber_studio.live.facade import LiveControlProvider, live_facade


class _PluginFacadeStub:
    """Minimal LiveFacade test double exposing the frozen plugin/wind-down contract."""

    def __init__(self, *, games=None, actions=None, plugins=None, live_status=None):
        self._games = list(games or [])
        self._actions = list(actions or [])
        self._plugins = list(plugins or [])
        self._live_status = dict(live_status or {"state": "live", "muted": False, "session_id": "sess-1"})
        self.executed: list[tuple] = []

    def status(self) -> dict:
        return dict(self._live_status)

    def available_chat_games(self) -> list[dict]:
        return list(self._games)

    def available_plugin_actions(self) -> list[str]:
        return list(self._actions)

    def list_plugins(self) -> list[dict]:
        return list(self._plugins)

    def game_status(self) -> dict:
        return {
            "active_game_id": "stardew_valley",
            "is_active": True,
            "active_status": {"display_name": "星露谷物语", "summary": "第1天 06:00 农田"},
            "owner": "studio",
            "available_games": [{"id": "stardew_valley", "display_name": "星露谷物语"}],
        }

    def game_adapter_status(self, game_id: str) -> dict:
        if game_id == "chinese_chess":
            return {"display_name": "中国象棋", "summary": "红方先行，第3回合"}
        return {}

    def execute_plugin_action(
        self, plugin_id: str, action: str, params: dict | None = None, *, request_id: str | None = None
    ) -> dict:
        self.executed.append((plugin_id, action, params, request_id))
        return {
            "success": True,
            "message": f"已完成象棋动作 {action}",
            "state": "红方已走炮二平五",
        }


def test_route_tools_dynamically_uses_live_facade_and_falls_back_safely(settings):
    app = create_app(settings, adapter=ControlledPlatform())
    rt = app.state.runtime

    chess_facade = _PluginFacadeStub(
        games=[
            {"id": "stardew_valley", "name": "星露谷物语", "category": "game", "actions": ["water_crops"]},
            {"id": "chinese_chess", "name": "中国象棋", "category": "game", "actions": ["move_piece", "resign"]},
        ],
        actions=["move_piece", "resign", "step", "water_crops"],
    )
    rt.live_facade = chess_facade

    tools = turn_router.route_tools(rt)
    direct = next(item for item in tools if item["name"] == "direct_action")
    props = direct["parameters"]["properties"]
    assert props["game"] == {"type": "string", "enum": ["stardew_valley", "chinese_chess"]}
    assert props["game_action"] == {"type": "string", "enum": ["move_piece", "resign", "step", "water_crops"]}

    live_desc = props["domains"]["description"]
    assert "插件组合" in live_desc and "互斥" in live_desc
    assert "礼物语义" in live_desc
    assert "任务结束后下播" in live_desc

    # Minimal mock runtime without live_facade/live falls back to open string schemas without raising.
    minimal_rt = SimpleNamespace(tasks=SimpleNamespace(tools={}))
    fallback_tools = turn_router.route_tools(minimal_rt)
    fallback_props = next(item for item in fallback_tools if item["name"] == "direct_action")["parameters"]["properties"]
    assert fallback_props["game"] == {"type": "string", "maxLength": 48}
    assert fallback_props["game_action"] == {"type": "string", "maxLength": 60}


def test_turn_route_chat_intent_and_game_action_accept_arbitrary_plugins():
    route = TurnRoute(route="direct_action", action="game_handoff", game="chinese_chess", game_action="move_piece")
    assert route.game == "chinese_chess" and route.game_action == "move_piece"

    intent = ChatIntent(action="game_handoff", game="chinese_chess", game_action="move_piece")
    assert intent.game == "chinese_chess" and intent.game_action == "move_piece"

    model_action = GameAction(game="chinese_chess", action="move_piece")
    assert model_action.game == "chinese_chess"

    with pytest.raises(ValidationError):
        TurnRoute(route="direct_action", action="game_handoff", game="x" * 61)
    with pytest.raises(ValidationError):
        GameAction(game="x" * 49, action="step")

    assert task_tool_schemas._GAME_ACTIONS == {}
    rt = SimpleNamespace(
        live_facade=_PluginFacadeStub(
            games=[{"id": "chinese_chess", "name": "中国象棋", "category": "game", "actions": ["move_piece"]}],
            actions=["move_piece", "step"],
        )
    )
    assert resolve_game_actions(rt) == {"chinese_chess": ["move_piece", "step"]}


async def test_live_game_tools_support_winding_down_and_custom_plugin():
    facade = _PluginFacadeStub(
        games=[{"id": "chinese_chess", "name": "中国象棋", "category": "game", "actions": ["move_piece", "resign"]}],
        actions=["move_piece", "resign", "step"],
        plugins=[
            {"id": "chinese_chess", "name": "中国象棋", "category": "game", "enabled": True, "active": True}
        ],
        live_status={
            "state": "winding_down",
            "muted": False,
            "session_id": "sess-wd",
            "enabled_plugins": ["chinese_chess"],
            "active_plugins": ["chinese_chess"],
            "blocking_tasks": ["round_finish"],
        },
    )
    rt = SimpleNamespace(
        live_facade=facade,
        settings=SimpleNamespace(data={"features": {"live_enabled": True}}),
    )

    live_state = await live_game_tools.observed_live_status(rt)
    assert live_state["state"] == "winding_down"
    assert live_state["active_plugins"] == ["chinese_chess"]
    assert live_state["blocking_tasks"] == ["round_finish"]

    tools = live_game_tools.build_live_game_tools(rt)
    status_tool = tools["game_status"]
    action_tool = tools["game_action"]

    observed = await status_tool.run(
        ToolRequest("req-1", "看中国象棋局面", ["acc", "char", 1], None, None),
        status_tool.arguments(game="chinese_chess"),
    )
    assert observed["simulated"] is True
    assert observed["game"] == "chinese_chess"
    assert observed["state"]["summary"] == "红方先行，第3回合"

    args = GameAction(game="chinese_chess", action="move_piece")
    approval = action_tool.review(args)
    assert approval["plugin_id"] == "chinese_chess"

    res = await action_tool.run(
        ToolRequest(
            "req-2",
            "走一步棋",
            ["acc", "char", 1],
            None,
            approval,
            receipts=({"tool": "game_status", "result": observed},),
        ),
        args,
    )
    assert res["success"] is True
    assert facade.executed == [("chinese_chess", "move_piece", None, "req-2")]


async def test_action_handlers_game_action_dispatches_plugin_status_and_actions():
    facade = _PluginFacadeStub(
        games=[{"id": "chinese_chess", "name": "中国象棋", "category": "game", "actions": ["move_piece"]}],
        actions=["move_piece", "step"],
        plugins=[{"id": "chinese_chess", "name": "中国象棋", "category": "game", "enabled": True, "active": True}],
    )
    rt = SimpleNamespace(live_facade=facade)
    ctx = SimpleNamespace(runtime=rt, live_view=lambda: {"enabled": True})
    dispatcher = SimpleNamespace(ctx=ctx)

    status_reply = await action_handlers.game_action(
        dispatcher,
        ChatIntent(action="game_status", game="chinese_chess"),
        str(uuid4()),
    )
    assert status_reply == {"reply_text": "红方先行，第3回合", "card": None}

    req_id = str(uuid4())
    exec_reply = await action_handlers.game_action(
        dispatcher,
        ChatIntent(action="game_handoff", game="chinese_chess", game_action="move_piece"),
        req_id,
    )
    assert exec_reply == {
        "reply_text": "游戏已返回执行结果。",
        "card": {
            "type": "game_handoff",
            "data": {
                "target": "中国象棋",
                "action": "move_piece",
                "text": "已完成象棋动作 move_piece",
                "state": "红方已走炮二平五",
            },
        },
    }
    assert facade.executed == [("chinese_chess", "move_piece", None, req_id)]


async def test_real_live_facade_plugin_roundtrip_via_chat_and_tools(settings):
    """Verify real LivePluginRegistry + LiveFacade integration with route_tools, chat API, and control inference."""

    class _ChineseChessPlugin:
        manifest = PluginManifest(
            id="chinese_chess",
            name="中国象棋",
            category="game",
            description="中国象棋对弈插件",
            exclusive_slots=["stage_activity"],
            actions=[
                PluginActionSpec(action="move_piece", label="走棋"),
                PluginActionSpec(action="resign", label="认输"),
            ],
        )

        def __init__(self) -> None:
            self.active = False
            self.moves = 0

        def status(self, host) -> dict:
            return {"display_name": "中国象棋", "summary": f"象棋第 {self.moves} 步", "active": self.active}

        def is_active(self, host) -> bool:
            return self.active

        def has_blocking_task(self, host) -> bool:
            return False

        async def on_activate(self, host) -> dict:
            self.active = True
            return {"active": True}

        async def on_deactivate(self, host, *, graceful: bool = True) -> dict:
            self.active = False
            return {"active": False}

        async def on_event(self, host, event, gift_resolution=None):
            return None

        async def on_tick(self, host, *, now=None):
            return None

        async def execute_action(self, host, action: str, params=None) -> dict:
            self.moves += 1
            return {
                "success": True,
                "message": f"完成{action}",
                "state": f"象棋第 {self.moves} 步",
            }

        def prompt_context(self, host, event=None):
            return {"summary": f"象棋第 {self.moves} 步"}

    settings.data["features"]["live_enabled"] = True
    app = create_app(settings, adapter=ControlledPlatform())
    rt = app.state.runtime
    facade = live_facade(rt)
    plugin = _ChineseChessPlugin()
    rt.live.plugin_registry.register(plugin)
    cfg = facade.plugin_config()
    facade.save_plugin_config(cfg | {"enabled_plugins": [*cfg["enabled_plugins"], "chinese_chess"]}, scope="persistent")
    await facade.switch_active_plugin("chinese_chess")

    # 1. route_tools discovers chinese_chess and PluginActionSpec.action values dynamically
    tools = turn_router.route_tools(rt)
    direct = next(item for item in tools if item["name"] == "direct_action")
    props = direct["parameters"]["properties"]
    assert "chinese_chess" in props["game"]["enum"]
    assert {"move_piece", "resign", "step"} <= set(props["game_action"]["enum"])

    # 2. resolve_game_actions & observed_live_status work with real LiveFacade
    action_map = resolve_game_actions(rt)
    assert action_map["chinese_chess"] == ["move_piece", "resign", "step"]
    live_obs = await live_game_tools.observed_live_status(rt)
    assert "chinese_chess" in live_obs["active_plugins"]

    # 3. _infer_domains matches nested manifest name/id from real list_plugins()
    assert control_handlers._infer_domains("把中国象棋插件切到前台", [], runtime=rt) == ["live"]
    assert control_handlers._infer_domains("启用 chinese_chess", [], runtime=rt) == ["live"]

    # 4. End-to-end /api/v1/agent/chat game_status and game_handoff against real LiveFacade
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app),
        base_url="http://127.0.0.1",
        headers={"Authorization": "Bearer " + settings.admin_token},
    ) as client:
        st_resp = await client.post(
            "/api/v1/agent/chat",
            json={
                "request_id": str(uuid4()),
                "message": "看中国象棋局面",
                "intent": {"action": "game_status", "game": "chinese_chess"},
            },
        )
        assert st_resp.status_code == 200, st_resp.text
        assert st_resp.json()["reply_text"] == "象棋第 0 步"

        req_id = str(uuid4())
        act_resp = await client.post(
            "/api/v1/agent/chat",
            json={
                "request_id": req_id,
                "message": "走一步象棋",
                "intent": {"action": "game_handoff", "game": "chinese_chess", "game_action": "move_piece"},
            },
        )
        assert act_resp.status_code == 200, act_resp.text
        card = act_resp.json()["card"]
        assert card == {
            "type": "game_handoff",
            "data": {
                "target": "中国象棋",
                "action": "move_piece",
                "text": "完成move_piece",
                "state": "象棋第 1 步",
            },
        }
        # Idempotent replay on same request_id
        replay = await client.post(
            "/api/v1/agent/chat",
            json={
                "request_id": req_id,
                "message": "走一步象棋",
                "intent": {"action": "game_handoff", "game": "chinese_chess", "game_action": "move_piece"},
            },
        )
        assert replay.status_code == 200
        assert plugin.moves == 1

        # live_status summarizes enabled plugins and winding_down state
        await client.post("/api/v1/live/start")
        await client.post("/api/v1/live/draw-and-guess/start", json={"use_llm": False})
        await client.post("/api/v1/live/wind_down", json={"reason": "测试下播"})
        live_st = await client.post(
            "/api/v1/agent/chat",
            json={
                "request_id": str(uuid4()),
                "message": "看看现在直播间和插件状态",
                "intent": {"action": "live_status"},
            },
        )
        assert live_st.status_code == 200, live_st.text
        body = live_st.json()
        assert "正在收尾下播" in body["reply_text"]
        assert "已启用插件" in body["reply_text"]
        snap = LiveControlProvider().read_snapshot(rt, scope="session")
        assert any(item["id"] == "ambient_chat" for item in snap["available_plugins"])
        await client.post("/api/v1/live/stop")


async def test_live_control_provider_prunes_stale_plugin_refs_on_narrowing(runtime):
    facade = live_facade(runtime)
    facade.save_plugin_config(
        {
            "enabled_plugins": ["ambient_chat", "draw_and_guess", "turtle_soup"],
            "active_slot_plugins": {"stage_activity": "draw_and_guess"},
            "rotation_enabled": True,
            "rotation_pool": ["draw_and_guess", "turtle_soup"],
        },
        scope="persistent",
    )
    await LiveControlProvider().apply_op(
        runtime,
        ControlOp(domain="live", target="plugins.enabled_plugins", value=["ambient_chat"]),
        scope="session",
    )
    assert facade.plugin_config()["enabled_plugins"] == ["ambient_chat"]
    assert facade.plugin_config()["rotation_enabled"] is False
    assert facade.plugin_config()["rotation_pool"] == []
    assert facade.plugin_config()["active_slot_plugins"] == {}


def test_control_handlers_infer_domains_for_plugins_gifts_wind_down_and_no_oc_hardcoding():
    rt = SimpleNamespace(
        live_facade=_PluginFacadeStub(
            plugins=[{"id": "chinese_chess", "name": "中国象棋", "category": "game", "enabled": True}]
        )
    )

    assert control_handlers._infer_domains("把直播插件组合和互斥规则调整一下", [], runtime=rt) == ["live"]
    assert control_handlers._infer_domains("修改礼物语义目录和投喂规则", [], runtime=rt) == ["live"]
    assert control_handlers._infer_domains("等当前任务结束后下播", [], runtime=rt) == ["live"]
    assert control_handlers._infer_domains("今晚启用中国象棋玩法", [], runtime=rt) == ["live"]
    assert control_handlers._infer_domains("把 chinese_chess 切到当前舞台", [], runtime=rt) == ["live"]

    # Hardcoded OC names ("小鲸鱼" / "鱼鱼") must NOT appear in _PERSONA_CUE.
    assert "小鲸鱼" not in control_handlers._PERSONA_CUE.pattern
    assert "鱼鱼" not in control_handlers._PERSONA_CUE.pattern
    assert not control_handlers._PERSONA_CUE.search("小鲸鱼今天开心吗")
    assert control_handlers._PERSONA_CUE.search("换个开心的桌面宠物表情")
