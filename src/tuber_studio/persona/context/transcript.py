"""Budgeted transcript projections over verified, durable turns."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from typing import Any

from ...core.errors import ContextWindowExceeded, IncompleteCompaction
from ...core.models import content_hash
from ...core.store import dump
from .budget import FrameBudget, measured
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
    diagnostic: dict[str, Any] | None = None,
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

    async def probe(messages):
        try:
            return measured(await count(messages))
        except ContextWindowExceeded:
            return context_tokens + 1

    covered = installed = 0
    summary = ""
    if saved:
        previous = saved.get("covered", 0)
        endpoint = saved.get("installed", previous)
        if (type(previous) is int and type(endpoint) is int and 0 < previous <= endpoint <= len(turns)
                and saved.get("stamp") == content_hash(turns[:endpoint]) and saved.get("summary")):
            covered, installed = previous, endpoint
            summary = saved["summary"]

    candidate = wire(covered, summary)
    tokens = await probe(candidate)
    automatic = context_tokens * 9 // 10
    if not summary and tokens + output_tokens < automatic:
        return candidate, None, tokens

    budget = FrameBudget(context_tokens, measured(await count([*head, *tail])), output_tokens)
    if diagnostic is not None:
        diagnostic.update(base=budget.base, history_limit=budget.allowance)
    if not turns:
        return candidate, None, budget.base

    if summary:
        without_cached = budget.base if installed == len(turns) else await probe(wire(installed, ""))
        if (tokens + output_tokens < automatic and without_cached <= context_tokens
                and budget.accepts(tokens, without_cached=without_cached)):
            if diagnostic is not None:
                diagnostic.update(history_tokens=tokens - without_cached)
            return candidate, saved, tokens

    def summary_prompt(end: int) -> list[WireItem]:
        return [
            {"role": "system", "content": SUMMARIZATION_PROMPT + "\n保留已核验的来源、调用结果、约束和未决步骤。"},
            *summary_item(summary),
            {"role": "user", "content": dump(flattened(covered, end, provenance=True))},
        ]

    async def fits_summary(end):
        try:
            return measured(await count_summary(summary_prompt(end))) <= summary_input_limit
        except ContextWindowExceeded:
            return False

    for passes in (1, 2):
        # Preserve recent full turns when possible. Never divide a tool batch.
        start, end = covered, len(turns)
        while start < end:
            middle = (start + end) // 2
            if budget.accepts(await probe(wire(middle, summary))):
                end = middle
            else:
                start = middle + 1
        if start == covered and not summary:
            return candidate, None, tokens

        while True:
            # If all sources are already covered, shorten the summary itself.
            first, last = min(covered + 1, start), start
            if not await fits_summary(first):
                raise ContextWindowExceeded("单个已确认回合超出服务窗口，原始记录已保留")
            while first < last:
                middle = (first + last + 1) // 2
                if await fits_summary(middle):
                    first = middle
                else:
                    last = middle - 1
            summary = await summarize(summary_prompt(first))
            if not isinstance(summary, str) or not summary.strip():
                raise IncompleteCompaction("历史摘要未完整返回，原始记录已保留")
            covered = first
            if covered == start:
                break
        candidate = wire(covered, summary)
        tokens = await probe(candidate)
        if budget.accepts(tokens):
            if diagnostic is not None:
                diagnostic.update(history_tokens=tokens - budget.base)
            return candidate, {
                "covered": covered, "installed": len(turns), "stamp": content_hash(turns),
                "summary": summary, "passes": passes,
                "history_tokens": tokens - budget.base, "history_limit": budget.allowance,
            }, tokens

    raise ContextWindowExceeded("压缩历史超过剩余容量的 40%，未安装候选摘要")
