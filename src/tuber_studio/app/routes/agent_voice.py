"""Private Realtime routes, incoming call lifecycle, media state sync, and task card delegation."""

import asyncio
import json
from secrets import token_urlsafe
from uuid import UUID

from fastapi import Body, Depends, HTTPException, Request
from fastapi.responses import FileResponse, Response, StreamingResponse

from ...agent.voice import avatar as voice_avatar
from ...agent.voice import private_call as voice_private_call
from ...agent.voice import work as voice_work
from ...agent.voice.calls import (
    CallActionReason,
    CallInitiationOutcome,
    MatterCompletion,
    MediaStateUpdate,
    PrivateCallManager,
)
from ...agent.voice.guard import MAX_ACTIVE_CALL_GUARDS, CallGuard, CallUse, check_call_use
from ...agent.voice.playback import PlaybackReceipt, PlaybackSessions, confirm_playback
from ...agent.voice.policy import CallInitiationRequest, PrivateCallPolicy
from ...persona.memory.daily import MemoryChanged
from .system import ERROR_RESPONSES


def register_voice_routes(app, runtime, require_admin, guards, *, handoff=None):
    call_manager = getattr(runtime, "private_call", None)
    if call_manager is None:
        call_manager = PrivateCallManager(runtime)
        runtime.private_call = call_manager

    def _wake_guards():
        for guard in list(guards.values()):
            guard.wake.set()

    call_manager.bind_invalidation_hook(_wake_guards)
    runtime.private_call_active = lambda: (
        any(guard.active for guard in guards.values()) or call_manager.has_active_or_ringing()
    )

    deps = [Depends(require_admin)]
    playback = PlaybackSessions()
    call_prefix = "/api/v1/agent/private-call"

    @app.get(call_prefix + "/avatars", dependencies=deps, responses=ERROR_RESPONSES, tags=["agent"])
    async def private_call_avatars():
        return voice_avatar.avatar_profiles()

    @app.get(call_prefix, dependencies=deps, responses=ERROR_RESPONSES, tags=["agent"])
    async def call_availability():
        return voice_private_call.call_availability(runtime)

    @app.get(call_prefix + "/state", dependencies=deps, responses=ERROR_RESPONSES, tags=["agent"])
    async def call_state():
        return call_manager.current_snapshot()

    @app.get(call_prefix + "/events", dependencies=deps, responses=ERROR_RESPONSES, tags=["agent"])
    async def call_events():
        return StreamingResponse(
            call_manager.events(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
        )

    @app.get(call_prefix + "/policy", dependencies=deps, responses=ERROR_RESPONSES, tags=["agent"])
    async def get_call_policy():
        return {
            "policy": call_manager.policy().model_dump(),
            "auth_version": call_manager.current_snapshot()["auth_version"],
        }

    @app.put(call_prefix + "/policy", dependencies=deps, responses=ERROR_RESPONSES, tags=["agent"])
    async def update_call_policy(policy: PrivateCallPolicy):
        try:
            return call_manager.update_policy(policy)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    @app.post(
        call_prefix + "/incoming",
        dependencies=deps,
        response_model=CallInitiationOutcome,
        responses=ERROR_RESPONSES,
        tags=["agent"],
    )
    async def initiate_incoming_call(request_body: CallInitiationRequest):
        return call_manager.initiate_incoming(request_body)

    @app.post(call_prefix + "/calls", dependencies=deps, responses=ERROR_RESPONSES, tags=["agent"])
    async def register_outgoing_call(
        options: voice_private_call.CallOptions = Body(default_factory=voice_private_call.CallOptions),
    ):
        return call_manager.register_outgoing(topic=options.topic, temporary=options.temporary)

    @app.get(call_prefix + "/calls/{call_id}", dependencies=deps, responses=ERROR_RESPONSES, tags=["agent"])
    async def get_call_record(call_id: str):
        return call_manager.get_call(call_id)

    @app.post(call_prefix + "/calls/{call_id}/answer", dependencies=deps, responses=ERROR_RESPONSES, tags=["agent"])
    async def answer_incoming_call(call_id: str):
        return call_manager.answer_call(call_id)

    @app.post(call_prefix + "/calls/{call_id}/reject", dependencies=deps, responses=ERROR_RESPONSES, tags=["agent"])
    async def reject_incoming_call(
        call_id: str,
        body: CallActionReason = Body(default_factory=CallActionReason),
    ):
        return call_manager.reject_call(call_id, reason=body.reason or "owner_rejected")

    @app.post(call_prefix + "/calls/{call_id}/end", dependencies=deps, responses=ERROR_RESPONSES, tags=["agent"])
    async def end_private_call(
        call_id: str,
        body: CallActionReason = Body(default_factory=CallActionReason),
    ):
        return call_manager.end_call(call_id, reason=body.reason or "owner_hangup")

    @app.post(call_prefix + "/calls/{call_id}/media", dependencies=deps, responses=ERROR_RESPONSES, tags=["agent"])
    async def update_call_media_state(call_id: str, body: MediaStateUpdate):
        return call_manager.update_media_state(call_id, body)

    @app.post(call_prefix + "/calls/{call_id}/matter", dependencies=deps, responses=ERROR_RESPONSES, tags=["agent"])
    async def complete_call_matter(call_id: str, body: MatterCompletion):
        return call_manager.complete_matter(call_id, outcome=body.outcome)

    @app.get(
        call_prefix + "/recordings/{character}/{profile}.mp4",
        dependencies=deps,
        responses=ERROR_RESPONSES,
        tags=["agent"],
    )
    async def call_recording(character: str, profile: str):
        path = voice_private_call.call_recordings(runtime, character).get(profile)
        if path is None:
            raise HTTPException(404, "当前角色没有这段通话实录")
        return FileResponse(path, media_type="video/mp4")

    @app.get(call_prefix + "/reference", dependencies=deps, responses=ERROR_RESPONSES, tags=["agent"])
    async def call_reference():
        _, reference = await voice_private_call.read_call_voice(runtime, runtime.character)
        return Response(reference, media_type="audio/wav", headers={"Cache-Control": "no-store"})

    @app.post(call_prefix + "/ticket", dependencies=deps, responses=ERROR_RESPONSES, tags=["agent"])
    async def create_ticket(request: Request, options: voice_private_call.CallOptions = voice_private_call.CallOptions()):
        request_origin = f"{'wss' if request.url.scheme == 'https' else 'ws'}://{request.url.netloc}"
        root_path = request.scope.get("root_path", "")
        ticket = await voice_private_call.create_call_ticket(request_origin, root_path, runtime, handoff, options)
        playback.issue(runtime, ticket)
        return ticket

    @app.post(call_prefix + "/playback", dependencies=deps, responses=ERROR_RESPONSES, tags=["agent"])
    async def record_playback(receipt: PlaybackReceipt):
        return confirm_playback(guards, receipt)

    @app.post(call_prefix + "/memory-validate", dependencies=deps, responses=ERROR_RESPONSES, tags=["agent"])
    async def validate_call_memory(use: CallUse):
        try:
            check_call_use(runtime, use, handoff)
        except MemoryChanged as error:
            raise HTTPException(409, str(error)) from error
        return {"valid": True}

    @app.post(call_prefix + "/memory-watch", dependencies=deps, responses=ERROR_RESPONSES, tags=["agent"])
    async def watch_call_memory(use: CallUse):
        if len(guards) >= MAX_ACTIVE_CALL_GUARDS:
            raise HTTPException(429, "活跃的通话记忆订阅过多")
        identity = token_urlsafe(24)
        guard = CallGuard(runtime, use, handoff)
        if guard.state() != "valid":
            raise HTTPException(409, "通话记忆已变化")
        playback.bind(guard)
        guards[identity] = guard

        async def records():
            try:
                while True:
                    guard.wake.clear()
                    state = guard.state()
                    guard.active = state == "valid"
                    yield json.dumps({"state": state, "guard": identity}) + "\n"
                    if not guard.active:
                        break
                    try:
                        await asyncio.wait_for(guard.wake.wait(), 0.75)
                    except TimeoutError:
                        pass
            finally:
                guard.active = False
                guard.playback = None
                guards.pop(identity, None)

        return StreamingResponse(
            records(),
            media_type="application/x-ndjson",
            headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
        )

    @app.post(call_prefix + "/utterances", dependencies=deps, responses=ERROR_RESPONSES, tags=["agent"])
    async def call_utterance(data: voice_work.Utterance):
        return await voice_work.process_call_utterance(runtime, handoff, data)

    @app.post(call_prefix + "/work/status", dependencies=deps, responses=ERROR_RESPONSES, tags=["agent"])
    async def call_work_status(call: voice_work.CallOrigin):
        return voice_work.list_call_work_status(runtime, handoff, call)

    @app.post(call_prefix + "/work/{task_id}/read", dependencies=deps, responses=ERROR_RESPONSES, tags=["agent"])
    async def call_read_result(task_id: UUID, data: voice_work.Readback):
        path = await voice_work.synthesize_call_readback(runtime, handoff, task_id, data)
        return FileResponse(path, media_type="audio/wav", headers={"Cache-Control": "no-store"})
