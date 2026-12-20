"""Fault-isolated observation collection and SaliencyGate heartbeat hook."""

from __future__ import annotations

import time
from typing import Any

from ...core.observations import ObservationContext, ObservationItem, is_desktop_observation
from ...persona.memory.observations import (
    ObservationLedger,
    ObservationPolicy,
    SaliencyGate,
    observation_policy,
)
from .bus import HeartbeatEvent
from .state import HeartbeatStateStore, sanitize_pulse_text

_OBSERVATION_DEDUP_TTL_SECONDS = 7 * 86400.0


def _policy_allows_plugin(plugin_id: str, policy: ObservationPolicy) -> bool:
    if not policy.enabled:
        return False
    if plugin_id == "ai_feeds":
        return bool(policy.ai_feeds_enabled)
    if plugin_id == "system_evolution":
        return bool(policy.system_evolution_enabled)
    return True


def _resolve_ledger(runtime: Any, ledger: ObservationLedger | None, store: Any) -> ObservationLedger | None:
    if ledger is not None:
        return ledger
    existing = getattr(runtime, "observation_ledger", None)
    if existing is not None:
        return existing
    if store is not None and getattr(store, "db", None) is not None:
        return ObservationLedger(store)
    return None


async def collect_and_record_observations(
    runtime: Any,
    ledger: ObservationLedger | None,
    *,
    account_id: str = "",
    character_id: str = "",
    now: float | None = None,
    recently_surfaced_keys: set[str] | None = None,
    timeout_seconds: float | None = 10.0,
    skip_plugin_ids: set[str] | frozenset[str] = frozenset(),
) -> dict[str, Any]:
    """Run enabled observation plugins via `arun_isolated`, record to ledger, and filter proactive items."""
    store = getattr(ledger, "store", None) or getattr(runtime, "store", None)
    resolved_ledger = _resolve_ledger(runtime, ledger, store)
    if store is None:
        store = getattr(resolved_ledger, "store", None)
    policy = observation_policy(store)
    if not policy.enabled:
        return {
            "enabled": False,
            "items": [],
            "recorded": [],
            "proactive": [],
            "errors": {},
        }

    hub = getattr(runtime, "plugins", None)
    registry = hub.get_registry("observation") if hub is not None and callable(getattr(hub, "get_registry", None)) else None
    if registry is None or resolved_ledger is None:
        return {
            "enabled": True,
            "items": [],
            "recorded": [],
            "proactive": [],
            "errors": {},
        }

    now_ts = time.time() if now is None else float(now)
    collected: list[ObservationItem] = []
    errors: dict[str, str] = {}

    for plugin in registry.enabled_plugins():
        pid = plugin.meta.id
        if pid in skip_plugin_ids or not _policy_allows_plugin(pid, policy):
            continue
        ctx = ObservationContext(
            character_id=str(character_id or ""),
            account_id=str(account_id or ""),
            now_ts=now_ts,
            config=registry.get_config(pid) if callable(getattr(registry, "get_config", None)) else {},
        )
        outcome = await registry.arun_isolated(
            pid,
            plugin.collect,
            ctx,
            timeout_seconds=timeout_seconds,
        )
        if not outcome.ok:
            errors[pid] = outcome.error or "collection_failed"
            continue
        for raw in outcome.result or ():
            try:
                item = raw if isinstance(raw, ObservationItem) else ObservationItem.model_validate(raw)
            except Exception as exc:
                errors[pid] = f"ValidationError: {exc}"
                continue
            if not is_desktop_observation(item):
                collected.append(item)

    recorded: list[dict[str, Any]] = []
    if collected:
        try:
            recorded = resolved_ledger.record_many(collected)
        except Exception as exc:
            errors["ledger"] = f"RecordError: {type(exc).__name__}: {exc}"
            for item in collected:
                try:
                    recorded.append(resolved_ledger.record(item))
                except Exception as item_exc:
                    errors[item.source_plugin_id] = f"RecordError: {item_exc}"

    recorded_items = [entry["item"] for entry in recorded if isinstance(entry, dict) and entry.get("item")]
    proactive = SaliencyGate.filter_proactive(
        recorded_items,
        policy=policy,
        recently_surfaced_keys=recently_surfaced_keys,
    )
    return {
        "enabled": True,
        "items": [item.model_dump() for item in collected],
        "recorded": recorded,
        "proactive": proactive,
        "errors": errors,
    }


def _observation_to_heartbeat_event(item: dict[str, Any], *, now: float) -> HeartbeatEvent:
    dedup_key = str(item.get("dedup_key") or item.get("id") or "")
    title = str(item.get("title") or "新观察动态")[:160]
    summary = sanitize_pulse_text(str(item.get("plain_fact") or title), owner_label="你")[:800]
    return HeartbeatEvent(
        kind="custom",
        source=f"observation:{item.get('source_plugin_id') or 'plugin'}",
        dedup_key=f"obs:{dedup_key}"[:240],
        severity="info",
        title=title or "新观察动态",
        summary=summary or title,
        payload={
            "observation_id": str(item.get("id") or ""),
            "kind": str(item.get("kind") or ""),
            "scope": str(item.get("scope") or "public"),
            "source_plugin_id": str(item.get("source_plugin_id") or ""),
            "self_relevance": float(item.get("self_relevance") or 0.0),
            "evidence": dict(item.get("evidence") or {}),
            "obs_dedup_key": dedup_key,
        },
        created_at=float(now),
    )


async def observation_heartbeat_events(
    runtime: Any,
    state_store: HeartbeatStateStore,
    *,
    account_id: str,
    character_id: str,
    now: float,
    max_events: int = 2,
) -> list[HeartbeatEvent]:
    """Collect observations into ledger and return bounded, non-duplicate proactive HeartbeatEvents."""
    store = getattr(state_store, "store", None) or getattr(runtime, "store", None)
    ledger = _resolve_ledger(runtime, None, store)
    if ledger is None:
        return []
    scope_key = f"{character_id}:{account_id}" if (character_id or account_id) else "global"
    backoff = ledger.get_cursor("observation_hook_backoff", scope_key)
    skip_ids = {
        pid
        for pid, until_ts in backoff.items()
        if isinstance(until_ts, (int, float)) and float(until_ts) > float(now)
    }
    result = await collect_and_record_observations(
        runtime,
        ledger,
        account_id=account_id,
        character_id=character_id,
        now=now,
        timeout_seconds=5.0,
        skip_plugin_ids=skip_ids,
    )
    campaigns = getattr(runtime, "campaigns", None)
    if campaigns is not None and result.get("enabled") and (item := campaigns.pending()):
        if (item["character_id"], item["account_id"]) == (character_id, account_id):
            await runtime.heartbeat.bus.publish(HeartbeatEvent(
                event_id=item["event_id"], kind="campaign_ready", source="observation", title="平台活动待判断",
                dedup_key="campaign:" + item["id"], payload={"campaign_id": item["id"]},
            ))
    errors = result.get("errors") or {}
    timed_out = [pid for pid, err in errors.items() if str(err).startswith("TimeoutError")]
    if timed_out:
        updated_backoff = {
            pid: until_ts
            for pid, until_ts in backoff.items()
            if isinstance(until_ts, (int, float)) and float(until_ts) > float(now)
        }
        for pid in timed_out:
            updated_backoff[pid] = float(now) + 900.0
        ledger.set_cursor("observation_hook_backoff", scope_key, updated_backoff, updated_at=now)
    events: list[HeartbeatEvent] = []
    for raw in result.get("proactive") or ():
        item = raw.model_dump() if isinstance(raw, ObservationItem) else dict(raw)
        if item.get("surface_policy") != "proactive_eligible":
            continue
        obs_dedup = str(item.get("dedup_key") or item.get("id") or "")
        pulse_dedup = f"obs:{obs_dedup}"[:240]
        if state_store.is_dedup_active(character_id, account_id, pulse_dedup, now=now):
            continue
        events.append(_observation_to_heartbeat_event(item, now=now))
        if len(events) >= max(1, int(max_events)):
            break
    return events


def record_observation_surfacing(
    state_store: HeartbeatStateStore,
    character_id: str,
    account_id: str,
    event: HeartbeatEvent,
    *,
    now: float,
) -> None:
    """Persist surfaced observation pulse dedup key to prevent repeat proactive surfacing."""
    state_store.record_dedup(
        character_id,
        account_id,
        event.dedup_key,
        kind="observation",
        digest=str(event.payload.get("observation_id") or event.dedup_key),
        ttl_seconds=_OBSERVATION_DEDUP_TTL_SECONDS,
        now=now,
    )


__all__ = [
    "collect_and_record_observations",
    "observation_heartbeat_events",
    "record_observation_surfacing",
]
