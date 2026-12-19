"""Only Studio administrators can capture, replay or mutate the archive."""

from contextlib import contextmanager

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import FileResponse

from ...infra.media.creative_space import CleanupResult, SpaceCleanup, SpaceConflict, SpaceInsufficient
from ...live.replay.models import (
    CandidateDiscard,
    CaptureStart,
    CaptureStop,
    CaptureTicket,
    ClipCreate,
    Protection,
    ReplayStatus,
    ReplayUpdate,
    SegmentView,
)
from .control_sync import control_dependencies


@contextmanager
def _translate():
    try:
        yield
    except SpaceConflict as error:
        raise HTTPException(409, str(error)) from error
    except SpaceInsufficient as error:
        raise HTTPException(507, str(error)) from error
    except ValueError as error:
        raise HTTPException(422, str(error)) from error
    except FileNotFoundError as error:
        raise HTTPException(404, "素材不可用") from error


def register_replay_routes(app, runtime, require_admin):
    router = APIRouter(prefix="/api/v1/live/replays", tags=["replays"], dependencies=[Depends(require_admin)])

    @router.get("")
    async def status(response: Response) -> ReplayStatus:
        response.headers["Cache-Control"] = "no-store"
        with _translate():
            return runtime.replays.status()

    @router.get("/signal")
    async def signal(response: Response) -> dict:
        response.headers["Cache-Control"] = "no-store"
        return runtime.replays.signal()

    @router.put("/policy", dependencies=control_dependencies([], runtime, "system"))
    async def save_policy(body: ReplayUpdate) -> ReplayStatus:
        with _translate():
            return runtime.replays.configure(body)

    @router.post("/capture")
    async def capture(body: CaptureStart) -> CaptureTicket:
        with _translate():
            return runtime.replays.begin(body.session_id)

    @router.post("/segments")
    async def upload(
        request: Request, recording_id: str, sequence: int, start_ms: int, duration_ms: int
    ) -> SegmentView:
        with _translate():
            return await runtime.replays.ingest(
                recording_id,
                sequence,
                start_ms,
                duration_ms,
                request.stream(),
                int(request.headers.get("content-length", "0")),
            )

    @router.post("/finish")
    async def finish(body: CaptureStop) -> ReplayStatus:
        with _translate():
            return await runtime.replays.finish(body.recording_id, interrupted=body.interrupted)

    @router.post("/clips")
    async def save_clip(body: ClipCreate) -> ReplayStatus:
        with _translate():
            return await runtime.replays.save_clip(body)

    @router.post("/discard")
    async def discard(body: CandidateDiscard) -> ReplayStatus:
        with _translate():
            return runtime.replays.discard(body)

    @router.post("/protect")
    async def protect(body: Protection) -> ReplayStatus:
        with _translate():
            runtime.creative_space.protect(body.asset_id, body.protected, revision=body.revision)
            return runtime.replays.status()

    @router.post("/cleanup")
    async def cleanup(body: SpaceCleanup) -> CleanupResult:
        with _translate():
            return runtime.creative_space.cleanup(body)

    @router.get("/media/{asset_id}", response_class=FileResponse)
    async def media(asset_id: str):
        with _translate():
            return FileResponse(
                runtime.replays.media(asset_id),
                media_type="video/mp4",
                headers={"Cache-Control": "private, no-store"},
            )

    app.include_router(router)
