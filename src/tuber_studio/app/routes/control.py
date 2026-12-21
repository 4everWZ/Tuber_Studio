"""Authenticated runtime control APIs independent of the operator conversation."""

from __future__ import annotations

from typing import Literal
from uuid import UUID

from fastapi import Depends, HTTPException, Query
from fastapi.responses import StreamingResponse
from pydantic import Field

from ...agent.control.engine import ControlConflictError
from ...agent.control.reasoning import control_specs as reasoning
from ...agent.control.service import ControlService
from ...core.control_plane import (
    ControlBatch,
    T2ApprovalConfirmRequest,
    T2ApprovalCreateRequest,
)
from ...core.models import StrictModel
from .system import ERROR_RESPONSES

__all__ = ["ControlConfirmRequest", "register_control_routes"]


class ControlConfirmRequest(StrictModel):
    """Payload for selecting operations from a bound control preview."""

    selected_op_ids: list[str] = Field(default_factory=list)
    scope_override: Literal["persistent", "session", "schedule"] | None = None


def _control_error(error):
    if isinstance(error, ControlConflictError):
        return HTTPException(
            409, {"code": error.code, "message": str(error), "details": {"conflicts": error.conflicts}},
        )
    if isinstance(error, LookupError):
        return HTTPException(404, str(error))
    if isinstance(error, PermissionError):
        return HTTPException(403, str(error))
    return HTTPException(400, str(error))


def register_control_routes(app, runtime, require_admin) -> None:
    controls = ControlService.for_runtime(runtime)
    prefix = "/api/v1/control"
    rk = {"dependencies": [Depends(require_admin)], "responses": ERROR_RESPONSES, "tags": ["control"]}

    @app.get(prefix + "/catalog", **rk)
    async def control_catalog():
        return controls.catalog()

    @app.get(prefix + "/reasoning", **rk)
    async def control_reasoning() -> reasoning.ReasoningStatus:
        return await reasoning.status(runtime)

    @app.patch(prefix + "/reasoning", **rk)
    async def update_reasoning(body: reasoning.ReasoningPatch) -> reasoning.ReasoningStatus:
        try:
            return await reasoning.update(controls, body)
        except (LookupError, PermissionError, ValueError) as error:
            raise _control_error(error) from None

    @app.get(prefix + "/events", **rk)
    async def control_events():
        return StreamingResponse(controls.updates.events(), media_type="text/event-stream",
                                 headers={"X-Accel-Buffering": "no", "Cache-Control": "no-store"})

    @app.get(prefix + "/overrides", **rk)
    async def control_overrides(domain: str | None = Query(default=None)):
        try:
            return controls.overrides(domain)
        except (KeyError, LookupError, ValueError) as error:
            raise HTTPException(404, str(error)) from None

    @app.delete(prefix + "/overrides/{domain}", **rk)
    async def clear_control_overrides(domain: str):
        try:
            return await controls.clear_overrides(domain)
        except (KeyError, LookupError, ValueError) as error:
            raise HTTPException(404, str(error)) from None

    @app.post(prefix + "/audit/{batch_id}/undo", **rk)
    async def undo_control_batch(batch_id: str):
        try:
            result = await controls.undo(batch_id)
        except (LookupError, ControlConflictError, ValueError) as error:
            raise _control_error(error) from None
        if result.status in {"conflict", "not_reversible", "already_undone"}:
            code = "CONTROL_UNDO_CONFLICT" if result.status == "conflict" else "CONTROL_UNDO_INVALID"
            raise HTTPException(409, {"code": code, "message": result.error or "无法撤销该控制批次",
                                     "details": {"conflicts": result.conflicts, "status": result.status}})
        return result.model_dump(mode="json")

    @app.get(prefix + "/approvals", **rk)
    async def list_control_approvals(limit: int = Query(default=30, ge=1, le=100)):
        approvals = [item.model_dump(mode="json") for item in controls.list_approvals(limit=limit)]
        dispatches_by_req: dict[str, list[dict]] = {}
        social = getattr(runtime, "social", None)
        if social is not None and callable(getattr(social, "list_approval_dispatches", None)):
            try:
                for dispatch in social.list_approval_dispatches(grant_kind="t1"):
                    dispatches_by_req.setdefault(dispatch.request_id, []).append(dispatch.model_dump(mode="json"))
            except ValueError:
                pass
        for item in approvals:
            item["external_dispatches"] = dispatches_by_req.get(item["request_id"], [])
        return {"approvals": approvals}

    @app.get(prefix + "/approvals/{request_id}", **rk)
    async def get_control_approval(request_id: UUID):
        try:
            summary = controls.approval_summary(str(request_id)).model_dump(mode="json")
        except (LookupError, PermissionError, ValueError) as error:
            raise _control_error(error) from None
        social = getattr(runtime, "social", None)
        dispatches = []
        if social is not None and callable(getattr(social, "list_approval_dispatches", None)):
            try:
                dispatches = [
                    item.model_dump(mode="json")
                    for item in social.list_approval_dispatches(request_id=str(request_id), grant_kind="t1")
                ]
            except ValueError:
                pass
        summary["external_dispatches"] = dispatches
        return summary

    @app.get(prefix + "/t2-approvals", **rk)
    async def list_t2_control_approvals(limit: int = Query(default=30, ge=1, le=100)):
        approvals = [item.model_dump(mode="json") for item in controls.t2.list(limit=limit)]
        dispatches_by_id: dict[str, list[dict]] = {}
        social = getattr(runtime, "social", None)
        if social is not None and callable(getattr(social, "list_approval_dispatches", None)):
            try:
                for dispatch in social.list_approval_dispatches(grant_kind="t2"):
                    dispatches_by_id.setdefault(dispatch.request_id, []).append(dispatch.model_dump(mode="json"))
            except ValueError:
                pass
        for item in approvals:
            item["external_dispatches"] = dispatches_by_id.get(item["approval_id"], [])
        return {
            "allowed_targets": controls.t2.allowed_specs(),
            "approvals": approvals,
        }

    @app.post(prefix + "/t2-approvals", **rk)
    async def create_t2_control_approval(body: T2ApprovalCreateRequest):
        try:
            summary = await controls.t2.stage(
                domain=body.domain,
                target=body.target,
                value=body.value,
                ttl_seconds=body.ttl_seconds,
                reason=body.reason,
                origin_source="studio_api",
                include_confirm_token=True,
            )
            return summary.model_dump(mode="json")
        except (LookupError, PermissionError, ValueError) as error:
            raise _control_error(error) from None

    @app.get(prefix + "/t2-approvals/{approval_id}", **rk)
    async def get_t2_control_approval(approval_id: str):
        try:
            summary = controls.t2.get(approval_id).model_dump(mode="json")
        except (LookupError, PermissionError, ValueError) as error:
            raise _control_error(error) from None
        social = getattr(runtime, "social", None)
        dispatches = []
        if social is not None and callable(getattr(social, "list_approval_dispatches", None)):
            try:
                dispatches = [
                    item.model_dump(mode="json")
                    for item in social.list_approval_dispatches(request_id=approval_id, grant_kind="t2")
                ]
            except ValueError:
                pass
        summary["external_dispatches"] = dispatches
        return summary

    @app.post(prefix + "/t2-approvals/{approval_id}/challenge", **rk)
    async def challenge_t2_control_approval(approval_id: str):
        try:
            return (await controls.t2.issue_studio_challenge(approval_id)).model_dump(mode="json")
        except (LookupError, PermissionError, ValueError) as error:
            raise _control_error(error) from None

    @app.post(prefix + "/t2-approvals/{approval_id}/confirm", **rk)
    async def confirm_t2_control_approval(approval_id: str, body: T2ApprovalConfirmRequest):
        try:
            summary = await controls.t2.confirm(
                approval_id,
                preview_version=body.preview_version,
                expected_value=body.expected_value,
                confirm_token=body.confirm_token,
            )
            return summary.model_dump(mode="json")
        except (LookupError, PermissionError, ValueError) as error:
            raise _control_error(error) from None

    @app.post(prefix + "/t2-approvals/{approval_id}/cancel", **rk)
    async def cancel_t2_control_approval(approval_id: str):
        try:
            return (await controls.t2.cancel(approval_id)).model_dump(mode="json")
        except (LookupError, PermissionError, ValueError) as error:
            raise _control_error(error) from None

    @app.post(prefix + "/previews/{request_id}", **rk)
    async def stage_control_preview(request_id: UUID, batch: ControlBatch):
        try:
            return await controls.stage(str(request_id), batch)
        except (LookupError, PermissionError, ValueError) as error:
            raise _control_error(error) from None

    @app.post(prefix + "/previews/{request_id}/confirm", **rk)
    async def confirm_control_preview(request_id: UUID, body: ControlConfirmRequest):
        try:
            return await controls.confirm(str(request_id), body.selected_op_ids, scope_override=body.scope_override)
        except (LookupError, PermissionError, ValueError) as error:
            raise _control_error(error) from None

    @app.post(prefix + "/previews/{request_id}/refresh", **rk)
    async def refresh_control_preview(request_id: UUID):
        try:
            return await controls.refresh(str(request_id))
        except (LookupError, PermissionError, ValueError) as error:
            raise _control_error(error) from None

    @app.post(prefix + "/previews/{request_id}/cancel", **rk)
    async def cancel_control_preview(request_id: UUID):
        try:
            return await controls.cancel(str(request_id))
        except (LookupError, PermissionError, ValueError) as error:
            raise _control_error(error) from None
