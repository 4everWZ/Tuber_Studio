"""Always-on activity state and memory dreaming L4 REST endpoints (`/api/v1/persona/*`)."""

from __future__ import annotations

from typing import Literal

from fastapi import Body, HTTPException, Query
from pydantic import Field, StrictBool

from ...core.control_plane import ControlOp
from ...core.models import StrictModel
from ...operations.facade import business_timezone
from ...persona.control_specs import (
    PersonaControlProvider,
    always_on_activity_enabled,
    fictional_life_enabled,
    memory_dreaming_enabled,
)
from ...persona.memory.activity_state import AlwaysOnActivityService
from ...persona.memory.dreaming import MemoryDreamingService
from .control_sync import control_dependencies
from .persona_world import register_world_routes


class ActivityStateSettingsUpdate(StrictModel):
    """T0 toggle payload for always-on activity injection and background memory dreaming."""

    always_on_activity_enabled: StrictBool | None = None
    memory_dreaming_enabled: StrictBool | None = None
    fictional_life_enabled: StrictBool | None = None


class MemoryDreamingRunRequest(StrictModel):
    """Manual trigger body for running one MemoryDreamingService consolidation pass."""

    scope: Literal["owner", "public"] = "owner"
    character_id: str | None = Field(default=None, max_length=100)
    account_id: str | None = Field(default=None, max_length=100)
    max_tokens: int = Field(default=1024, ge=128, le=4096)


def register_persona_routine_routes(app, prefix: str, deps, runtime, store, settings, error_responses) -> None:
    """Register activity-state and memory-dreaming endpoints on the persona router."""
    del settings
    register_world_routes(app, prefix, deps, runtime, error_responses)

    def _activity_service() -> AlwaysOnActivityService:
        svc = getattr(runtime, "activity_state", None)
        return svc if svc is not None else AlwaysOnActivityService(store)

    def _dreaming_service() -> MemoryDreamingService:
        svc = getattr(runtime, "memory_dreaming", None)
        if svc is not None:
            return svc
        return MemoryDreamingService(
            store,
            unified=getattr(runtime, "unified_memory", None),
            fts_index=getattr(runtime, "episodic_fts", None),
        )

    @app.get(prefix + "/activity-state", dependencies=deps, responses=error_responses, tags=["persona"])
    async def get_activity_state(
        character_id: str | None = None,
        scope: Literal["owner", "public"] = "public",
        account_id: str | None = None,
    ):
        char = store.managed_character(character_id) if character_id else runtime.character
        tz_name = business_timezone(getattr(runtime, "browsing", None))
        resolved_account = (
            account_id
            if account_id is not None
            else str(getattr(getattr(runtime, "account", None), "display_account_id", lambda: "")() or "")
        )
        snap = _activity_service().snapshot(
            char["id"],
            scope=scope,
            account_id=resolved_account,
            tz_name=tz_name,
        )
        return snap | {
            "enabled": always_on_activity_enabled(store),
            "memory_dreaming_enabled": memory_dreaming_enabled(store),
            "fictional_life_enabled": fictional_life_enabled(store),
        }

    @app.put(prefix + "/activity-state/settings", dependencies=control_dependencies(deps, runtime, "persona"), responses=error_responses, tags=["persona"])
    async def update_activity_state_settings(body: ActivityStateSettingsUpdate):
        provider = PersonaControlProvider()
        for target, val in (
            ("always_on_activity_enabled", body.always_on_activity_enabled),
            ("memory_dreaming_enabled", body.memory_dreaming_enabled),
            ("fictional_life_enabled", body.fictional_life_enabled),
        ):
            if val is not None:
                await provider.apply_op(
                    runtime,
                    ControlOp(domain="persona", target=target, value=val),
                    scope="persistent",
                )
        return {
            "always_on_activity_enabled": always_on_activity_enabled(store),
            "memory_dreaming_enabled": memory_dreaming_enabled(store),
            "fictional_life_enabled": fictional_life_enabled(store),
        }

    @app.get(prefix + "/memory-dreaming", dependencies=deps, responses=error_responses, tags=["persona"])
    async def get_memory_dreaming(
        scope: Literal["owner", "public"] | None = None,
        character_id: str | None = None,
        limit: int = Query(default=10, ge=1, le=50),
    ):
        char_id = (
            store.managed_character(character_id)["id"]
            if character_id
            else str(runtime.character["id"])
        )
        return _dreaming_service().status(scope=scope, character_id=char_id, limit=limit)

    @app.post(prefix + "/memory-dreaming/run", dependencies=deps, responses=error_responses, tags=["persona"])
    async def run_memory_dreaming(
        body: MemoryDreamingRunRequest = Body(default_factory=MemoryDreamingRunRequest),
    ):
        char_id = (
            store.managed_character(body.character_id)["id"]
            if body.character_id
            else str(runtime.character["id"])
        )
        resolved_account = (
            body.account_id
            if body.account_id is not None
            else str(getattr(getattr(runtime, "account", None), "display_account_id", lambda: "")() or "")
        )
        llm = getattr(runtime, "operation_llm", None) or getattr(runtime, "llm", None)
        try:
            return await _dreaming_service().run_once(
                scope=body.scope,
                character_id=char_id,
                account_id=resolved_account,
                llm=llm,
                max_tokens=body.max_tokens,
            )
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from None
