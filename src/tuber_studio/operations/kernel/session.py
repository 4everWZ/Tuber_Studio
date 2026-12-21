"""Native multi-turn + Responses API tool loop runner for operations channels."""

from __future__ import annotations

import inspect
import json
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import httpx

from ...core.models import content_hash
from ...core.turns import model_request_guard
from ...infra.inference.api_providers import APIProvider
from ...infra.inference.providers import public_error
from ...infra.inference.responses_provider import FunctionCall, ResponsesClient, ResponseTurn
from ...persona.context.transcript import response_transcript
from .continuations import GenerationFeedback
from .l2_bridge import (
    ContextTree,
    append_assistant_tool_calls,
    append_branch_turn,
    append_tool_result,
    render_openai_messages,
    to_responses_input,
)
from .single_action import selected_action, single_action_request
from .tools import OperationToolSession, operation_tool_definitions, validate_spoken_output


@dataclass
class OperationTurnResult:
    """Result returned by one completed multi-turn operations agent session."""

    action: str  # "speak" | "skip" | "handoff_private"
    text: str = ""
    skip_reason: str = ""
    skip_explanation: str = ""
    handoff: dict[str, Any] | None = None
    video_engagement: dict[str, Any] | None = None
    provenance: list[str] = field(default_factory=list)
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    tree: ContextTree | None = None
    branch_id: str = ""
    usage: dict[str, Any] = field(default_factory=dict)
    elapsed_ms: float = 0.0
    transport: str = "responses"
    terminal_arguments: dict[str, Any] | None = None
    terminal_issue: str = ""

    def model_dump(self) -> dict[str, Any]:
        return {
            "action": self.action,
            "text": self.text,
            "skip_reason": self.skip_reason,
            "skip_explanation": self.skip_explanation,
            "handoff": self.handoff,
            "video_engagement": self.video_engagement,
            "provenance": list(self.provenance),
            "tool_calls": list(self.tool_calls),
            "usage": dict(self.usage),
            "elapsed_ms": self.elapsed_ms,
            "transport": self.transport,
        }


def _normalize_calls(raw_calls: tuple | list) -> tuple[FunctionCall, ...]:
    normalized: list[FunctionCall] = []
    for call in raw_calls or ():
        if isinstance(call, FunctionCall):
            normalized.append(call)
        elif isinstance(call, dict):
            fn = call.get("function") or {}
            name = str(call.get("name") or fn.get("name") or "")
            raw_args = call.get("arguments") if "arguments" in call else fn.get("arguments", {})
            args = json.loads(raw_args) if isinstance(raw_args, str) and raw_args.strip() else dict(raw_args or {})
            normalized.append(FunctionCall(call_id=str(call.get("call_id") or call.get("id") or ""), name=name, arguments=args))
        else:
            args = getattr(call, "arguments", {})
            if isinstance(args, str):
                args = json.loads(args) if args.strip() else {}
            normalized.append(
                FunctionCall(
                    call_id=str(getattr(call, "call_id", "") or getattr(call, "id", "")),
                    name=str(getattr(call, "name", "")),
                    arguments=dict(args or {}),
                )
            )
    return tuple(normalized)


def _uses_mock_transport(llm: Any) -> bool:
    client = getattr(llm, "client", None)
    return isinstance(getattr(client, "_transport", None), httpx.MockTransport)


async def _call_single_turn(
    runtime: Any,
    tree: ContextTree,
    branch_id: str,
    tools: list[dict[str, Any]],
    *,
    tool_choice: str = "auto",
    parallel_tool_calls: bool | None = None,
    max_output_tokens: int | None = None,
    thinking: bool = True,
    responses_client: Any = None,
    tool_session: OperationToolSession | None = None,
    validate: Callable[[], None] | None = None,
) -> tuple[ResponseTurn, str]:
    """Dispatch one Responses-style model turn with clean test-stub compatibility."""
    messages = render_openai_messages(tree, branch_id)
    responses_input = to_responses_input(messages)
    parallel = {} if parallel_tool_calls is None else {"parallel_tool_calls": parallel_tool_calls}

    async def create(client, budget):
        options = {
            "tools": tools if tool_choice != "none" else (),
            "tool_choice": tool_choice if tools and tool_choice != "none" else None,
            "store": False,
            "thinking": thinking,
            "max_output_tokens": budget,
            **parallel,
        }
        wire = responses_input
        single = isinstance(client, ResponsesClient) and tool_choice == "required" and parallel_tool_calls is False
        if single:
            # Measure exactly the request that will be sent. Keep checkpoints in
            # domain tool names so a resumed lookup can change the allowed choices.
            wire, projection = single_action_request(wire, tools)
            options.update(projection)
        context = getattr(runtime, "operation_context", None)
        if context is not None and isinstance(client, ResponsesClient) and tool_session is not None:
            head, _, _ = response_transcript(wire)
            scope = "operation-transcript:" + content_hash([
                tool_session.account_id, tool_session.channel, tool_session.resource, tool_session.root_id, head,
            ])
            wire = await context.prepare_responses(scope, tool_session.character, client, wire, options, validate=validate)
        if validate is not None:
            validate()
        with model_request_guard(validate):
            turn = await client.create(wire, **options)
        return selected_action(turn, tools) if single else turn

    client = (
        responses_client
        or getattr(runtime, "operation_responses", None)
        or getattr(runtime, "responses_client", None)
    )
    if client is not None:
        client_budget = getattr(getattr(client, "config", None), "max_output_tokens", None)
        call_budget = (
            max(1024, int(client_budget))
            if thinking and max_output_tokens is None and type(client_budget) is int and client_budget < 1024
            else max_output_tokens
        )
        turn = await create(client, call_budget)
        return turn, "responses"

    llm = getattr(runtime, "operation_llm", None)
    if llm is not None and hasattr(llm, "create"):
        turn = await create(llm, max_output_tokens)
        return turn, "responses"

    if llm is not None and isinstance(llm, APIProvider) and not _uses_mock_transport(llm) and getattr(runtime, "settings", None) is not None:
        async with ResponsesClient.from_settings(runtime.settings) as managed:
            turn = await create(managed, max_output_tokens)
            return turn, "responses"

    if llm is not None:
        for method_name in ("create_response", "respond", "generate_turn"):
            fn = getattr(llm, method_name, None)
            if callable(fn):
                res = fn(
                    responses_input,
                    tools=tools if tool_choice != "none" else (),
                    tool_choice=tool_choice,
                    messages=messages,
                    max_output_tokens=max_output_tokens,
                    **parallel,
                )
                if inspect.isawaitable(res):
                    res = await res
                if isinstance(res, ResponseTurn):
                    return res, "stub_responses"
                if isinstance(res, dict):
                    return (
                        ResponseTurn(
                            id=str(res.get("id") or "stub"),
                            calls=_normalize_calls(res.get("calls") or ()),
                            text=str(res.get("text") or res.get("content") or ""),
                            raw=res,
                        ),
                        "stub_responses",
                    )
        if callable(getattr(llm, "generate_text", None)):
            text = await llm.generate_text(messages, max_tokens=max_output_tokens or 1024)
            return ResponseTurn(id="text_compat", calls=(), text=str(text or ""), raw={}), "chat_text_compat"
        if callable(getattr(llm, "generate", None)):
            reply = await llm.generate(messages, getattr(runtime, "character", {}), f"{branch_id}", None)
            if hasattr(reply, "text"):
                text = str(reply.text or "")
            elif hasattr(reply, "spoken_text"):
                text = str(reply.spoken_text or "")
            elif isinstance(reply, dict):
                text = str(reply.get("text") or reply.get("spoken_text") or "")
            else:
                text = str(reply or "")
            return ResponseTurn(id="generate_compat", calls=(), text=text, raw={}), "generate_compat"

    raise ValueError("没有可用的模型响应客户端")


def should_use_native_turns(
    runtime: Any,
    *,
    allow_runtime_hooks: tuple[str, ...] = (),
    llm_override_attrs: tuple[str, ...] = ("generate_json", "generate_operation", "generate"),
) -> bool:
    """Return True when Responses native multi-turn should run instead of legacy JSON/Reply hooks."""
    if getattr(runtime, "operation_responses", None) is not None or getattr(runtime, "responses_client", None) is not None:
        return True
    if any(hook in getattr(runtime, "__dict__", {}) for hook in allow_runtime_hooks):
        return False
    llm = getattr(runtime, "operation_llm", None)
    if llm is None:
        return False
    if any(name in getattr(llm, "__dict__", {}) for name in llm_override_attrs):
        return False
    if any(callable(getattr(llm, method, None)) for method in ("create", "create_response", "respond", "generate_turn")):
        return True
    if _uses_mock_transport(llm):
        return False
    return callable(getattr(llm, "generate_text", None)) or isinstance(llm, APIProvider) or type(llm).__name__ == "APIProvider"


async def run_tool_session(
    runtime: Any,
    tree: ContextTree,
    branch_id: str,
    tool_session: OperationToolSession,
    *,
    tool_names: tuple[str, ...] | list[str] | set[str] | None = None,
    spoken_kind: str = "reply_public",
    max_rounds: int = 6,
    max_output_tokens: int | None = None,
    max_text_length: int | None = None,
    thinking: bool = True,
    responses_client: Any = None,
    checkpoint: dict | None = None,
    save_checkpoint: Callable[[dict], None] | None = None,
    guard: Callable[[], None] | None = None,
    result_guard: Callable[[], None] | None = None,
    terminal_tool: dict[str, Any] | Callable[[], dict[str, Any]] | None = None,
    require_tool: Callable[[], bool] | None = None,
) -> OperationTurnResult:
    """Run native multi-turn tool-calling session until plain-text speech or terminal tool."""
    started = time.perf_counter()
    tools = operation_tool_definitions(format="responses", include=tool_names)
    effective_max_output_tokens = (
        max(1024, int(max_output_tokens))
        if thinking and max_output_tokens is not None
        else max_output_tokens
    )
    total_usage: dict[str, int] = {}
    transport_used = "responses"
    rounds = list((checkpoint or {}).get("rounds", ()))

    def save_round() -> None:
        if save_checkpoint is not None:
            save_checkpoint({"rounds": rounds})

    for round_index in range(max_rounds):
        if guard is not None:
            guard()
        allow_tools = round_index < max_rounds - 1
        # A tool result (including one restored from a checkpoint) can unlock
        # additional arguments for a subsequent submission in this session.
        definition = terminal_tool() if callable(terminal_tool) else terminal_tool
        terminal_name = definition["name"] if definition else None
        if round_index < len(rounds):
            recorded = rounds[round_index]
            calls = _normalize_calls(recorded["calls"])
            raw_text, raw_usage, transport_used = recorded["text"], recorded["usage"], recorded["transport"]
        else:
            available_tools = tools if allow_tools else []
            if definition:
                available_tools = [*tools, definition] if allow_tools else [
                    definition, *(tool for tool in tools if tool["name"] == "skip_reply"),
                ]
            tool_choice = "none"
            if available_tools:
                tool_choice = "required" if require_tool and require_tool() else "auto"
            turn, transport_used = await _call_single_turn(
                runtime,
                tree,
                branch_id,
                available_tools,
                tool_choice=tool_choice,
                # A terminal submission must stand alone, including on the last round.
                parallel_tool_calls=False if terminal_tool else None,
                max_output_tokens=effective_max_output_tokens,
                thinking=thinking,
                responses_client=responses_client,
                tool_session=tool_session,
                validate=guard,
            )
            raw_text = turn.text or ""
            raw_usage = (turn.raw or {}).get("usage") if isinstance(turn.raw, dict) else None
            calls = _normalize_calls(turn.calls)
            recorded = {
                "text": raw_text,
                "usage": raw_usage,
                "transport": transport_used,
                "calls": [{"call_id": call.call_id, "name": call.name, "arguments": call.arguments} for call in calls],
                "results": {},
            }
            if save_checkpoint is not None:
                rounds.append(recorded)
                save_round()
        if isinstance(raw_usage, dict):
            for k in ("input_tokens", "output_tokens", "prompt_tokens", "completion_tokens"):
                if isinstance(raw_usage.get(k), int):
                    total_usage[k] = total_usage.get(k, 0) + int(raw_usage[k])

        terminal = next((call for call in calls if call.name == terminal_name), None)
        terminal_issue = ""
        if terminal:
            if validate_result := result_guard or guard:
                validate_result()
            if len(calls) != 1:
                terminal_issue = "终稿提交与其他工具同轮返回，保留原文待审"
            submitted_text = terminal.arguments.get("content")
            raw_text = submitted_text if isinstance(submitted_text, str) else raw_text
            receipt = {"ok": not terminal_issue, "status": "received" if not terminal_issue else "review"}
            if terminal.call_id not in recorded["results"] and save_checkpoint is not None:
                recorded["results"][terminal.call_id] = receipt
                save_round()
            append_assistant_tool_calls(tree, branch_id, (terminal,))
            append_tool_result(tree, branch_id, tool_call_id=terminal.call_id, name=terminal.name, result=receipt)
        elif calls:
            if (len(calls) > 1 and terminal_name and require_tool and require_tool()
                    and any(call.call_id not in recorded["results"] for call in calls)):
                raise ValueError("本轮返回多个动作，未执行工具")
            append_assistant_tool_calls(tree, branch_id, calls, content=raw_text)
            for call in calls:
                validate_tool = (result_guard or guard) if call.name == "skip_reply" else guard
                if validate_tool is not None:
                    validate_tool()
                if call.call_id in recorded["results"]:
                    result = recorded["results"][call.call_id]
                    tool_session.restore_result(call.name, call.arguments, result)
                else:
                    result = await tool_session.execute(call.name, call.arguments)
                    if save_checkpoint is not None:
                        recorded["results"][call.call_id] = result
                        save_round()
                append_tool_result(tree, branch_id, tool_call_id=call.call_id, name=call.name, result=result)
            pop_observations = getattr(tool_session, "pop_visual_observations", None)
            if callable(pop_observations):
                for obs_content in pop_observations():
                    append_branch_turn(tree, branch_id, {"role": "user", "content": obs_content})
            if tool_session.handoff_queued is not None:
                return OperationTurnResult(
                    action="handoff_private",
                    handoff=dict(tool_session.handoff_queued),
                    video_engagement=tool_session.video_engagement,
                    provenance=list(tool_session.provenance),
                    tool_calls=list(tool_session.tool_events),
                    tree=tree,
                    branch_id=branch_id,
                    usage=total_usage,
                    elapsed_ms=(time.perf_counter() - started) * 1000,
                    transport=transport_used,
                )
            if tool_session.skipped is not None:
                return OperationTurnResult(
                    action="skip",
                    skip_reason=tool_session.skipped["reason"],
                    skip_explanation=tool_session.skipped["explanation"],
                    video_engagement=tool_session.video_engagement,
                    provenance=list(tool_session.provenance),
                    tool_calls=list(tool_session.tool_events),
                    tree=tree,
                    branch_id=branch_id,
                    usage=total_usage,
                    elapsed_ms=(time.perf_counter() - started) * 1000,
                    transport=transport_used,
                )
            continue

        try:
            clean_text = validate_spoken_output(raw_text, kind=spoken_kind, max_length=max_text_length)
        except ValueError as error:
            raise GenerationFeedback(
                public_error(error),
                original_output=raw_text,
            ) from None
        if terminal is None:
            append_branch_turn(tree, branch_id, {"role": "assistant", "content": clean_text})
        return OperationTurnResult(
            action="speak",
            text=clean_text,
            video_engagement=tool_session.video_engagement,
            provenance=list(tool_session.provenance),
            tool_calls=list(tool_session.tool_events),
            tree=tree,
            branch_id=branch_id,
            usage=total_usage,
            elapsed_ms=(time.perf_counter() - started) * 1000,
            transport=transport_used,
            terminal_arguments=terminal.arguments if terminal else None,
            terminal_issue=terminal_issue,
        )

    raise GenerationFeedback("本轮多次工具调用后仍未完成自然发言或明确跳过")
