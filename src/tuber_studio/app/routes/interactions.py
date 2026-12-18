"""Owner-only, read-only reasoning outcomes. No raw identifiers, drafts or messages."""

from fastapi import Depends

from ...core.interaction import InteractionRecord
from ...persona.interaction import Interaction


def register_interaction_routes(app, runtime, require_admin):
    @app.get("/api/v1/operations/interactions", dependencies=[Depends(require_admin)], tags=["social"])
    async def recent_interactions() -> list[InteractionRecord]:
        account = runtime.tasks.scope()[0]
        return Interaction(runtime.store).records(account, runtime.character["id"])
