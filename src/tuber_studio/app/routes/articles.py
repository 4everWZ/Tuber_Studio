"""Thin owner workbench adapter. No client-supplied account, authorization or receipts."""

from fastapi import APIRouter, Query, Response

from ...agent.skills.creation.articles import ArticlePolicy, EditArticle, Revision, StartArticle
from .control_sync import control_dependencies


def register_articles(app, runtime, deps):
    router = APIRouter(prefix="/api/v1/operations/articles", dependencies=deps, tags=["operations"])
    service = runtime.articles

    @router.get("")
    async def shelf():
        return service.shelf()

    @router.put("/policy", dependencies=control_dependencies([], runtime, "system"))
    async def configure(body: ArticlePolicy):
        return service.configure(body)

    @router.post("")
    async def start(body: StartArticle):
        return await service.start(body)

    @router.get("/{key}")
    async def read(key: str, revision: int | None = Query(default=None, gt=0)):
        return service.detail(key, revision)

    @router.put("/{key}")
    async def edit(key: str, body: EditArticle):
        return service.edit(key, body)

    @router.post("/{key}/review")
    async def review(key: str, body: Revision):
        return await service.review(key, body.revision)

    @router.post("/{key}/illustrate")
    async def illustrate(key: str, body: Revision, index: int = Query(ge=0)):
        return service.illustrate(key, body.revision, index)

    @router.get("/{key}/images/{identity}")
    async def preview(key: str, identity: str):
        return Response(
            content=service.image(key, identity),
            media_type="image/png",
            headers={"Cache-Control": "private, no-store"},
        )

    @router.post("/{key}/submit")
    async def submit(key: str, body: Revision):
        return await service.submit(key, body.revision)

    @router.post("/{key}/reconcile")
    async def reconcile(key: str):
        return await service.reconcile(key)

    app.include_router(router)
