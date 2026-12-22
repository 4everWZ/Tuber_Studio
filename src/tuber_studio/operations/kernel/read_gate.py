"""Shared Bilibili read gating & rate-limit backoff state machine.

HTTP 412/429 and API -352/-412/-509 responses widen Discovery exploration
cooldowns first while keeping Inbox polling and read-only reconciliation alive.
"""

import asyncio
import contextvars
import time
from contextlib import nullcontext

from ...core.errors import SendLimitReached
from ...core.turns import operation_checkpoint
from .context import agent_depth, proactive_read, read_round

RATE_LIMIT_HTTP_CODES = frozenset({412, 429})
RATE_LIMIT_API_CODES = frozenset({-352, -412, -509})
RATE_LIMIT_KINDS = frozenset({"rate_limited"})
PIPELINE_READ = contextvars.ContextVar("operations_read_pipeline", default=None)


def is_rate_limit_error(error: BaseException) -> bool:
    """Return True for HTTP 412/429 or Bilibili -352/-412/-509 rate/risk limits."""
    kind = getattr(error, "kind", None)
    status = getattr(error, "http_status", None)
    code = getattr(error, "code", None)
    wait_for = getattr(error, "wait_for", None)
    if kind in RATE_LIMIT_KINDS or status in RATE_LIMIT_HTTP_CODES or code in RATE_LIMIT_API_CODES:
        return True
    if wait_for == "rate_limit":
        return True
    message = str(error)
    return any(token in message for token in ("HTTP 412", "HTTP 429", "-352", "-412", "-509"))


class PlatformReadGate:
    """Coordinates read pacing, retries, and Discovery-first rate-limit backoff."""

    def __init__(
        self,
        *,
        read_interval: float = 0.25,
        discovery_base_cooldown: float = 60.0,
        discovery_max_cooldown: float = 900.0,
    ):
        self.read_interval = float(read_interval)
        self.read_lock = asyncio.Lock()
        self.last_read = 0.0
        self.discovery_base_cooldown = float(discovery_base_cooldown)
        self.discovery_max_cooldown = float(discovery_max_cooldown)
        self._discovery_backoff: dict[str, dict] = {}
        self._inbox_last_restricted: dict[str, dict] = {}
        self._inbox_blocks: dict[tuple[str, str], dict] = {}
        self._inbox_locks: dict[tuple[str, str], asyncio.Lock] = {}

    def _scope_key(self, account_id="") -> str:
        return str(account_id or "__default__")

    def discovery_backoff(self, account_id="", *, now: float | None = None) -> dict | None:
        current = time.time() if now is None else now
        entry = self._discovery_backoff.get(self._scope_key(account_id))
        if entry and entry["until"] > current:
            return dict(entry)
        return None

    def allows(self, pipeline: str, *, account_id="", reconciliation: bool = False, now: float | None = None) -> bool:
        """Inbox polling and read-only reconciliation stay alive even when Discovery is backed off."""
        if reconciliation or pipeline == "inbox":
            return True
        if pipeline == "discovery":
            return self.discovery_backoff(account_id, now=now) is None
        return True

    def record_restriction(
        self, error: BaseException, *, pipeline: str = "discovery", account_id="", now: float | None = None,
        operation: str = "",
    ) -> dict:
        """First failure protects the account. Recurrence widens only the affected Inbox operation."""
        current = time.time() if now is None else now
        key = self._scope_key(account_id)
        endpoint = (key, operation) if pipeline == "inbox" and operation else None
        repeated = self._inbox_blocks.get(endpoint) if endpoint else None
        prev = repeated or self._discovery_backoff.get(key)
        strikes = (prev["strikes"] + 1) if prev else 1
        # Keep the diagnostic count independent of the bounded wait. A busy
        # account can see thousands of restrictions without a Discovery success.
        delay = prev["cooldown_seconds"] * 2 if prev else self.discovery_base_cooldown
        cooldown = min(self.discovery_max_cooldown, delay)
        until = max(current + cooldown, getattr(error, "next_at", None) or 0)
        state = {
            "until": until,
            "cooldown_seconds": cooldown,
            "strikes": strikes,
            "source_pipeline": pipeline,
            "reason": str(error),
            "http_status": getattr(error, "http_status", None),
            "code": getattr(error, "code", None),
        }
        if not repeated:
            self._discovery_backoff[key] = state
        if endpoint:
            self._inbox_blocks[endpoint] = state
        if pipeline == "inbox":
            self._inbox_last_restricted[key] = {
                "at": current,
                "operation": operation,
                "until": until,
                "reason": str(error),
                "http_status": getattr(error, "http_status", None),
                "code": getattr(error, "code", None),
            }
        return dict(state)

    def record_success(self, *, pipeline: str = "discovery", account_id="", now: float | None = None) -> None:
        """Clear Discovery backoff strikes after a post-cooldown Discovery read succeeds."""
        current = time.time() if now is None else now
        key = self._scope_key(account_id)
        entry = self._discovery_backoff.get(key)
        if pipeline == "discovery" and entry and entry["until"] <= current:
            self._discovery_backoff.pop(key, None)

    def status(self, account_id="", *, now: float | None = None) -> dict:
        current = time.time() if now is None else now
        key = self._scope_key(account_id)
        backoff = self.discovery_backoff(account_id, now=current)
        return {
            "discovery_paused": backoff is not None,
            "discovery_backoff": backoff,
            "inbox_allowed": True,
            "reconciliation_allowed": True,
            "inbox_last_restricted": self._inbox_last_restricted.get(key),
        }

    async def gate(
        self,
        *,
        reserve_budget=None,
        quota_check=None,
        pipeline: str | None = None,
        account_id="",
        reconciliation: bool = False,
    ) -> None:
        identity = read_round.get()
        if checkpoint := operation_checkpoint.get():
            checkpoint()
        effective_pipeline = pipeline or PIPELINE_READ.get() or ("discovery" if proactive_read.get() else "general")
        if effective_pipeline == "discovery" and not reconciliation:
            if backoff := self.discovery_backoff(account_id):
                raise SendLimitReached("平台读频受限，暂停探索读取并优先保障收件箱", backoff["until"])
        if identity and reserve_budget is not None:
            reserve_budget(identity)
        async with self.read_lock:
            await asyncio.sleep(max(0, self.last_read + self.read_interval - time.monotonic()))
            if checkpoint:
                checkpoint()
            if proactive_read.get() and quota_check is not None:
                if due := quota_check():
                    raise SendLimitReached("评论小时额度已用完，读取进度已保存", due)
            self.last_read = time.monotonic()

    async def read(
        self,
        method,
        *args,
        retries: int = 0,
        gate_fn=None,
        use_adapter_gate: bool = False,
        pipeline: str | None = None,
        account_id="",
        reconciliation: bool = False,
        read_scope: str = "",
        **kwargs,
    ):
        effective_pipeline = pipeline or PIPELINE_READ.get() or ("discovery" if proactive_read.get() else "general")
        if effective_pipeline == "discovery" and not reconciliation:
            if backoff := self.discovery_backoff(account_id):
                raise SendLimitReached("平台读频受限，暂停探索读取并优先保障收件箱", backoff["until"])
        # Scope by the adapter operation, never by target, query or credentials.
        # Other inbound methods remain available while one endpoint cools down.
        operation = getattr(method, "__qualname__", type(method).__name__)
        if read_scope:
            operation += ":" + read_scope
        endpoint = (self._scope_key(account_id), operation)
        throttle_inbox = effective_pipeline == "inbox" and not reconciliation
        # Pacing is per HTTP request. This separate lock covers return/exception
        # as well, so a concurrent poll observes the first restriction.
        lock = self._inbox_locks.setdefault(endpoint, asyncio.Lock()) if throttle_inbox else nullcontext()
        async with lock:
            for attempt in range(retries + 1):
                if not reconciliation and (paused := self._inbox_blocks.get(endpoint)):
                    if paused["until"] > time.time():
                        raise SendLimitReached("此收件来源读取受限，保留原游标", paused["until"])
                try:
                    if not use_adapter_gate and gate_fn is not None:
                        await gate_fn()
                    result = await method(*args, **kwargs)
                    if throttle_inbox:
                        self._inbox_blocks.pop(endpoint, None)
                    self.record_success(pipeline=effective_pipeline, account_id=account_id)
                    return result
                except SendLimitReached:
                    # A local wait is not another platform failure.
                    raise
                except ValueError as error:
                    if is_rate_limit_error(error):
                        self.record_restriction(
                            error, pipeline=effective_pipeline, account_id=account_id, operation=operation,
                        )
                        raise
                    if getattr(error, "kind", None) != "network" or attempt >= retries:
                        raise
                    await asyncio.sleep(0.5 * (attempt + 1))

    async def read_proactively(self, method, *args, **kwargs):
        token = proactive_read.set(True)
        pipeline_token = PIPELINE_READ.set("discovery")
        try:
            return await method(*args, **kwargs)
        finally:
            PIPELINE_READ.reset(pipeline_token)
            proactive_read.reset(token)


__all__ = [
    "PIPELINE_READ",
    "PlatformReadGate",
    "RATE_LIMIT_API_CODES",
    "RATE_LIMIT_HTTP_CODES",
    "RATE_LIMIT_KINDS",
    "agent_depth",
    "is_rate_limit_error",
    "proactive_read",
    "read_round",
]
