"""Deduplicated, cooldown-governed event bus unifying background ticks and research hooks."""

from __future__ import annotations

import time
from collections import OrderedDict, deque
from collections.abc import Callable
from typing import Any, Literal
from uuid import uuid4

from pydantic import Field

from ...core.models import StrictModel, content_hash
from .event_delivery import ConsumerDeliveries

HeartbeatEventKind = Literal[
    "tick",
    "discovery_health",
    "inbox_health",
    "dm_health",
    "dynamics_health",
    "hot_topic",
    "curiosity_research",
    "video_candidate",
    "activity_pulse",
    "campaign_ready",
    "liveness_stall",
    "daily_digest",
    "custom",
]
HeartbeatSeverity = Literal["info", "attention", "urgent"]


class HeartbeatEvent(StrictModel):
    """Normalized signal published onto the always-on AgentEventBus."""

    event_id: str = Field(default_factory=lambda: str(uuid4()), min_length=1, max_length=120)
    kind: HeartbeatEventKind
    source: str = Field(min_length=1, max_length=80)
    dedup_key: str = Field(min_length=1, max_length=240)
    severity: HeartbeatSeverity = "info"
    title: str = Field(min_length=1, max_length=160)
    summary: str = Field(default="", max_length=800)
    payload: dict[str, Any] = Field(default_factory=dict)
    created_at: float = Field(default_factory=time.time)


class BusEmissionResult(StrictModel):
    """accepted and reason govern reminders only. Delivery failures retry separately."""

    accepted: bool
    reason: Literal["emitted", "deduplicated", "cooldown", "persisted_dedup"]
    event: HeartbeatEvent
    handler_errors: list[str] = Field(default_factory=list)


class AgentEventBus:
    """Deliver source revisions independently of the owner reminder cooldown."""

    def __init__(
        self,
        *,
        default_cooldown_seconds: float = 900.0,
        dedup_window_seconds: float = 3600.0,
        max_history: int = 200,
        clock: Callable[[], float] | None = None,
        state_store: Any | None = None,
        scope_getter: Callable[[], tuple[str, str]] | None = None,
    ) -> None:
        self.default_cooldown_seconds = max(0.0, float(default_cooldown_seconds))
        self.dedup_window_seconds = max(0.0, float(dedup_window_seconds))
        self._clock = clock or time.time
        self._state_store = state_store
        self._scope_getter = scope_getter
        self._history: deque[tuple[tuple[str, str], HeartbeatEvent]] = deque(maxlen=max(10, int(max_history)))
        self._last_by_key = OrderedDict()
        self._subscribers: dict[str, dict[str, Callable[[HeartbeatEvent], Any]]] = {}
        self._deliveries = ConsumerDeliveries(state_store, self._clock, self._scope)

    def _scope(self):
        return tuple(str(part or "") for part in self._scope_getter()) if self._scope_getter else ("", "")

    def subscribe(self, kind: str, handler: Callable[[HeartbeatEvent], Any], *, consumer_id: str | None = None):
        """Use a stable explicit consumer_id for multiple instances of the same callback."""
        bucket = self._subscribers.setdefault(kind, {})
        name = consumer_id or f"{handler.__module__}.{getattr(handler, '__qualname__', type(handler).__qualname__)}"
        if name in bucket and bucket[name] != handler:
            raise ValueError("同类消费者须提供不同的稳定标识")
        bucket[name] = handler
        return lambda: self.unsubscribe(kind, handler)

    def unsubscribe(self, kind, handler):
        bucket = self._subscribers.get(kind, {})
        for name in [key for key, callback in bucket.items() if callback == handler]:
            del bucket[name]
        if not bucket:
            self._subscribers.pop(kind, None)

    def _consumers_for(self, kind):
        return {**self._subscribers.get("*", {}), **self._subscribers.get(kind, {})}

    async def retry_pending(self):
        return await self._deliveries.retry(HeartbeatEvent, self._consumers_for)

    @staticmethod
    def _fingerprint(event: HeartbeatEvent) -> str:
        return content_hash(
            {
                "kind": event.kind,
                "severity": event.severity,
                "title": event.title,
                "summary": event.summary,
                "payload": event.payload,
            }
        )

    async def publish(
        self,
        event: HeartbeatEvent,
        *,
        cooldown_seconds: float | None = None,
        bypass_cooldown: bool = False,
        persisted_ttl_seconds: float | None = None,
    ) -> BusEmissionResult:
        """Commit and deliver first, then determine eligibility for a user reminder."""
        now = float(self._clock())
        digest = self._fingerprint(event)
        scope = self._scope()
        char_id, account_id = scope
        key = (*scope, event.source, event.kind, event.dedup_key)
        errors = await self._deliveries.dispatch(scope, event, digest, self._consumers_for(event.kind))
        if (
            self._state_store is not None
            and persisted_ttl_seconds is not None
            and persisted_ttl_seconds > 0
            and not bypass_cooldown
            and self._state_store.is_dedup_active(char_id, account_id, event.dedup_key, now=now)
        ):
            return BusEmissionResult(accepted=False, reason="persisted_dedup", event=event, handler_errors=errors)

        previous = self._last_by_key.get(key)
        if previous is not None and not bypass_cooldown:
            last_at, last_digest = previous
            elapsed = now - last_at
            if last_digest == digest and elapsed < self.dedup_window_seconds:
                return BusEmissionResult(accepted=False, reason="deduplicated", event=event, handler_errors=errors)
            effective_cooldown = (
                self.default_cooldown_seconds if cooldown_seconds is None else max(0.0, float(cooldown_seconds))
            )
            if elapsed < effective_cooldown:
                return BusEmissionResult(accepted=False, reason="cooldown", event=event, handler_errors=errors)

        self._last_by_key[key] = (now, digest)
        self._last_by_key.move_to_end(key)
        while len(self._last_by_key) > self._history.maxlen:
            self._last_by_key.popitem(last=False)
        self._history.append((scope, event))
        if self._state_store is not None and persisted_ttl_seconds is not None and persisted_ttl_seconds > 0:
            self._state_store.record_dedup(
                char_id,
                account_id,
                event.dedup_key,
                kind=event.kind,
                digest=digest,
                ttl_seconds=persisted_ttl_seconds,
                now=now,
            )

        return BusEmissionResult(accepted=True, reason="emitted", event=event, handler_errors=errors)

    def recent_events(self, *, kind: str | None = None, limit: int = 50) -> list[HeartbeatEvent]:
        """Return most recent emitted events, optionally filtered by kind."""
        scope = self._scope()
        items = [event for owner, event in self._history if owner == scope]
        if kind is not None:
            items = [item for item in items if item.kind == kind]
        return list(reversed(items[-max(1, int(limit)) :]))

    def clear_cooldown(self, dedup_key: str | None = None) -> None:
        """Clear cooldown/dedup state for one key or all keys."""
        if dedup_key is None:
            self._last_by_key.clear()
        else:
            for key in list(self._last_by_key):
                if key[:2] == self._scope() and key[-1] == dedup_key:
                    del self._last_by_key[key]

    def stats(self) -> dict[str, Any]:
        """Return compact bus metrics for diagnostics."""
        return {
            "tracked_keys": len(self._last_by_key),
            "history_count": len(self._history),
            "subscriber_kinds": sorted(self._subscribers),
        }
