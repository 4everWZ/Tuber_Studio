"""Observation plugin registry and built-in observation plugin assembly entrypoint."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from ...core.observations import (
    DESKTOP_PERCEPTION,
    DesktopObservationEvent,
    ObservationContext,
    ObservationItem,
    ObservationSourcePlugin,
    is_desktop_observation,
)
from ...core.plugins import PluginMeta, PluginRegistry
from ...persona.memory.observations import ObservationLedger, observation_policy
from .ai_feeds import AIFeedsPlugin
from .bilibili_sightings import BilibiliSightingsPlugin
from .desktop_perception import DesktopPerceptionPlugin
from .fictional_life_adapter import FictionalLifePlugin
from .operator_drop import OperatorDropPlugin
from .system_evolution import SystemEvolutionPlugin


class ObservationPluginRegistry(PluginRegistry[ObservationSourcePlugin]):
    """L3 registry for pluggable observation collectors with fault-isolated collection."""

    def __init__(self, *, store: Any = None) -> None:
        super().__init__("observation", store=store)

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


def register_builtin_observation_plugins(
    registry: PluginRegistry[ObservationSourcePlugin],
    *,
    ledger: ObservationLedger | None = None,
    store: Any = None,
    browsing_provider: Any = None,
    settings: Any = None,
    runtime_snapshot_provider: Callable[[], dict[str, Any]] | None = None,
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
    )
    return [registry.register(plugin, replace=replace) for plugin in plugins]


__all__ = [
    "ObservationPluginRegistry",
    "register_builtin_observation_plugins",
]
