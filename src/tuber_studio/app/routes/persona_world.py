"""Owner-only world projection and explicit per-recipient private memory grants."""

from fastapi import HTTPException, Response

from ...persona.memory.sharing import SharingOptions, SharingRequest
from ...persona.world import WorldOverview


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
            return runtime.private_sharing.replace(runtime.character, account_id, body)
        except ValueError as error:
            raise HTTPException(409, str(error)) from error
