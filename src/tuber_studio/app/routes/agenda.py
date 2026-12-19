"""Administrator agenda endpoints. All state changes go through the same scheduler."""

from fastapi import Depends, HTTPException, Response

from ...agent.agenda.models import AgendaConflict, AgendaSkip, AgendaStatus, AgendaUpdate
from .control_sync import control_dependencies


def register_agenda_routes(app, runtime, require_admin):
    route = "/api/v1/operations/automation/agenda"
    kwargs = {"dependencies": [Depends(require_admin)], "tags": ["operations"]}

    async def mutate(body, response):
        response.headers["Cache-Control"] = "no-store"
        try:
            return await runtime.agenda.apply(body)
        except AgendaConflict as error:
            raise HTTPException(409, str(error)) from error
        except ValueError as error:
            raise HTTPException(422, str(error)) from error

    @app.get(route, **kwargs)
    async def get_agenda(response: Response) -> AgendaStatus:
        response.headers["Cache-Control"] = "no-store"
        return runtime.agenda.status()

    @app.put(route, **(kwargs | {"dependencies": control_dependencies(kwargs["dependencies"], runtime, "system", "operations", "live")}))
    async def update_agenda(body: AgendaUpdate, response: Response) -> AgendaStatus:
        return await mutate(body, response)

    @app.post(route + "/skip", **(kwargs | {"dependencies": control_dependencies(kwargs["dependencies"], runtime, "system", "operations", "live")}))
    async def skip_agenda_occurrence(body: AgendaSkip, response: Response) -> AgendaStatus:
        return await mutate(body, response)
