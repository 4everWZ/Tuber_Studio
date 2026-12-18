"""Administrator-only coordination of existing video and archive domain services."""

from contextlib import contextmanager
from typing import Literal

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse

from ...agent.skills.creation.models import Brief, EvolutionView, SelectTopic, TopicShelf, TrialRequest, Vote
from ...agent.skills.remotion_patches import HighlightPlanArgs
from ...agent.skills.remotion_review import VideoCutReviewArgs


@contextmanager
def _checked():
    try:
        yield
    except ValueError as error:
        raise HTTPException(409, str(error)) from error
    except FileNotFoundError as error:
        raise HTTPException(404, "素材已失效") from error


def register_video_evolution_routes(app, runtime, prefix, deps, present):
    router = APIRouter(prefix=prefix, tags=["operations"], dependencies=deps)
    creation = runtime.video_evolution

    @router.post("/opportunities")
    async def add_brief(body: Brief) -> TopicShelf:
        with _checked():
            creation.add_brief(body)
            return {"opportunities": creation.opportunities()}

    @router.delete("/opportunities/{key}")
    async def withdraw(key: str) -> TopicShelf:
        with _checked():
            creation.withdraw(key)
            return {"opportunities": creation.opportunities()}

    @router.post("/select-topic")
    async def select(body: SelectTopic):
        with _checked():
            result = await creation.select(body.id)
            return {"job": present(creation.owned(result["job_id"]))}

    @router.post("/from-highlight")
    async def adapt(body: HighlightPlanArgs):
        with _checked():
            result = creation.skill.plan_from_highlight(body.clip_id, body.title, body.ranges)
            return {"job": present(creation.owned(result["job_id"]))}

    @router.post("/{job_id}/review")
    async def review(job_id: str, body: VideoCutReviewArgs):
        with _checked():
            creation.owned(job_id)
            creation.skill.review_cut(job_id, body)
            return {"job": present(creation.owned(job_id))}

    @router.get("/{job_id}/evolution")
    async def evolution(job_id: str) -> EvolutionView:
        with _checked():
            return creation.state(job_id)

    @router.post("/{job_id}/feedback/refresh")
    async def refresh(job_id: str) -> EvolutionView:
        with _checked():
            return await creation.refresh(job_id)

    @router.post("/{job_id}/experiments")
    async def experiment(job_id: str, body: TrialRequest):
        with _checked():
            return {"job": present(creation.start_trial(job_id, body))}

    @router.get("/{job_id}/experiments/{key}/play/{side}", response_class=FileResponse)
    async def preview(job_id: str, key: str, side: Literal["a", "b"]):
        with _checked():
            _, pair = creation.comparison(job_id, key)
            path, mime = creation.skill.resolve_job_media(pair[0 if side == "a" else 1]["id"], "video")
            return FileResponse(path, media_type=mime, headers={"Cache-Control": "private, no-store"})

    @router.post("/{job_id}/experiments/{key}/vote")
    async def vote(job_id: str, key: str, body: Vote) -> EvolutionView:
        with _checked():
            return creation.vote(job_id, key, body)

    app.include_router(router)
