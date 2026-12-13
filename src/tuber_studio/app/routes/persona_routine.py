"""Daily routine L4 REST endpoints (`/api/v1/persona/daily-routine*`)."""

from __future__ import annotations

from ...operations.facade import business_timezone
from ...persona.control_specs import daily_routine_enabled
from ...persona.memory.daily import DailyRoutineService


def register_persona_routine_routes(app, prefix: str, deps, runtime, store, settings, error_responses) -> None:
    """Register daily routine inspection and regeneration endpoints on the persona router."""

    def _daily_routine_service() -> DailyRoutineService:
        svc = getattr(runtime, "daily_routine", None)
        return svc if svc is not None else DailyRoutineService(store)

    def _daily_routine_view(character_id: str | None = None) -> dict:
        char = store.managed_character(character_id) if character_id else runtime.character
        tz_name = business_timezone(getattr(runtime, "browsing", None))
        enabled = daily_routine_enabled(store)
        info = _daily_routine_service().current_period_info(
            char["id"],
            tz_name=tz_name,
            character=char,
        )
        return info | {"enabled": enabled}

    @app.get(prefix + "/daily-routine", dependencies=deps, responses=error_responses, tags=["persona"])
    async def get_daily_routine(character_id: str | None = None):
        return _daily_routine_view(character_id)

    @app.post(prefix + "/daily-routine/regenerate", dependencies=deps, responses=error_responses, tags=["persona"])
    async def regenerate_daily_routine(character_id: str | None = None):
        char = store.managed_character(character_id) if character_id else runtime.character
        tz_name = business_timezone(getattr(runtime, "browsing", None))
        enabled = daily_routine_enabled(store)
        svc = _daily_routine_service()
        has_key = bool(callable(getattr(settings, "provider_key", None)) and settings.provider_key("omni"))
        llm = getattr(runtime, "operation_llm", None) or getattr(runtime, "llm", None) if has_key else None
        await svc.ensure_today(char["id"], tz_name=tz_name, character=char, llm=llm, force=True)
        return svc.current_period_info(char["id"], tz_name=tz_name, character=char) | {"enabled": enabled}
