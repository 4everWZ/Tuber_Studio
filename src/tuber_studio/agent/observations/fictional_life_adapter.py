"""Default-OFF adapter wrapping FictionalLifeService snapshots with strict fictional=True isolation."""

from __future__ import annotations

import time
from typing import Any, Literal

from ...core.models import content_hash
from ...core.observations import ObservationContext, ObservationItem
from ...core.plugins import PluginHealth, PluginMeta
from ...persona.control_specs import fictional_life_enabled
from ...persona.memory.fictional_life import FictionalLifeService
from ...persona.memory.observations import ObservationLedger, observation_policy


class FictionalLifePlugin:
    """Default-disabled adapter projecting FictionalLifeService events as fictional_story items."""

    meta = PluginMeta(
        id="fictional_life",
        domain="observation",
        name="角色虚构日常（可选插件）",
        description="默认关闭；开启后将角色虚构日常以 fictional=True 严格隔离地投影到观察账本。",
        default_enabled=False,
        capabilities=["fictional_story"],
        origin="builtin",
    )

    def __init__(
        self,
        *,
        ledger: ObservationLedger | None = None,
        store: Any = None,
        service: FictionalLifeService | None = None,
    ) -> None:
        self._store = store if store is not None else getattr(ledger, "store", None)
        self._ledger = ledger
        self._service = service
        self._last_error: str | None = None

    def _resolve_service(self) -> FictionalLifeService | None:
        if self._service is not None:
            return self._service
        if self._store is not None and getattr(self._store, "db", None) is not None:
            self._service = FictionalLifeService(self._store)
        return self._service

    async def collect(self, ctx: ObservationContext) -> list[ObservationItem]:
        policy = observation_policy(self._store)
        if not policy.enabled or not fictional_life_enabled(self._store):
            return []
        if not ctx.character_id:
            return []
        service = self._resolve_service()
        if service is None:
            return []

        all_snap = service.snapshot(account_id=ctx.account_id, character_id=ctx.character_id, public=False)
        public_snap = service.snapshot(account_id=ctx.account_id, character_id=ctx.character_id, public=True)
        public_ids = {str(ev["id"]) for ev in (public_snap.get("events") or ()) if ev.get("id")}

        items: list[ObservationItem] = []
        for event in all_snap.get("events") or ():
            event_id = str(event.get("id") or "").strip()
            text = " ".join(str(event.get("text") or "").split())[:600]
            if not event_id or not text:
                continue
            scope: Literal["public", "owner"] = "public" if event_id in public_ids else "owner"
            observed_at = float(event.get("observed_at") or ctx.now_ts)
            dedup_key = f"fictional_story:{event_id}"
            items.append(
                ObservationItem(
                    id=f"fictional:{content_hash([ctx.character_id, ctx.account_id, event_id])[:24]}",
                    source_plugin_id=self.meta.id,
                    kind="fictional_story",
                    scope=scope,
                    fictional=True,
                    title=(text[:36] + "…") if len(text) > 36 else text,
                    plain_fact=text,
                    evidence={
                        "fictional_event_id": event_id,
                        "character_version": event.get("character_version"),
                        "fictional": True,
                    },
                    self_relevance=0.45,
                    novelty=0.60,
                    surface_policy="digest_only",
                    dedup_key=dedup_key,
                    occurred_at=observed_at,
                    observed_at=ctx.now_ts,
                    character_id=ctx.character_id,
                    account_id=ctx.account_id,
                    tags=["fictional_life"],
                )
            )
        self._last_error = None
        return items

    def health(self) -> PluginHealth:
        return PluginHealth(
            plugin_id=self.meta.id,
            domain="observation",
            enabled=bool(fictional_life_enabled(self._store)),
            status="degraded" if self._last_error else "ready",
            reason="collect_warning" if self._last_error else "",
            last_error=self._last_error,
            checked_at=time.time(),
        )
