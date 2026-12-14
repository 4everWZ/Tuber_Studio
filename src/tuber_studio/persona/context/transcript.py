"""Budgeted transcript projections over verified, durable turns."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from typing import Any

from ...core.errors import ContextWindowExceeded, IncompleteCompaction
from ...core.models import content_hash
from ...core.store import dump
from .compaction import SUMMARIZATION_PROMPT, SUMMARY_PREFIX

WireItem = dict[str, Any]
Turn = Sequence[WireItem]


def response_transcript(items: Sequence[WireItem]) -> tuple[list[WireItem], list[Turn], list[WireItem]]:
    """Keep each native call batch with every corresponding function output."""
    head, turns, pending = [], [], []
    open_calls: set[str] = set()
    for item in items:
        kind = item.get("type")
        if kind == "function_call":
            pending.append(item)
            open_calls.add(item["call_id"])
        elif kind == "function_call_output":
            pending.append(item)
            if item["call_id"] in open_calls:
                open_calls.remove(item["call_id"])
                if not open_calls:
                    turns.append(pending)
                    pending = []
        elif item.get("role") == "assistant" or turns or pending:
            pending.append(item)
        else:
            head.append(item)
    return head, turns, pending


async def fit_transcript(
    head: Sequence[WireItem],
    turns: Sequence[Turn],
    tail: Sequence[WireItem],
    *,
    count: Callable[[list[WireItem]], Awaitable[int]],
    summarize: Callable[[list[WireItem]], Awaitable[str]],
    count_summary: Callable[[list[WireItem]], Awaitable[int]],
    summary_input_limit: int,
    context_tokens: int,
    output_tokens: int,
    saved: dict[str, Any] | None = None,
) -> tuple[list[WireItem], dict[str, Any] | None, int]:
    """Compact only complete turns and keep authoritative inputs in their owning store."""

    def flattened(first: int, last: int, *, provenance=False) -> list[WireItem]:
        return [
            item if provenance or "_source_id" not in item else
            {key: value for key, value in item.items() if key != "_source_id"}
            for turn in turns[first:last] for item in turn
        ]

    def summary_item(summary: str) -> list[WireItem]:
        return [{"role": "user", "content": SUMMARY_PREFIX + "\n" + summary}] if summary else []

    def wire(start: int, summary: str) -> list[WireItem]:
        return [*head, *summary_item(summary), *flattened(start, len(turns)), *tail]

    covered = 0
    summary = ""
    if saved:
        previous = saved.get("covered", 0)
        if isinstance(previous, int) and 0 < previous <= len(turns) and saved.get("stamp") == content_hash(turns[:previous]):
            covered = previous
            summary = str(saved["summary"])

    input_limit = context_tokens - output_tokens
    automatic = min(input_limit, context_tokens * 9 // 10 - output_tokens)
    target = max(1, context_tokens * 4 // 10 - output_tokens)
    candidate = wire(covered, summary)
    tokens = await count(candidate)
    if tokens < automatic or (not turns and tokens <= input_limit):
        return candidate, None, tokens

    base = await count([*head, *tail])
    if base > input_limit:
        raise ContextWindowExceeded("当前授权范围、工具和本轮输入超出服务窗口，已保留原始记录")

    goal = max(target, base)
    passes = 0

    def summary_prompt(end: int) -> list[WireItem]:
        return [
            {"role": "system", "content": SUMMARIZATION_PROMPT + "\n保留已核验的来源、调用结果、约束和未决步骤。"},
            *summary_item(summary),
            {"role": "user", "content": dump(flattened(covered, end, provenance=True))},
        ]

    for _ in range(2):
        # Use the actual rendered frame to retain as many complete turns as fit.
        start, end = covered, len(turns)
        while start < end:
            middle = (start + end) // 2
            if await count(wire(middle, summary)) <= goal:
                end = middle
            else:
                start = middle + 1
        next_covered = start
        if next_covered == covered:
            break
        passes += 1

        # Older turns may themselves need more than one summarization request.
        while covered < next_covered:
            first, last = covered + 1, next_covered
            if await count_summary(summary_prompt(first)) > summary_input_limit:
                raise ContextWindowExceeded("单个已确认回合超出服务窗口，原始记录已保留")
            while first < last:
                middle = (first + last + 1) // 2
                if await count_summary(summary_prompt(middle)) <= summary_input_limit:
                    first = middle
                else:
                    last = middle - 1
            summary = await summarize(summary_prompt(first))
            if not isinstance(summary, str) or not summary.strip():
                raise IncompleteCompaction("历史摘要未完整返回，原始记录已保留")
            covered = first
        candidate = wire(covered, summary)
        tokens = await count(candidate)
        if tokens <= goal:
            break

    if tokens > input_limit:
        raise ContextWindowExceeded("历史摘要和当前材料仍超出服务窗口，原始记录已保留")
    state = (
        {"covered": covered, "stamp": content_hash(turns[:covered]), "summary": summary, "passes": passes}
        if passes else None
    )
    return candidate, state, tokens
