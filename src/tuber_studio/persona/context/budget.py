"""Hard request and projection limits shared by context adapters."""

import asyncio
from dataclasses import dataclass

from ...core.errors import ContextWindowExceeded, IncompleteCompaction
from ...core.turns import check_model_request

HISTORY_PERCENT = 40


def measured(tokens):
    if type(tokens) is not int or tokens <= 0:
        raise IncompleteCompaction("服务未返回有效的输入计量，未替换原历史")
    return tokens


@dataclass(frozen=True)
class FrameBudget:
    window: int
    base: int
    reserve: int

    def __post_init__(self):
        measured(self.window)
        measured(self.base)
        if type(self.reserve) is not int or self.reserve < 0 or self.base + self.reserve > self.window:
            raise ContextWindowExceeded("本轮必要输入与输出预留超出服务窗口，已保留原始记录")

    @property
    def allowance(self):
        return (self.window - self.base - self.reserve) * HISTORY_PERCENT // 100

    def accepts(self, tokens, *, without_cached=None):
        # Appends since the last install must appear unchanged on both sides.
        baseline = self.base if without_cached is None else measured(without_cached)
        return measured(tokens) + self.reserve <= self.window and tokens - baseline <= self.allowance


class SummaryOperation:
    """Reserve worst-case usage before each call, including failed attempts."""

    def __init__(self, provider, window, config):
        self.provider = provider
        self.window = window
        self.timeout = config.get("compaction_timeout_seconds", 600)
        self.retries = config.get("compaction_max_retries", 3)
        # Two installation passes, allowing split prompts and a shared retry pool.
        self.remaining = (4 + self.retries) * window
        self.reservations = []

    async def count(self, messages):
        check_model_request()
        tokens = measured(await self.provider.count_tokens(messages))
        check_model_request()
        return tokens

    async def request(self, messages, output):
        async with asyncio.timeout(self.timeout):
            tokens = await self.count(messages)
            cost = tokens + output
            if cost > self.window:
                raise ContextWindowExceeded("单次摘要请求超窗，已保留原始记录")
            if cost > self.remaining:
                raise IncompleteCompaction("本次整理累计预算不足，已保留原始记录")
            self.remaining -= cost
            self.reservations.append(cost)
            result = await self.provider.summarize(messages, max_tokens=output)
            check_model_request()
            return result
