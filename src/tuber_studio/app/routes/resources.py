"""Admin-only routes for domain-declared resource designs and signed-off revisions."""

from functools import partial

from fastapi import APIRouter, Depends, HTTPException, Request, Response

from ...agent.control.resources import ResourceConflict
from ...agent.owner_model import generate_owner_command
from ...core.resource_plugins import (
    ResourceCapability,
    ResourceDesign,
    ResourceFeedback,
    ResourceProposal,
    ResourceState,
    ResourceUndo,
)
from ..errors import error_response
from .system import ERROR_RESPONSES


def register_resource_routes(app, runtime, auth):
    @app.exception_handler(ResourceConflict)
    async def resource_conflict(_, error):
        return error_response(409, code="RESOURCE_CONFLICT", message=str(error))

    def private(response: Response):
        response.headers["Cache-Control"] = "no-store"

    router = APIRouter(
        prefix="/api/v1/control/resources",
        dependencies=[Depends(auth.require_admin), Depends(private)],
        responses=ERROR_RESPONSES,
        tags=["control"],
    )

    def authority(request):
        current = auth.admin_guard(request)

        def verify():
            if not current():
                raise HTTPException(403, "号主授权已撤回")

        return verify

    @router.get("")
    async def resource_catalog() -> list[ResourceCapability]:
        return runtime.resources.catalog()

    @router.get("/proposals/{proposal_id}/detail")
    async def resource_proposal(proposal_id: str) -> ResourceProposal:
        return runtime.resources.get(proposal_id)

    @router.post("/proposals/{proposal_id}/confirm")
    async def confirm_resource(proposal_id: str, request: Request) -> ResourceProposal:
        return await runtime.resources.confirm(proposal_id, verify=authority(request))

    @router.post("/proposals/{proposal_id}/cancel")
    async def cancel_resource(proposal_id: str, request: Request) -> ResourceProposal:
        return runtime.resources.cancel(proposal_id, verify=authority(request))

    @router.post("/proposals/{proposal_id}/feedback")
    async def resource_feedback(proposal_id: str, body: ResourceFeedback, request: Request) -> ResourceProposal:
        return runtime.resources.feedback(proposal_id, body.text, verify=authority(request))

    @router.get("/{plugin_id}/{resource_id}")
    async def resource_state(plugin_id: str, resource_id: str) -> ResourceState:
        return runtime.resources.state(plugin_id, resource_id)

    @router.post("/{plugin_id}/{resource_id}/design")
    async def design_resource(
        plugin_id: str, resource_id: str, body: ResourceDesign, request: Request
    ) -> ResourceProposal:
        return await runtime.resources.design(
            plugin_id, resource_id, body, verify=authority(request),
            model=partial(generate_owner_command, runtime), origin="workbench",
        )

    @router.post("/{plugin_id}/{resource_id}/undo")
    async def undo_resource(
        plugin_id: str, resource_id: str, body: ResourceUndo, request: Request
    ) -> ResourceProposal:
        return runtime.resources.undo(
            plugin_id, resource_id, body, verify=authority(request), origin="workbench"
        )

    app.include_router(router)
