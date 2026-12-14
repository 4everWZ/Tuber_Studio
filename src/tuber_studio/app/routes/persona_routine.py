"""Always-on activity state L4 REST endpoint (`/api/v1/persona/activity-state`)."""

from __future__ import annotations

from typing import Literal

from ...operations.facade import business_timezone
from ...persona.control_specs import always_on_activity_enabled, memory_dreaming_enabled
from ...persona.memory.activity_state import AlwaysOnActivityService


def register_persona_routine_routes(app, prefix: str, deps, runtime, store, settings, error_responses) -> None:
    """Register real always-on activity state inspection endpoint on the persona router."""
    del settings

    def _activity_service() -> AlwaysOnActivityService:
        svc = getattr(runtime, "activity_state", None)
        return svc if svc is not None else AlwaysOnActivityService(store)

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
        }
