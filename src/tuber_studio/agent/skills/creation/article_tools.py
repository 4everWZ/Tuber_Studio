"""Owner's creative workspace. No grant, upload or submit operation is exposed as a task tool."""

from typing import Literal

from pydantic import Field

from ....core.articles import Article
from ....core.models import StrictModel
from .articles import EditArticle, StartArticle


class WorkspaceRequest(StrictModel):
    action: Literal["ideas", "read", "write", "edit", "review"]
    identity: str = Field(default="", max_length=160)
    revision: int = Field(default=0, ge=0)
    body: Article | None = None


def register_article_tools(tasks, service):
    async def run(request, args):
        if request.scope != tasks.scope():
            raise ValueError("委派范围已变化")
        if args.action == "ideas":
            return {
                "topics": [t.model_dump() for t in service.creation.opportunities(unused=True)],
                "articles": service.shelf()["articles"],
            }
        if args.action == "write":
            return await service.start(
                StartArticle(source_id=args.identity), active=lambda: request.scope == tasks.scope()
            )
        if args.action == "edit":
            if not args.body:
                raise ValueError("请提供修订内容")
            return service.edit(args.identity, EditArticle(revision=args.revision, body=args.body))
        if args.action == "review":
            return await service.review(args.identity, args.revision)
        return service.detail(args.identity, args.revision or None)

    tasks.register(
        "article_workspace",
        tasks.Tool(
            "长图文工作台。ideas 读公开选题和稿件，write 以选题编号起稿。read、edit、review 用文章编号与修订号。"
            "仅在号主明确要求时写入。不投稿。",
            WorkspaceRequest,
            run,
            own_deadline=True,
            responses_only=True,
            accepts_goal=lambda goal, args: (
                args.action in {"read", "ideas"}
                or any(phrase in goal for phrase in ("专栏", "长图文", "文章", "图文稿"))
            ),
        ),
    )
