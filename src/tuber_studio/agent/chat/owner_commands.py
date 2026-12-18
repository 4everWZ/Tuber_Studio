"""Dispatch opt-in interactive skills from the authenticated Studio conversation only."""

from __future__ import annotations

from fastapi import HTTPException

from ...core.skill_plugins import OwnerCommandPlugin, OwnerTurn


def _registry(ctx):
    hub = getattr(ctx.runtime, "plugins", None)
    return hub.get_registry("skill") if hub else None


async def owner_command(ctx, data, request_id, char, account, pending, model):
    registry = _registry(ctx)
    if (not registry or data._owner_authorized is None or data.intent is not None or data.temporary or data.call_scope
            or data.video_selection or data.opened_artifact or data.creative_goal_id):
        return None
    matches = []
    for entry in registry.list_meta():
        if "owner_command" not in entry.capabilities or not registry.is_enabled(entry.id):
            continue
        skill = registry.get(entry.id)
        if not isinstance(skill, OwnerCommandPlugin):
            continue
        parsed = await registry.arun_isolated(entry.id, skill.match_owner_command, data.message)
        if parsed.ok and parsed.result is not None:
            matches.append((skill, parsed.result))
    if not matches:
        return None
    if len(matches) != 1:
        return {"reply_text": "这句话对应多个操作，请单独指定一件事。", "card": None}
    skill, selection = matches[0]
    identity = ctx.runtime.tasks.identity
    scope = tuple(identity())
    binding = ctx.binding(char)

    def verify():
        if (not data._owner_authorized() or scope[:4] != tuple(binding) or scope[-2] != ctx.private_owner
                or not identity.grant_current(scope) or ctx.account() != account
                or pending.stopped or ctx.conversation(char) != pending.conversation
                or not registry.is_enabled(skill.meta.id) or registry.get(skill.meta.id) is not skill):
            raise ValueError("号主、账号、角色、会话或能力授权已变化")

    turn = OwnerTurn(request_id, data.message, pending.conversation, scope, verify)

    async def run():
        response = await skill.handle_owner_command(turn, selection, model)
        if not isinstance(response, dict) or not isinstance(response.get("reply_text"), str):
            raise ValueError("委派技能返回了无效结果")
        return dict(response)

    result = await registry.arun_isolated(
        skill.meta.id, run, timeout_seconds=getattr(skill, "execution_timeout", 30.0),
    )
    if not result.ok:
        raise HTTPException(503, "本次操作未完整结束，请在原会话核对记录。")
    ctx.check_scope(char, account)
    if ctx.conversation(char) != pending.conversation:
        raise HTTPException(409, "对话已切换，请在运营记录核对结果。")
    response = result.result
    if ref := response.pop("receipt_ref", None):
        response["owner_command_receipt"] = {"skill": skill.meta.id, "reference": ref}
    return response | {"owner_source": ctx.private_owner, "publication_scope": binding,
                       "assistant_context": False, "card": None}


def refresh_owner_receipt(ctx, result):
    if not (ref := result.get("owner_command_receipt")):
        return result
    registry = _registry(ctx)
    plugin_id = ref["skill"]
    if registry and registry.is_enabled(plugin_id) and (skill := registry.get(plugin_id)):
        fresh = registry.run_isolated(plugin_id, skill.current_receipt, ref["reference"], timeout_seconds=None)
        if fresh.ok and fresh.result:
            return result | fresh.result
    return result
