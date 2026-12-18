"""Encode a required, non-parallel operations turn as one named Responses call."""

from __future__ import annotations

import json
from dataclasses import replace

from ...infra.inference.responses_provider import FunctionCall, ResponseTurn

_NAME = "choose_action"


def single_action_request(items: list[dict], tools: list[dict]) -> tuple[list[dict], dict]:
    """Keep the individual tool schemas and historical call IDs intact on the wire."""
    choices = [
        {
            "type": "object", "additionalProperties": False, "required": ["name", "arguments"],
            "properties": {
                "name": {"type": "string", "enum": [tool["name"]], "description": tool["description"]},
                "arguments": tool["parameters"],
            },
        }
        for tool in tools
    ]
    definition = {
        "type": "function", "name": _NAME, "strict": True,
        "description": "选择这轮的一个动作。取材后等结果，交稿或暂缓后本次评估结束。",
        "parameters": {
            "type": "object", "additionalProperties": False,
            "properties": {"action": {"anyOf": choices}}, "required": ["action"],
        },
    }
    history = []
    for item in items:
        if item.get("type") == "function_call":
            action = {"name": item["name"], "arguments": json.loads(item["arguments"])}
            item = item | {"name": _NAME, "arguments": json.dumps({"action": action}, ensure_ascii=False)}
        history.append(item)
    return history, {"tools": [definition], "tool_choice": {"type": "function", "name": _NAME}}


def _decode(call: FunctionCall, allowed: set[str]) -> FunctionCall:
    action = call.arguments.get("action")
    if (
        call.name != _NAME or set(call.arguments) != {"action"} or not isinstance(action, dict)
        or set(action) != {"name", "arguments"} or not isinstance(action["arguments"], dict)
        or not isinstance(action["name"], str) or action["name"] not in allowed
    ):
        raise ValueError("动作未声明或参数格式无效，未执行工具")
    return FunctionCall(call.call_id, action["name"], action["arguments"])


def selected_action(turn: ResponseTurn, tools: list[dict]) -> ResponseTurn:
    """Leave a completed mixed response intact for the session's terminal review guard."""
    if not turn.calls:
        # A completed text-only draft still belongs to the normal source review
        # path. Incomplete responses are rejected by the transport before this.
        return turn
    allowed = {tool["name"] for tool in tools}
    return replace(turn, calls=tuple(_decode(call, allowed) for call in turn.calls))
