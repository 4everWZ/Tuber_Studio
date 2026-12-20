"""Budgeted transcript projections over verified, durable turns."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from typing import Any

from ...core.errors import ContextWindowExceeded, IncompleteCompaction
from ...core.models import content_hash
from ...core.store import dump
from .budget import FrameBudget, measured
from .compaction import SUMMARIZATION_PROMPT, SUMMARY_PREFIX
from .sources import source_kind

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
            item if provenance else
            {key: value for key, value in item.items() if key not in {"_source_id", "_source_kind", "_source_revision"}}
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

    covered = installed = generation = 0
    summary = ""
    if saved:
        previous = saved.get("covered", 0)
        endpoint = saved.get("installed", previous)
        if (saved.get("authority") == "derived" and type(saved.get("generation")) is int
                and type(previous) is int and type(endpoint) is int and 0 < previous <= endpoint <= len(turns)
                and saved.get("stamp") == content_hash(turns[:endpoint]) and saved.get("summary")):
            covered, installed = previous, endpoint
            generation = saved["generation"]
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

    def summary_prompt(end: int, *, originals=False) -> list[WireItem]:
        return [
            {"role": "system", "content": SUMMARIZATION_PROMPT + "\n保留来源、承诺、更正和未决项，区分虚构、推测、玩笑与核验结果。"},
            *([] if originals else summary_item(summary)),
            {"role": "user", "content": dump(flattened(0 if originals else covered, end, provenance=True))},
        ]

    async def fits_summary(messages):
        try:
            return measured(await count_summary(messages)) <= summary_input_limit
        except ContextWindowExceeded:
            return False

    async def corroborate(end, require_raw):
        """Prefer one original prefix. Under pressure, recheck typed commitments and corrections."""
        request = summary_prompt(end)
        if not covered or (not generation and end != covered and not require_raw):
            return request, end, 0
        raw = summary_prompt(end, originals=True)
        if await fits_summary(raw):
            return raw, end, end
        anchors = [turn for turn in turns[:covered] if source_kind(turn) in ("commitment", "correction")]
        if not anchors and end == covered:
            anchors = [turns[0]]
        if not anchors and not require_raw:
            return request, end, 0
        while anchors:
            candidate = [*request[:-1], {"role": "user", "content": dump({
                "复核原件": anchors, "新增": flattened(covered, end, provenance=True),
            })}]
            if await fits_summary(candidate):
                return candidate, end, len(anchors)
            if end - covered <= 1:
                break
            end = (end + covered) // 2
        raise ContextWindowExceeded("无法同时核对原件与历史摘要，已保留原始记录")

    refreshed = 0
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
            require_raw = not await fits_summary(summary_prompt(first))
            if require_raw:
                if not covered or not await fits_summary(summary_prompt(first, originals=True)):
                    raise ContextWindowExceeded("单个已确认回合超出服务窗口，原始记录已保留")
                last = first
            while first < last:
                middle = (first + last + 1) // 2
                if await fits_summary(summary_prompt(middle)):
                    first = middle
                else:
                    last = middle - 1
            request, first, refreshed = await corroborate(first, require_raw)
            summary = await summarize(request)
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
                "authority": "derived", "generation": generation + 1, "refreshed_from_originals": refreshed,
                "covered": covered, "installed": len(turns), "stamp": content_hash(turns),
                "summary": summary, "passes": passes,
                "history_tokens": tokens - budget.base, "history_limit": budget.allowance,
            }, tokens

    raise ContextWindowExceeded("压缩历史超过剩余容量的 40%，未安装候选摘要")
