"""Adapt the canonical L2 context tree to the operations Responses input format."""

from __future__ import annotations

from typing import Any

from ...core.agent_types import (
    ContextNode,
    ContextTree,
    MemoryItem,
    MemoryScope,
    MetacognitiveProfile,
)
from ...persona.characters.embodiment import EmbodimentService
from ...persona.context.tree import (
    DEFAULT_VIDEO_BASE_TOKEN_LIMIT,
    append_assistant_tool_calls,
    append_branch_turn,
    append_tool_result,
    build_base_node,
    create_context_tree,
    fork_comment_floor_branch,
    fork_dm_session_branch,
    fork_dynamic_post_branch,
    fork_top_level_comment_branch,
    format_video_base_text,
    render_openai_messages,
    slice_video_segments,
)
from ...persona.context.tree import (
    to_responses_input as _l2_to_responses_input,
)
from ...persona.self_model import (
    build_metacognitive_profile,
    build_self_model_system_message,
    render_self_model_prompt,
)
from .l2_memory_bridge import (
    DEFAULT_MEMORY_LIMIT,
    execute_saved_memory_tool,
    recall_history,
    recall_history_tool_schema,
    save_memory,
    saved_memory_tool_schemas,
)


def _normalize_responses_user_content(content: Any) -> Any:
    if not isinstance(content, list):
        return content
    converted: list[dict[str, Any]] = []
    for part in content:
        if not isinstance(part, dict):
            continue
        part_type = part.get("type")
        if part_type == "text":
            converted.append({"type": "input_text", "text": str(part.get("text") or "")})
        elif part_type == "image_url":
            raw_img = part.get("image_url")
            url = raw_img.get("url") if isinstance(raw_img, dict) else raw_img
            detail = (raw_img.get("detail") if isinstance(raw_img, dict) else None) or part.get("detail") or "auto"
            if url:
                converted.append({"type": "input_image", "image_url": str(url), "detail": str(detail)})
        else:
            converted.append(dict(part))
    return converted


def to_responses_input(messages: list[dict[str, Any]] | tuple[dict[str, Any], ...]) -> list[dict[str, Any]]:
    items = _l2_to_responses_input(messages)
    normalized: list[dict[str, Any]] = []
    for item in items:
        if item.get("role") == "user" and isinstance(item.get("content"), list):
            normalized.append({**item, "content": _normalize_responses_user_content(item["content"])})
        else:
            normalized.append(item)
    return normalized


__all__ = [
    "ContextNode",
    "ContextTree",
    "DEFAULT_MEMORY_LIMIT",
    "DEFAULT_VIDEO_BASE_TOKEN_LIMIT",
    "EmbodimentService",
    "MemoryItem",
    "MemoryScope",
    "MetacognitiveProfile",
    "append_assistant_tool_calls",
    "append_branch_turn",
    "append_tool_result",
    "build_base_node",
    "build_metacognitive_profile",
    "build_self_model_system_message",
    "create_context_tree",
    "execute_saved_memory_tool",
    "fork_comment_floor_branch",
    "fork_dm_session_branch",
    "fork_dynamic_post_branch",
    "fork_top_level_comment_branch",
    "format_video_base_text",
    "recall_history",
    "recall_history_tool_schema",
    "render_openai_messages",
    "render_self_model_prompt",
    "save_memory",
    "saved_memory_tool_schemas",
    "slice_video_segments",
    "to_responses_input",
]
