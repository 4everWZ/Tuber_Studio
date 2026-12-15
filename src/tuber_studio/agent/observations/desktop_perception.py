"""Push-only observation source for explicitly confirmed desktop state."""

import time

from ...core.observations import (
    DESKTOP_OBSERVATION_TITLE,
    DESKTOP_PERCEPTION,
    DesktopObservationEvent,
    ObservationContext,
    ObservationItem,
)
from ...core.plugins import PluginHealth, PluginMeta
from ...persona.memory.observations import ObservationLedger


class DesktopPerceptionPlugin:
    meta = PluginMeta(
        id=DESKTOP_PERCEPTION,
        domain="observation",
        name="桌面状态",
        description="仅记录号主在 Studio 窗口逐次确认的桌面状态。",
        default_enabled=True,
        capabilities=["desktop_perception"],
        origin="builtin",
    )

    def __init__(self, ledger: ObservationLedger | None) -> None:
        self._ledger = ledger

    async def collect(self, ctx: ObservationContext) -> list[ObservationItem]:
        return []

    def ingest(self, event: DesktopObservationEvent, *, character_id: str, account_id: str) -> bool | None:
        if self._ledger is None:
            raise RuntimeError("桌面观察存储未就绪")
        now = time.time()
        item = ObservationItem(
            id=event.record_id,
            kind=DESKTOP_PERCEPTION,
            source_plugin_id=self.meta.id,
            scope="owner",
            title=DESKTOP_OBSERVATION_TITLE,
            plain_fact=event.state,
            evidence=event.model_dump(mode="json"),
            self_relevance=0,
            novelty=0,
            surface_policy="silent_store",
            dedup_key=event.record_id,
            occurred_at=now,
            observed_at=now,
            character_id=character_id,
            account_id=account_id,
        )
        return self._ledger.record_desktop(item)

    def health(self) -> PluginHealth:
        return PluginHealth(
            plugin_id=self.meta.id,
            domain="observation",
            enabled=True,
            status="ready" if self._ledger is not None else "degraded",
        )
