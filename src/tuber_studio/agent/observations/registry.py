"""Observation plugin registry and built-in observation plugin assembly entrypoint."""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import Any
from zoneinfo import ZoneInfo

from ...core.observations import (
    DESKTOP_PERCEPTION,
    CalendarOpportunity,
    CalendarSource,
    CapabilityObserver,
    DesktopObservationEvent,
    ObservationContext,
    ObservationItem,
    ObservationSourcePlugin,
    OwnerExperience,
    OwnerExperienceSource,
    is_desktop_observation,
)
from ...core.plugins import PluginMeta, PluginRegistry
from ...persona.memory.observations import ObservationLedger, assert_safe_observation_text, observation_policy
from .ai_feeds import AIFeedsPlugin
from .bilibili_sightings import BilibiliSightingsPlugin
from .business_calendar import BusinessCalendarPlugin
from .desktop_perception import DesktopPerceptionPlugin
from .fictional_life_adapter import FictionalLifePlugin
from .operator_drop import OperatorDropPlugin
from .system_evolution import SystemEvolutionPlugin


class ObservationPluginRegistry(PluginRegistry[ObservationSourcePlugin]):
    """L3 registry for pluggable observation collectors with fault-isolated collection."""

    def __init__(self, *, store: Any = None) -> None:
        super().__init__("observation", store=store)

    def calendar(self, now, timezone: str) -> list[dict[str, str]]:
        """Dates are opportunities only. No ledger entry or publishing side effect."""
        if not observation_policy(self.store).enabled:
            return []
        day = now.astimezone(ZoneInfo(timezone)).date().isoformat()

        def read(source: CalendarSource):
            values = [CalendarOpportunity.model_validate(v) for v in source.calendar(now, timezone)]
            for value in values:
                assert_safe_observation_text(value.title, field_name="title")
                if value.date != day or value.timezone != timezone:
                    raise ValueError("日历来源与业务日期不一致")
            return values

        result = {}
        for plugin in self.enabled_plugins():
            if "calendar" in plugin.meta.capabilities and isinstance(plugin, CalendarSource):
                outcome = self.run_isolated(plugin.meta.id, read, plugin, timeout_seconds=None)
                if outcome.ok:
                    for item in outcome.result:
                        result.setdefault(item.id, item.model_dump())
        return list(result.values())

    def owner_experiences(
        self, *, character_id: str, account_id: str, now: float | None = None,
    ) -> list[dict[str, Any]]:
        if not character_id or not observation_policy(self.store).enabled:
            return []
        ctx = ObservationContext(
            character_id=character_id, account_id=account_id, now_ts=time.time() if now is None else now,
        )

        def read(source: OwnerExperienceSource) -> list[OwnerExperience]:
            items = [OwnerExperience.model_validate(row) for row in source.owner_experiences(ctx)]
            for item in items:
                assert_safe_observation_text(item.source_id, field_name="source_id")
                assert_safe_observation_text(item.fact, field_name="fact")
            return [item for item in items if item.occurred_at <= ctx.now_ts]

        facts = []
        for plugin in self.enabled_plugins():
            if "owner_experiences" in plugin.meta.capabilities and isinstance(plugin, OwnerExperienceSource):
                outcome = self.run_isolated(plugin.meta.id, read, plugin, timeout_seconds=None)
                if outcome.ok:
                    facts.extend(outcome.result)
        facts.sort(key=lambda fact: (fact.occurred_at, fact.source_id), reverse=True)
        return [fact.model_dump() for fact in facts[:8]]

    def capture_capabilities(self, *, character_id: str, account_id: str) -> None:
        if not character_id or not observation_policy(self.store).enabled:
            return
        ctx = ObservationContext(character_id=character_id, account_id=account_id)
        for plugin in self.enabled_plugins():
            if "capture_capabilities" in plugin.meta.capabilities and isinstance(plugin, CapabilityObserver):
                self.run_isolated(plugin.meta.id, plugin.capture_capabilities, ctx, timeout_seconds=None)

    def ingest_desktop(
        self, event: DesktopObservationEvent, *, character_id: str, account_id: str,
    ) -> bool | None:
        plugin = self.get(DESKTOP_PERCEPTION)
        if not isinstance(plugin, DesktopPerceptionPlugin):
            raise RuntimeError("桌面观察插件未就绪")
        if not self.is_enabled(DESKTOP_PERCEPTION) or not observation_policy(self.store).enabled:
            raise PermissionError("桌面观察插件已停用")
        outcome = self.run_isolated(
            DESKTOP_PERCEPTION,
            plugin.ingest,
            event,
            character_id=character_id,
            account_id=account_id,
            timeout_seconds=None,
        )
        if not outcome.ok:
            self.record_health(DESKTOP_PERCEPTION, "degraded", reason="ingest_failed")
            raise RuntimeError("桌面观察记录写入失败")
        return outcome.result

    async def collect_plugin(
        self,
        plugin_id: str,
        ctx: ObservationContext,
        *,
        timeout_seconds: float | None = 20.0,
    ) -> list[ObservationItem]:
        """Collect observations from a single enabled plugin with timeout & exception isolation."""
        plugin = self.get(plugin_id)
        if plugin is None or not self.is_enabled(plugin_id):
            return []
        outcome = await self.arun_isolated(
            plugin_id,
            plugin.collect,
            ctx,
            timeout_seconds=timeout_seconds,
        )
        if not outcome.ok or not outcome.result:
            return []
        items = [ObservationItem.model_validate(item) for item in outcome.result]
        return [item for item in items if not is_desktop_observation(item)]

    async def collect_all(
        self,
        ctx: ObservationContext,
        *,
        ledger: ObservationLedger | None = None,
        timeout_seconds: float | None = 20.0,
        record: bool = True,
    ) -> dict[str, Any]:
        """Run all enabled observation plugins with per-plugin isolation and optional ledger recording."""
        collected: list[ObservationItem] = []
        recorded: list[dict[str, Any]] = []
        errors: dict[str, str] = {}

        for plugin in self.enabled_plugins():
            pid = plugin.meta.id
            outcome = await self.arun_isolated(
                pid,
                plugin.collect,
                ctx,
                timeout_seconds=timeout_seconds,
            )
            if not outcome.ok:
                errors[pid] = outcome.error or "collection_failed"
                continue
            plugin_items: list[ObservationItem] = []
            for raw in outcome.result or ():
                try:
                    item = raw if isinstance(raw, ObservationItem) else ObservationItem.model_validate(raw)
                except Exception as exc:
                    errors[pid] = f"ValidationError: {exc}"
                    continue
                if not is_desktop_observation(item):
                    plugin_items.append(item)
            collected.extend(plugin_items)
            if ledger is not None and record and plugin_items:
                for item in plugin_items:
                    try:
                        recorded.append(ledger.record(item))
                    except Exception as exc:
                        errors[pid] = f"RecordError: {exc}"

        return {
            "items": collected,
            "recorded": recorded,
            "errors": errors,
        }


def observe_capabilities(runtime: Any, *, watch_probe: bool = True) -> None:
    """Capture a settings change before its probe completes, then record only that probe's result."""
    hub = getattr(runtime, "plugins", None)
    registry = hub.get_registry("observation") if hub is not None else None
    if not isinstance(registry, ObservationPluginRegistry):
        return

    def scope() -> tuple[str, str]:
        account = getattr(runtime, "account", None)
        account_id = getattr(account, "display_account_id", lambda: "")()
        return str((getattr(runtime, "character", None) or {}).get("id") or ""), str(account_id or "")

    character_id, account_id = scope()
    registry.capture_capabilities(character_id=character_id, account_id=account_id)
    probe = getattr(runtime, "connection_probe", None)
    if not watch_probe or probe is None or probe.done():
        return
    provider = runtime.llm

    def on_result(done):
        if (done.cancelled() or done is not runtime.connection_probe or provider is not runtime.llm
                or scope() != (character_id, account_id)):
            return
        registry.capture_capabilities(character_id=character_id, account_id=account_id)

    probe.add_done_callback(on_result)


def register_builtin_observation_plugins(
    registry: PluginRegistry[ObservationSourcePlugin],
    *,
    ledger: ObservationLedger | None = None,
    store: Any = None,
    browsing_provider: Any = None,
    settings: Any = None,
    runtime_snapshot_provider: Callable[[], dict[str, Any]] | None = None,
    image_trials_provider: Callable[[], Any] | None = None,
    fetch_fn: Callable[[str], Any] | None = None,
    replace: bool = True,
) -> list[PluginMeta]:
    """Assemble and register the built-in observation source plugins into `registry`."""
    resolved_store = (
        store if store is not None else getattr(ledger, "store", getattr(registry, "store", None))
    )
    resolved_ledger = ledger
    if (
        resolved_ledger is None
        and resolved_store is not None
        and getattr(resolved_store, "db", None) is not None
    ):
        resolved_ledger = ObservationLedger(resolved_store)

    plugins: tuple[ObservationSourcePlugin, ...] = (
        SystemEvolutionPlugin(
            ledger=resolved_ledger,
            store=resolved_store,
            settings=settings,
            runtime_snapshot_provider=runtime_snapshot_provider,
            image_trials_provider=image_trials_provider,
        ),
        AIFeedsPlugin(
            ledger=resolved_ledger,
            store=resolved_store,
            fetch_fn=fetch_fn,
        ),
        BilibiliSightingsPlugin(
            ledger=resolved_ledger,
            store=resolved_store,
            browsing_provider=browsing_provider,
        ),
        OperatorDropPlugin(
            ledger=resolved_ledger,
            store=resolved_store,
        ),
        FictionalLifePlugin(
            ledger=resolved_ledger,
            store=resolved_store,
        ),
        DesktopPerceptionPlugin(resolved_ledger),
        BusinessCalendarPlugin(),
    )
    return [registry.register(plugin, replace=replace) for plugin in plugins]


__all__ = [
    "ObservationPluginRegistry",
    "observe_capabilities",
    "register_builtin_observation_plugins",
]
