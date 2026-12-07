"""Live session handoffs, simulated game controls and Stardew Valley device tools via LiveFacade."""

import asyncio
import inspect
import os
import time
from uuid import UUID

import httpx
from pydantic import Field

from ....core.models import StrictModel
from ....infra.inference.http_api import InferenceQueueBusy, response_json
from ....live.facade import DeviceCommand, LiveFacade, live_facade
from ..handoff import PublicText, handoff_text, supplied_private_fragments
from ..runtime import Tool, ToolWait
from .schemas import FarmAction, GameAction, LiveText


class GameStatusQuery(StrictModel):
    game: str = Field(default="", max_length=48)


def _action_name(item) -> str:
    if isinstance(item, dict):
        return str(item.get("action") or item.get("name") or item.get("id") or "").strip()
    return str(item or "").strip()


def _normalize_plugin_entry(item: dict) -> dict:
    manifest = item.get("manifest") if isinstance(item.get("manifest"), dict) else {}
    return {
        "id": item.get("id") or manifest.get("id"),
        "name": item.get("name") or manifest.get("name"),
        "category": item.get("category") or manifest.get("category"),
        "enabled": item.get("enabled"),
        "active": item.get("active"),
        "actions": item.get("actions") if "actions" in item else manifest.get("actions"),
        "status": item.get("status") if isinstance(item.get("status"), dict) else None,
    }


def _plugin_ids_from_result(result: dict) -> set[str]:
    ids: set[str] = set()
    for key in ("available_plugins", "plugins", "available_games"):
        for item in result.get(key) or ():
            if isinstance(item, dict):
                pid = item.get("id") or (item.get("manifest") or {}).get("id")
                if pid:
                    ids.add(str(pid))
    return ids


def _has_observed_game(steps, target_game: str) -> bool:
    for step in reversed(steps):
        if step["tool"] == "game_status":
            result = step.get("result", {})
            if not result.get("error") and result.get("simulated") is True:
                if result.get("game") == target_game:
                    return True
                return target_game in _plugin_ids_from_result(result)
            return False
    return False


def _find_registered_plugin(facade, plugin_id: str) -> dict | None:
    merged: dict | None = None
    for method_name in ("available_chat_games", "list_plugins"):
        fn = getattr(facade, method_name, None)
        if callable(fn):
            for item in fn() or ():
                if isinstance(item, dict):
                    info = _normalize_plugin_entry(item)
                    if info.get("id") == plugin_id:
                        if merged is None:
                            merged = info
                        else:
                            for k, v in info.items():
                                if merged.get(k) is None and v is not None:
                                    merged[k] = v
    return merged


def observed_game(steps):
    for step in reversed(steps):
        if step["tool"] == "game_status":
            result = step.get("result", {})
            if not result.get("error") and result.get("simulated") is True:
                return result.get("game")
            return None
    return None


async def bound_owner(runtime, character):
    binding = character.get("bilibili_owner") or {}
    if not binding.get("uid"):
        return {"error": "这个角色尚未绑定 B 站号主。"}
    profile = await runtime.account.owner_profile(binding["uid"])
    return {"name": profile.name, "uid": profile.uid, "url": f"https://space.bilibili.com/{profile.uid}"}


async def observed_live_status(runtime):
    result = {}
    address = os.getenv("TUBER_NATIVE_PROGRAM_STATUS_URL", "").strip()
    if address:
        state = "unavailable"
        try:
            url = httpx.URL(address)
            if url.scheme not in {"http", "https"} or not url.host or url.userinfo or url.fragment:
                raise ValueError("Invalid native program status URL")
            async with asyncio.timeout(1.5), httpx.AsyncClient(trust_env=False, follow_redirects=False) as client:
                health = await response_json(client, "GET", str(url))
                program = health.get("native_program")
                if health.get("process") == "ready" and isinstance(program, dict):
                    reported = program.get("state")
                    if reported in ("idle", "starting", "publishing", "stopping"):
                        state = reported
        except (TimeoutError, ValueError, InferenceQueueBusy, httpx.InvalidURL, httpx.HTTPError):
            pass
        result["native_program"] = {"state": state}
    facade = live_facade(runtime)
    status = facade.status()
    payload = result | {"state": status["state"], "muted": status["muted"], "session_id": status["session_id"]}
    for key in ("winding_down", "enabled_plugins", "active_plugins", "blocking_tasks"):
        if key in status:
            payload[key] = status[key]
    plugins_fn = getattr(facade, "list_plugins", None)
    if callable(plugins_fn):
        normalized = [_normalize_plugin_entry(p) for p in (plugins_fn() or ()) if isinstance(p, dict)]
        if "enabled_plugins" not in payload:
            payload["enabled_plugins"] = [p["id"] for p in normalized if p.get("id") and p.get("enabled")]
        if "active_plugins" not in payload:
            payload["active_plugins"] = [p["id"] for p in normalized if p.get("id") and p.get("active")]
    return payload


def build_live_game_tools(runtime):
    async def live(request, args):
        return await observed_live_status(runtime)

    async def game(request, args):
        facade = live_facade(runtime)
        requested_game = (getattr(args, "game", "") or "").strip()
        state = facade.game_status()
        chat_games_fn = getattr(facade, "available_chat_games", None)
        chat_games = list(chat_games_fn() or ()) if callable(chat_games_fn) else []
        plugins_fn = getattr(facade, "list_plugins", None)
        plugins = [
            {
                k: info[k]
                for k in ("id", "name", "category", "enabled", "active")
            }
            for p in (plugins_fn() or ())
            if isinstance(p, dict) and (info := _normalize_plugin_entry(p)).get("id")
        ] if callable(plugins_fn) else []

        if requested_game and requested_game != state.get("active_game_id"):
            plugin_status = facade.game_adapter_status(requested_game)
            plugin_meta = _find_registered_plugin(facade, requested_game)
            if not plugin_status and plugin_meta is None:
                return {"error": f"未找到游戏或演出插件：{requested_game}"}
            resolved_state = plugin_status or (plugin_meta.get("status") if plugin_meta else None) or plugin_meta
            out = {"simulated": True, "game": requested_game, "state": resolved_state}
        else:
            target_game = state.get("active_game_id")
            target_state = state.get("active_status")
            if not target_game and chat_games:
                target_game = chat_games[0].get("id")
                if target_game:
                    target_state = facade.game_adapter_status(target_game)
            out = {"simulated": True, "game": target_game, "state": target_state}

        if chat_games:
            out["available_plugins"] = chat_games
        if plugins:
            out["plugins"] = plugins
        return out

    def review_live(args):
        facade = live_facade(runtime)
        ok, session_id = facade.can_accept_handoff()
        if not runtime.settings.data.get("features", {}).get("live_enabled") or not ok:
            raise ValueError("当前没有可交接的直播场次")
        return {"target": "当前直播场次", "session": session_id,
                "text": handoff_text(PublicText(text=args.text))}

    async def live_handoff(request, args):
        approval = request.approval
        facade = live_facade(runtime)
        text = handoff_text(PublicText(text=approval["text"]), private_fragments=supplied_private_fragments(request.goal))
        checkpoint = request.checkpoint
        if checkpoint is None:
            receipt = await facade.submit_handoff(request.id, approval["session"], text, account=request.scope[0])
            if not receipt.get("job_id"):
                return {"status": receipt["status"], "accepted": False}
            checkpoint = {"job_id": receipt["job_id"], "expires": time.time() + 180}
        result = facade.handoff_result(approval["session"], checkpoint["job_id"])
        if result["status"] in {"queued", "generating", "synthesizing", "ready_to_play", "playing"}:
            if checkpoint["expires"] > time.time():
                return ToolWait(checkpoint, delay=2)
            await facade.cancel_handoff(request.id, approval["session"])
            result = facade.handoff_result(approval["session"], checkpoint["job_id"])
        return result

    async def stop_handoff(identity, checkpoint):
        if session := checkpoint.get("session"):
            return await live_facade(runtime).cancel_handoff(identity, session)

    def review_game(args):
        facade = live_facade(runtime)
        live_enabled = bool(runtime.settings.data.get("features", {}).get("live_enabled"))
        if not live_enabled:
            raise ValueError("请先启用游戏工作台")
        state = facade.game_status()
        legacy_ids = {g.get("id") for g in state.get("available_games") or () if isinstance(g, dict)}
        if args.game == state.get("active_game_id") and args.game in legacy_ids:
            return facade.validate_game_handoff(args.game, args.action, live_enabled=live_enabled)
        plugin = _find_registered_plugin(facade, args.game)
        if plugin is not None:
            if plugin.get("enabled") is False:
                raise ValueError(f"插件 {args.game} 当前未启用")
            actions = {act for a in (plugin.get("actions") or ()) if (act := _action_name(a))} | {"step"}
            if args.action != "step" and plugin.get("actions") is not None and args.action not in actions:
                raise ValueError("当前插件不支持这个动作")
            adapter_status = facade.game_adapter_status(args.game) or plugin.get("status") or {}
            display_name = (
                plugin.get("name")
                or (adapter_status.get("display_name") if isinstance(adapter_status, dict) else None)
                or args.game
            )
            return {
                "target": f"{display_name}（插件）",
                "plugin_id": args.game,
                "guard": adapter_status,
            }
        return facade.validate_game_handoff(args.game, args.action, live_enabled=live_enabled)

    async def game_action(request, args):
        facade = live_facade(runtime)
        state = facade.game_status()
        legacy_ids = {g.get("id") for g in state.get("available_games") or () if isinstance(g, dict)}
        is_legacy_active = args.game == state.get("active_game_id") and args.game in legacy_ids
        if is_legacy_active:
            if receipt := facade.game_handoff_receipt(request.id, args.game, args.action):
                return receipt
            if not _has_observed_game(request.receipts, args.game):
                return {"error": "执行前须取得本轮对应模拟游戏的局面回执。"}
            current = review_game(args)
            if request.approval != current:
                return {"error": "模拟游戏局面或控制权已变化，须重新核对动作。"}
            return facade.execute_game_handoff(request.id, args.game, args.action)

        if not _has_observed_game(request.receipts, args.game):
            return {"error": "执行前须取得本轮对应模拟游戏的局面回执。"}
        current = review_game(args)
        if request.approval != current:
            return {"error": "模拟游戏局面或控制权已变化，须重新核对动作。"}
        exec_fn = getattr(facade, "execute_plugin_action", None)
        if callable(exec_fn):
            res = exec_fn(args.game, args.action, None, request_id=request.id)
            if inspect.isawaitable(res):
                res = await res
            return res
        return facade.execute_game_handoff(request.id, args.game, args.action)

    return {
        "live_status": Tool("读取平台直播会话与播放控制状态，以及独立的 Omni 原生节目状态（若已配置）。", StrictModel, live,
                            parallel_read=True, foreground_read=True),
        "live_handoff": Tool("提议向当前直播讲一段可公开的材料。需号主确认正文，实际播完才返回台词。",
                             LiveText, live_handoff, stop_handoff, review_live),
        "game_status": Tool("读取当前模拟游戏或直播演出插件局面。", GameStatusQuery, game, foreground_read=True),
        "game_action": Tool("提议一个模拟游戏或演出插件动作，必须先核对局面，需号主确认。",
                            GameAction, game_action, review=review_game),
    }


def _stardew_binding(state, action):
    farm = state["farm"]
    item = farm["inventory"][farm["slot"]]
    return {"session": state["session"], "epoch": state["epoch"], "action": action, "save": farm["save"],
            "location": farm["location"], "target": farm["front"]["key"], "slot": farm["slot"],
            "item": item["item"] if item else None, "facing": farm["facing"], "front": farm["front"]}


def register_device_tools(tasks, device_or_facade):
    is_facade = isinstance(device_or_facade, LiveFacade)

    def dev_status():
        return device_or_facade.stardew_status() if is_facade else device_or_facade.status()

    def dev_receipt(session, identity):
        return device_or_facade.stardew_receipt(session, identity) if is_facade else device_or_facade.receipt(session, identity)

    def dev_submit(cmd):
        return device_or_facade.stardew_submit(cmd) if is_facade else device_or_facade.submit(cmd)

    def dev_cancel(session, identity):
        return device_or_facade.stardew_cancel(session, identity) if is_facade else device_or_facade.cancel(session, identity)

    async def read(request, args):
        status = dev_status()
        if not status["online"]:
            return {"error": "星露谷实机已断开"}
        return {"state": status["state"]}

    def review(args):
        status = dev_status()
        state = status["state"]
        if not status["online"] or state["owner"] != "studio" or not state["can_act"]:
            raise ValueError("实机当前未交回工坊或角色不可行动")
        return _stardew_binding(state, args.action)

    async def act(request, args):
        approved = request.approval
        if not approved or args.action != approved["action"]:
            return {"error": "缺少对应实机动作审批"}
        session, identity = UUID(approved["session"]), UUID(request.id)
        result = dev_receipt(session, identity)
        if result is None:
            if request.checkpoint:
                return {"error": "原动作回执不可用，结果未知"}
            seen = next((r["result"].get("state") for r in reversed(request.receipts)
                         if r["tool"] == "stardew_status"), None)
            if (not seen or not seen.get("farm") or seen["owner"] != "studio" or
                    _stardew_binding(seen, args.action) != approved or review(args) != approved):
                return {"error": "实机局面或控制权已变化，请重新观察"}
            result = dev_submit(DeviceCommand(session=session, id=identity, epoch=approved["epoch"],
                                              action=args.action, target=approved["target"], item=approved["item"]))
        if result["status"] == "pending":
            return ToolWait({"session": str(session)}, 0.2)
        if result["status"] != "succeeded":
            return result | {"error": "游戏未确认动作成功"}
        return result

    async def stop(identity, checkpoint):
        session = checkpoint.get("session")
        if not session:
            return None
        return dev_cancel(UUID(session), UUID(identity))

    tasks.register("stardew_status", Tool("读取隔离星露谷实机当前存档、地块、手持物品和控制权。",
                                         StrictModel, read))
    tasks.register("stardew_action", Tool("先观察实机，再提议单个动作。游戏读回结果，F8 可接管。",
                                         FarmAction, act, stop=stop, review=review))
