"""Authenticated Studio ingress for individually confirmed desktop observations."""

from typing import Any, Literal

from fastapi import Depends, HTTPException, Request

from ...agent.observations.registry import ObservationPluginRegistry
from ...core.models import StrictModel
from ...core.observations import DesktopObservationEvent, valid_desktop_scope
from .system import ERROR_RESPONSES


class DesktopObservationReceipt(StrictModel):
    ok: Literal[True]
    inserted: bool


def current_desktop_scope(runtime: Any, store: Any) -> tuple[str, str] | None:
    account = getattr(runtime, "account", None)
    display_account_id = getattr(account, "display_account_id", None)
    account_id = str(display_account_id() or "") if callable(display_account_id) else ""
    character_id = store.get("active_character")
    if not isinstance(character_id, str) or not valid_desktop_scope(character_id, account_id):
        return None
    try:
        character = store.managed_character(character_id)
    except ValueError:
        return None
    if character.get("id") == character_id:
        return character_id, account_id
    return None


def register_desktop_perception_route(app, runtime, store, require_admin) -> None:
    @app.post(
        "/api/v1/agent/observations/desktop",
        dependencies=[Depends(require_admin)],
        responses=ERROR_RESPONSES,
        tags=["agent"],
    )
    async def record_desktop_observation(body: DesktopObservationEvent, request: Request) -> DesktopObservationReceipt:
        if request.query_params:
            raise HTTPException(422, "桌面观察只接受请求体中的事件 ID 与状态")
        scope = current_desktop_scope(runtime, store)
        if scope is None:
            raise HTTPException(409, "桌面观察需要当前已核验的账号与角色")
        character_id, account_id = scope
        hub = getattr(runtime, "plugins", None)
        registry = hub.get_registry("observation") if hub is not None else None
        if not isinstance(registry, ObservationPluginRegistry):
            raise HTTPException(503, "桌面观察插件未就绪")
        try:
            inserted = registry.ingest_desktop(body, character_id=character_id, account_id=account_id)
        except PermissionError as exc:
            raise HTTPException(403, str(exc)) from None
        except RuntimeError as exc:
            raise HTTPException(503, str(exc)) from None
        if inserted is None:
            raise HTTPException(409, "此桌面观察事件已用于另一条记录")
        return DesktopObservationReceipt(ok=True, inserted=inserted)
