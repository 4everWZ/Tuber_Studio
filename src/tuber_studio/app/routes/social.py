"""Social control plane. Only transport-authenticated callbacks skip Studio login."""

from contextlib import contextmanager

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse

from ...agent.social.models import (
    Challenge,
    Draft,
    ExternalApprovalDispatch,
    ExternalApprovalDispatchRequest,
    Link,
    LoginRequest,
    Mute,
    OpenThread,
    Outreach,
    Send,
    ShareMessage,
    SocialOverview,
    SocialTemporaryOverrideRequest,
    SocialThread,
    Update,
)
from ...core.social import OwnerAuthorizationView
from ..contact_wiring import reconcile_private_calls, sync_studio_incoming_calls_from_social
from .control_sync import control_dependencies


@contextmanager
def _checked():
    try:
        yield
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from None


def register_social_routes(app, runtime, require_admin):
    prefix = "/api/v1/operations/social"
    router = APIRouter(prefix=prefix, dependencies=[Depends(require_admin)], tags=["social"])

    @router.get("")
    async def social_overview() -> SocialOverview:
        return runtime.social.overview()

    @router.put("/policy", dependencies=control_dependencies([], runtime, "system"))
    async def social_access(body: Update) -> SocialOverview:
        with _checked():
            runtime.social.save_policy(body)
            sync_studio_incoming_calls_from_social(runtime, bool(body.policy.studio_incoming_calls))
            return runtime.social.overview()

    @router.get("/owner-authorization")
    async def social_owner_authorization() -> OwnerAuthorizationView:
        with _checked():
            return runtime.social.owner_authorization()

    @router.post("/overrides", dependencies=control_dependencies([], runtime, "system"))
    async def social_add_override(body: SocialTemporaryOverrideRequest) -> SocialOverview:
        with _checked():
            runtime.social.set_temporary_override(body)
            reconcile_private_calls(runtime)
            return runtime.social.overview()

    @router.delete("/overrides/{override_id}", dependencies=control_dependencies([], runtime, "system"))
    async def social_revoke_override(override_id: str) -> SocialOverview:
        with _checked():
            if not runtime.social.revoke_temporary_override(override_id):
                raise HTTPException(404, "找不到对应的临时授权覆盖")
            reconcile_private_calls(runtime)
            return runtime.social.overview()

    @router.delete("/overrides", dependencies=control_dependencies([], runtime, "system"))
    async def social_clear_overrides(channel: str | None = None) -> SocialOverview:
        with _checked():
            runtime.social.clear_overrides(channel=channel)
            reconcile_private_calls(runtime)
            return runtime.social.overview()

    @router.get("/approvals")
    async def social_approval_dispatches(request_id: str = "", grant_kind: str = "") -> list[ExternalApprovalDispatch]:
        with _checked():
            return runtime.social.list_approval_dispatches(request_id=request_id, grant_kind=grant_kind)

    @router.post("/approvals/{request_id}/dispatch", dependencies=control_dependencies([], runtime, "system"))
    async def social_dispatch_approval(
        request_id: str, body: ExternalApprovalDispatchRequest
    ) -> ExternalApprovalDispatch:
        with _checked():
            return await runtime.social.dispatch_approval(
                request_id, channel=body.channel, ttl_seconds=body.ttl_seconds
            )

    @router.post("/t2-approvals/{approval_id}/dispatch", dependencies=control_dependencies([], runtime, "system"))
    async def social_dispatch_t2_approval(
        approval_id: str, body: ExternalApprovalDispatchRequest
    ) -> ExternalApprovalDispatch:
        with _checked():
            return await runtime.social.dispatch_t2_approval(
                approval_id, channel=body.channel, ttl_seconds=min(body.ttl_seconds, 300)
            )

    @router.post("/channels/{channel}/login")
    async def social_login(channel: str, body: LoginRequest) -> SocialOverview:
        with _checked():
            await runtime.social.login(channel, body.fields)
            return runtime.social.overview()

    @router.post("/channels/{channel}/logout", dependencies=control_dependencies([], runtime, "system"))
    async def social_logout(channel: str) -> SocialOverview:
        with _checked():
            await runtime.social.logout(channel)
            reconcile_private_calls(runtime)
            return runtime.social.overview()

    @router.post("/channels/{channel}/sync")
    async def social_sync(channel: str) -> SocialOverview:
        with _checked():
            await runtime.social.sync(channel)
            return runtime.social.overview()

    @router.post("/channels/{channel}/open")
    async def social_open(channel: str, body: OpenThread) -> SocialOverview:
        with _checked():
            runtime.social.open_thread(channel, body)
            return runtime.social.overview()

    @router.delete("/channels/{channel}/owner", dependencies=control_dependencies([], runtime, "system"))
    async def social_unbind(channel: str) -> SocialOverview:
        with _checked():
            runtime.social.unbind(channel)
            reconcile_private_calls(runtime)
            return runtime.social.overview()

    @router.get("/conversations/{key}")
    async def social_conversation(
        key: str, before: str = "", after: str = "", topic: str = "", limit: int = 50,
    ) -> SocialThread:
        with _checked():
            return runtime.social.thread(key, before=before, after=after, topic=topic, limit=limit)

    @router.post("/conversations/{key}/challenge")
    async def social_challenge(key: str) -> Challenge:
        with _checked():
            return runtime.social.challenge(key)

    @router.post("/conversations/{key}/link")
    async def social_link(key: str, body: Link) -> SocialOverview:
        with _checked():
            runtime.social.link(key, body.other_id)
            return runtime.social.overview()

    @router.delete("/conversations/{key}/link")
    async def social_unlink(key: str) -> SocialOverview:
        with _checked():
            runtime.social.link(key, None)
            return runtime.social.overview()

    @router.post("/conversations/{key}/mute")
    async def social_mute(key: str, body: Mute) -> SocialOverview:
        with _checked():
            runtime.social.mute(key, body.muted)
            return runtime.social.overview()

    @router.post("/conversations/{key}/draft")
    async def social_draft(key: str, body: Draft) -> SocialOverview:
        with _checked():
            await runtime.social.draft(key, body.message_id)
            return runtime.social.overview()

    @router.post("/conversations/{key}/outreach")
    async def social_outreach(key: str, body: Outreach) -> SocialOverview:
        with _checked():
            await runtime.social.outreach(key, body)
            return runtime.social.overview()

    @router.post("/conversations/{key}/send")
    async def social_send(key: str, body: Send) -> SocialOverview:
        with _checked():
            await runtime.social.send(key, body)
            return runtime.social.overview()

    @router.put("/messages/{key}/sharing")
    async def social_share_message(key: str, body: ShareMessage) -> SocialOverview:
        with _checked():
            runtime.social.share_message(key, body)
            return runtime.social.overview()

    @router.post("/messages/{key}/discard")
    async def social_discard(key: str) -> SocialOverview:
        with _checked():
            runtime.social.discard(key)
            return runtime.social.overview()

    @router.post("/messages/{key}/recheck")
    async def social_recheck(key: str) -> SocialOverview:
        with _checked():
            await runtime.social.recheck(key)
            return runtime.social.overview()

    app.include_router(router)

    @app.post(prefix + "/callbacks/{channel}", include_in_schema=False)
    async def social_callback(channel: str, request: Request):
        try:
            result = await runtime.social.callback(channel, dict(request.headers), await request.body())
        except ValueError:
            raise HTTPException(403, "未通过渠道校验") from None
        return JSONResponse(result.body, status_code=result.status)
