"""L4 Control Plane routes (`/api/v1/control/*` and `/api/v1/agent/chat/turns/{request_id}/control-confirm`)."""

from __future__ import annotations

import inspect
from typing import Literal
from uuid import UUID

from fastapi import Depends, HTTPException, Query
from pydantic import Field

from ...core.models import StrictModel
from .system import ERROR_RESPONSES

__all__ = ["ControlConfirmRequest", "register_control_routes"]


class ControlConfirmRequest(StrictModel):
    """Payload for confirming a T1 control plan preview on an operator chat turn."""

    selected_op_ids: list[str] = Field(default_factory=list)
    scope_override: Literal["persistent", "session", "schedule"] | None = None


def register_control_routes(app, runtime, operator_chat, require_admin) -> None:
    """Register unified `/api/v1/control/*` and turn confirmation routes."""
    deps = [Depends(require_admin)]
    prefix = "/api/v1/control"

    async def _refresh_live_overlay() -> None:
        live = getattr(runtime, "live", None)
        send_overlay = getattr(live, "send_overlay", None)
        if callable(send_overlay):
            maybe = send_overlay({"type": "scene"})
            if inspect.isawaitable(maybe):
                await maybe

    @app.get(prefix + "/catalog", dependencies=deps, responses=ERROR_RESPONSES, tags=["control"])
    async def control_catalog():
        return operator_chat.control_catalog()

    @app.get(prefix + "/overrides", dependencies=deps, responses=ERROR_RESPONSES, tags=["control"])
    async def control_overrides(domain: str | None = Query(default=None)):
        try:
            return operator_chat.control_overrides(domain)
        except (KeyError, LookupError, ValueError) as exc:
            raise HTTPException(404, str(exc)) from exc

    @app.delete(prefix + "/overrides/{domain}", dependencies=deps, responses=ERROR_RESPONSES, tags=["control"])
    async def clear_control_overrides(domain: str):
        try:
            result = operator_chat.clear_control_overrides(domain)
            if inspect.isawaitable(result):
                result = await result
        except (KeyError, LookupError, ValueError) as exc:
            raise HTTPException(404, str(exc)) from exc
        if domain == "live":
            await _refresh_live_overlay()
        return result

    @app.post(prefix + "/audit/{batch_id}/undo", dependencies=deps, responses=ERROR_RESPONSES, tags=["control"])
    async def undo_control_batch(batch_id: str):
        try:
            result = operator_chat.undo_control_batch(batch_id)
            if inspect.isawaitable(result):
                result = await result
        except (KeyError, LookupError) as exc:
            raise HTTPException(404, str(exc)) from exc
        if isinstance(result, dict) and result.get("status") in {"conflict", "not_reversible", "already_undone"}:
            status = result["status"]
            code = "CONTROL_UNDO_CONFLICT" if status == "conflict" else "CONTROL_UNDO_INVALID"
            raise HTTPException(
                409,
                {
                    "code": code,
                    "message": str(result.get("error") or "无法撤销该控制批次"),
                    "details": {"conflicts": result.get("conflicts") or [], "status": status},
                },
            )
        await _refresh_live_overlay()
        return result

    @app.post(
        "/api/v1/agent/chat/turns/{request_id}/control-confirm",
        dependencies=deps,
        responses=ERROR_RESPONSES,
        tags=["agent"],
    )
    async def confirm_control_batch(request_id: UUID, data: ControlConfirmRequest):
        try:
            result = operator_chat.confirm_control_batch(
                str(request_id),
                data.selected_op_ids,
                scope_override=data.scope_override,
            )
            if inspect.isawaitable(result):
                result = await result
            return result
        except (KeyError, LookupError) as exc:
            raise HTTPException(404, str(exc)) from exc
