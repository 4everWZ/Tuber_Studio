"""Owner-chat capability directory backed dynamically by ControlRegistry."""

from __future__ import annotations

from ...control import ControlRegistry

_DOMAIN_LABELS: dict[str, str] = {
    "live": "直播与演出",
    "operations": "自主运营与渠道",
    "persona": "角色、宠物与记忆",
    "system": "系统状态与受限设置",
}

_BACKGROUND_TOOL_NAMES: tuple[str, ...] = (
    "operation_status",
    "today_activity",
    "web_search",
    "web_page",
    "inspect_video",
    "delegate_text",
    "live_status",
    "live_handoff",
    "game_status",
    "game_action",
)


def capabilities(runtime, *, registry: ControlRegistry | None = None):
    """Build the owner-facing capability directory dynamically from ControlRegistry and TaskRuntime."""
    reg = registry or ControlRegistry.for_runtime(runtime)
    lines = ["我可以当场查看或调整这些控制域："]
    for domain in reg.domains():
        label = _DOMAIN_LABELS.get(domain, domain)
        specs = reg.catalog([domain])
        if not specs:
            continue
        direct_titles = [spec.title for spec in specs if spec.risk_tier != "T2"]
        t2_titles = [spec.title for spec in specs if spec.risk_tier == "T2"]
        if direct_titles:
            lines.append(f"- {label}：{'、'.join(direct_titles)}。")
        if t2_titles:
            lines.append(f"- {label}（受保护项，需在设置页手动操作）：{'、'.join(t2_titles)}。")

    lines.append(
        "我也能查运营活动、视频进度、直播与游戏状态及回执；还能按时长或时间段开启、查看和取消定时自主运营。"
    )
    tasks = getattr(runtime, "tasks", None)
    tools_map = getattr(tasks, "tools", None) or {}
    background = [tools_map[name] for name in _BACKGROUND_TOOL_NAMES if name in tools_map]
    if background:
        lines.append("需要持续推进时，可以交办给后台。当前后台工具有：")
        lines.extend(f"- {tool.description}" for tool in background)
    return {"reply_text": "\n".join(lines), "reply_format": "markdown", "card": None}
