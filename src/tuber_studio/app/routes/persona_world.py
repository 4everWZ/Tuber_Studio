"""Owner-only world projection and explicit per-recipient private memory grants."""

from base64 import b64encode
from functools import partial
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request, Response

from ...agent.owner_model import generate_owner_command
from ...infra.media.creative_space import budget
from ...persona.home.ledger import HomeConflict, item_for
from ...persona.home.models import (
    HomeAction,
    HomeExport,
    HomeExportResult,
    HomeItem,
    HomeReceipt,
    HomeScene,
    HomeTarget,
    HomeView,
    Purpose,
)
from ...persona.memory.sharing import SharingOptions, SharingRequest
from ...persona.world import WorldOverview
from ..errors import error_response
from ..contact_wiring import reconcile_private_calls
from .system import ERROR_RESPONSES


def register_home_routes(app, runtime, auth):
    @app.exception_handler(HomeConflict)
    async def conflict(_, error):
        return error_response(409, code="HOME_CONFLICT", message=str(error))

    def private(response: Response):
        response.headers["Cache-Control"] = "no-store"

    router = APIRouter(prefix="/api/v1/persona/home", tags=["persona"], responses=ERROR_RESPONSES,
                       dependencies=[Depends(private)])
    owner = [Depends(auth.require_admin)]

    @router.get("", dependencies=owner)
    async def home_room() -> HomeView:
        return runtime.home.view()

    @router.get("/items/{item_id}", dependencies=owner)
    async def home_item(item_id: str) -> HomeItem:
        try:
            return item_for(runtime.home.view(), item_id)
        except ValueError as exc:
            raise HTTPException(404, str(exc)) from exc

    @router.post("/actions", dependencies=owner)
    async def home_action(body: HomeAction, request: Request) -> HomeReceipt:
        authorized = auth.admin_guard(request)

        def verify():
            if not authorized():
                raise HTTPException(403, "号主授权已撤回")

        if body.kind == "consider":
            return await runtime.home.consider(
                runtime.character, partial(generate_owner_command, runtime), action=body, verify=verify,
            )
        return runtime.home.execute(body, verify=verify)

    @router.get("/scenes/{purpose}", dependencies=[Depends(auth.require_view)])
    async def home_scene(purpose: Purpose, request: Request) -> HomeScene:
        if purpose != "live":
            await auth.require_admin(request)
        return runtime.home.public_scene(runtime.character["id"], purpose)

    @router.post("/scenes/verify", dependencies=owner)
    async def verify_home_scene(body: HomeScene) -> HomeScene:
        return runtime.home.verify_scene(body)

    @router.get("/exports/{purpose}/targets", dependencies=owner)
    async def home_export_targets(purpose: Literal["dynamic", "video"]) -> list[HomeTarget]:
        service = app.state.dynamics if purpose == "dynamic" else runtime.remotion_skill
        return service.scene_targets()

    @router.post("/exports", dependencies=owner)
    async def export_home_scene(body: HomeExport, request: Request) -> HomeExportResult:
        authorized = auth.admin_guard(request)
        scope = runtime.home.token()
        service = app.state.dynamics if body.purpose == "dynamic" else runtime.remotion_skill

        def verify():
            if not authorized():
                raise HTTPException(403, "号主授权已撤回")
            if scope != runtime.home.token() or body.target and body.target not in service.scene_targets():
                raise HomeConflict("身份或目标已变化，请重新选择")

        png = await runtime.home.export(body, verify=verify)
        name = f"attic_{body.version[:24]}_{body.lens}.png"
        if not body.target:
            return HomeExportResult(version=body.version, filename=name, png_base64=b64encode(png).decode())
        if body.purpose == "dynamic":
            with budget(runtime, len(png), purpose="dynamic:scene"):
                service.add_scene(body.target, body.version, png)
        else:
            service.add_scene(body.target, body.version, png, name)
        return HomeExportResult(version=body.version, filename=name)

    app.include_router(router)


def register_world_routes(app, prefix, deps, runtime, error_responses):
    route = {"dependencies": deps, "responses": error_responses, "tags": ["persona"]}

    def scope():
        character = runtime.character
        return (character["id"], character["version"], character.get("_edit_identity"),
                str(runtime.account.display_account_id() or ""))

    @app.get(prefix + "/world-state", **route)
    async def get_persona_world(response: Response) -> WorldOverview:
        response.headers["Cache-Control"] = "no-store"
        return runtime.world_state.overview(runtime.character, scope()[-1])

    @app.get(prefix + "/memory-sharing", **route)
    async def get_memory_sharing(response: Response) -> SharingOptions:
        response.headers["Cache-Control"] = "no-store"
        return runtime.private_sharing.options(runtime.character, scope()[-1])

    @app.put(prefix + "/memory-sharing", **route)
    async def put_memory_sharing(body: SharingRequest, response: Response) -> SharingOptions:
        response.headers["Cache-Control"] = "no-store"
        before = scope()
        if not before[-1]:
            raise HTTPException(409, "请先核验运营账号")
        try:
            account_id = str(await runtime.account.account_id())
            if before != scope() or account_id != before[-1]:
                raise ValueError("核验期间账号或角色已切换，请刷新")
            updated = runtime.private_sharing.replace(runtime.character, account_id, body)
            reconcile_private_calls(runtime)
            return updated
        except ValueError as error:
            raise HTTPException(409, str(error)) from error
