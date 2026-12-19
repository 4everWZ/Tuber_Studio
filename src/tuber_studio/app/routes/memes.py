"""Owner management, with separate scope-bound reads for outbound pickers."""

from __future__ import annotations

import base64
import binascii
from typing import Literal

from fastapi import Body, Depends, HTTPException, Request
from fastapi.responses import Response

from ...agent.social.gallery import upload_targets as social_targets
from ...operations.channels.direct_messages.gallery import draft_audience, upload_targets
from ...persona.assets.harvester import (
    MemeAvailability,
    MemeHarvesterConfigPatch,
    MemeInboxApprove,
    MemeInboxBatch,
    MemePromoteGeneratedRequest,
    MemeRetagBatchRequest,
    MemeSourceCreate,
    MemeSourcePatch,
    MemeSyncRequest,
    MemeUpload,
)
from ...persona.assets.harvester.vlm_screener import parse_import_pack_payload, retag_existing_gallery
from ...persona.assets.meme_policy import CurationCommand, admission, audience_key
from ...persona.assets.memes import INTERACTION_LABEL_FIELDS, MemeLabelEdit, MemeLabels
from ...persona.assets.memes import MAX_BYTES as MAX_MEME_BYTES
from .control_sync import control_dependencies
from .system import ERROR_RESPONSES


def _targets(app, runtime):
    messages = getattr(app.state, "messages", None)
    if messages is not None:
        yield from upload_targets(messages)
    if getattr(runtime, "social", None):
        yield from social_targets(runtime.social)


def _private_binding(app, runtime, target, role):
    for _, scope in _targets(app, runtime):
        if scope["character_id"] == role and audience_key(scope) == target:
            return scope
    raise ValueError("原私信会话已失效或不属于当前账号和角色")


def register_meme_routes(app, settings, runtime, store, memes, require_admin, *, admin_guard):
    def no_store(response: Response):
        response.headers["Cache-Control"] = "no-store"

    def owner_check(request):
        authority = admin_guard(request) if admin_guard else None

        def verify():
            if authority and not authority():
                raise HTTPException(403, "号主授权已撤回")

        return verify

    prefix = "/api/v1/persona"
    deps = [Depends(require_admin), Depends(no_store)]
    rk = {"dependencies": deps, "responses": ERROR_RESPONSES, "tags": ["persona"]}

    @app.get(prefix + "/memes/private-targets", **rk)
    async def private_meme_targets():
        return {"items": [
            {"id": audience_key(scope), "label": label} for label, scope in _targets(app, runtime)
            if scope["character_id"] == runtime.character["id"]
        ]}

    @app.post(prefix + "/memes/{asset_id}/curation", **rk)
    async def curate_meme(asset_id: str, body: CurationCommand):
        if body.character_id != runtime.character["id"]:
            raise HTTPException(409, "当前角色已切换，请刷新图库")
        return memes.curate(asset_id, body, source_authorized=runtime.meme_harvester.source_authorized)

    @app.get(prefix + "/memes", **rk)
    async def list_memes(
        character: str | None = None, usage_scope: Literal["all_channels", "interaction_only"] | None = None,
        picker: bool = False, message_draft_id: int | None = None,
    ):
        await memes.seed_existing()
        identity = character or runtime.character["id"]
        if message_draft_id is not None:
            audience = draft_audience(app.state.messages, message_draft_id, identity)
            items = memes.eligible(identity, **audience)
            if usage_scope:
                items = [item for item in items if item["usage_scope"] == usage_scope]
        elif picker:
            items = memes.public_picker(identity, usage_scope=usage_scope)
        elif identity != runtime.character["id"]:
            items = memes.list(identity, include_disabled=True, usage_scope=usage_scope)
        else:
            items = memes.management(identity, usage_scope=usage_scope)
        return {"items": items, "character_id": identity, "max_file_bytes": MAX_MEME_BYTES}

    @app.post(prefix + "/memes", **rk)
    async def upload_meme(body: MemeUpload, request: Request):
        try:
            content = base64.b64decode(body.content_base64, validate=True)
        except (ValueError, binascii.Error):
            raise ValueError("图片base64无效") from None
        role = body.character or runtime.character["id"]
        target = body.private_target
        verify_owner = owner_check(request)
        private = _private_binding(app, runtime, target, role) if target else None
        if body.source.kind == "external_channel_ingest" and not private:
            raise ValueError("请指定可核验的原私信会话")
        grant, reason = admission(
            origin="owner", authorized=True, usage_scope=body.usage_scope,
            private=private, license_name=body.license.name,
        )
        if grant is None:
            raise ValueError(reason)

        def verify():
            verify_owner()
            if target and _private_binding(app, runtime, target, role) != private:
                raise ValueError("私图授权已变更")

        asset = await memes.register(
            role, content, grant=grant, verify=verify,
            title=body.title, emotions=body.emotions,
            source=body.source.model_dump(), license=body.license.model_dump(),
            tags=body.tags, description=body.description, caption_text=body.caption_text,
            usage_triggers=body.usage_triggers, meme_style=body.meme_style,
            interaction_labels=body.model_dump(include=INTERACTION_LABEL_FIELDS),
            manual_fields={field for field in body.model_fields_set & (set(MemeLabels.model_fields) | {"title", "emotions"})
                           if getattr(body, field)},
            import_id=body.import_id, usage_scope=body.usage_scope,
        )
        if not private and not asset.get("retagged_at") and not asset["access"]["private"] and asset["enabled"]:
            runtime.meme_harvester.queue_retag(asset["asset_id"], character_id=role)
        return asset

    @app.get(prefix + "/memes/inbox", **rk)
    async def list_meme_inbox(status: Literal["pending", "all"] = "pending"):
        return runtime.meme_harvester.list_inbox(status=status)

    @app.get(prefix + "/memes/inbox/{item_id}/preview", **rk)
    async def preview_meme_inbox_item(item_id: str):
        try:
            result = runtime.meme_harvester.preview_inbox_item(item_id)
        except LookupError as error:
            raise HTTPException(404, str(error)) from None
        return Response(result["content"], media_type=result["mime_type"], headers={"Cache-Control": "no-store"})

    @app.post(prefix + "/memes/inbox/batch", **rk)
    async def batch_meme_inbox(body: MemeInboxBatch, request: Request):
        return await runtime.meme_harvester.batch_inbox_action(
            body.action, body.item_ids, usage_scope=body.usage_scope, verify_owner=owner_check(request),
            character_id=body.character or runtime.character["id"],
            edits={key: edit.model_dump(exclude={"character"}, exclude_unset=True) for key, edit in body.edits.items()},
        )

    @app.post(prefix + "/memes/inbox/{item_id}/approve", **rk)
    async def approve_meme_inbox_item(item_id: str, request: Request, body: MemeInboxApprove | None = Body(default=None)):
        data = body or MemeInboxApprove()
        try:
            return await runtime.meme_harvester.approve_inbox_item(
                item_id, title=data.title, emotions=data.emotions, tags=data.tags, verify_owner=owner_check(request),
                description=data.description, caption_text=data.caption_text,
                usage_triggers=data.usage_triggers, meme_style=data.meme_style,
                interaction_labels=data.interaction_labels.model_dump(exclude_unset=True) if data.interaction_labels else None,
                usage_scope=data.usage_scope, character_id=data.character or runtime.character["id"],
                license_name=data.license_name, license_url=data.license_url, license_note=data.license_note,
            )
        except LookupError as error:
            raise HTTPException(404, str(error)) from None

    @app.post(prefix + "/memes/inbox/{item_id}/reject", **rk)
    async def reject_meme_inbox_item(item_id: str):
        try:
            return runtime.meme_harvester.reject_inbox_item(item_id)
        except LookupError as error:
            raise HTTPException(404, str(error)) from None

    @app.post(prefix + "/memes/inbox/{item_id}/ignore", **rk)
    async def ignore_meme_inbox_item(item_id: str):
        try:
            return runtime.meme_harvester.ignore_inbox_item(item_id)
        except LookupError as error:
            raise HTTPException(404, str(error)) from None

    @app.post(prefix + "/memes/inbox/{item_id}/restore", **rk)
    async def restore_meme_inbox_item(item_id: str):
        try:
            return runtime.meme_harvester.restore_inbox_item(item_id)
        except LookupError as error:
            raise HTTPException(404, str(error)) from None

    @app.get(prefix + "/memes/sources", **rk)
    async def list_meme_sources():
        return runtime.meme_harvester.list_sources()

    @app.post(prefix + "/memes/sources", **rk)
    async def create_meme_source(body: MemeSourceCreate):
        return runtime.meme_harvester.add_source(body.model_dump())

    @app.post(prefix + "/memes/sources/sync", **rk)
    async def sync_meme_sources(body: MemeSyncRequest | None = Body(default=None)):
        if body and body.source_id:
            try:
                return await runtime.meme_harvester.sync_source(body.source_id)
            except LookupError as error:
                raise HTTPException(404, str(error)) from None
        return await runtime.meme_harvester.sync_all()

    @app.patch(prefix + "/memes/sources/{source_id}", **rk)
    async def update_meme_source(source_id: str, body: MemeSourcePatch):
        try:
            return runtime.meme_harvester.update_source(source_id, body.model_dump(exclude_unset=True))
        except LookupError as error:
            raise HTTPException(404, str(error)) from None

    @app.delete(prefix + "/memes/sources/{source_id}", **rk)
    async def delete_meme_source(source_id: str):
        try:
            return runtime.meme_harvester.delete_source(source_id)
        except LookupError as error:
            raise HTTPException(404, str(error)) from None

    @app.get(prefix + "/memes/harvester/config", **rk)
    async def get_meme_harvester_config():
        return runtime.meme_harvester.full_config()

    @app.put(prefix + "/memes/harvester/config", **(rk | {"dependencies": control_dependencies(rk["dependencies"], runtime, "persona")}))
    async def update_meme_harvester_config(body: MemeHarvesterConfigPatch):
        return await runtime.meme_harvester.update_config(body.model_dump(exclude_unset=True))

    @app.post(prefix + "/memes/retag-batch", **rk)
    async def retag_memes_batch(body: MemeRetagBatchRequest):
        return await retag_existing_gallery(
            runtime.meme_harvester,
            store=store,
            character_id=body.character or runtime.character["id"],
            mode=body.mode,
            only_missing=body.only_missing,
            limit=body.limit,
            asset_ids=body.asset_ids,
        )

    @app.post(prefix + "/memes/import-pack", **rk)
    async def import_meme_pack(request: Request):
        parsed = parse_import_pack_payload(
            request.headers.get("content-type", ""),
            await request.body(),
            runtime_dir=settings.runtime,
            root_dir=settings.root,
            default_character_id=runtime.character["id"],
        )
        return await runtime.meme_harvester.import_local_pack(**parsed, verify_owner=owner_check(request))

    @app.post(prefix + "/memes/promote-generated", **rk)
    async def promote_generated_meme(body: MemePromoteGeneratedRequest):
        raw_content: bytes | None = None
        if body.content_base64:
            try:
                raw_content = base64.b64decode(body.content_base64, validate=True)
            except (ValueError, binascii.Error):
                raise ValueError("图片base64无效") from None
        try:
            return await runtime.meme_harvester.promote_generated_artifact_to_gallery(
                artifact_id=body.artifact_id, content=raw_content, title=body.title, emotions=body.emotions,
                tags=body.tags, description=body.description, caption_text=body.caption_text,
                usage_triggers=body.usage_triggers, meme_style=body.meme_style, usage_scope=body.usage_scope,
                character_id=body.character or runtime.character["id"], auto_tag=body.auto_tag, enabled=body.enabled,
            )
        except LookupError as error:
            raise HTTPException(404, str(error)) from None

    @app.get(prefix + "/memes/{asset_id}/preview", **rk)
    async def preview_meme(asset_id: str, character: str | None = None):
        result = memes.read(asset_id, character or runtime.character["id"], allow_disabled=True)
        if result["asset"]["access"]["private"] and character and character != runtime.character["id"]:
            raise HTTPException(403, "请切回私图所属的角色")
        return Response(result["content"], media_type=result["mime_type"], headers={"Cache-Control": "no-store"})

    @app.put(prefix + "/memes/{asset_id}", **rk)
    async def meme_availability(asset_id: str, body: MemeAvailability):
        return memes.update_availability(asset_id, enabled=body.enabled, usage_scope=body.usage_scope)

    @app.put(prefix + "/memes/{asset_id}/labels", **rk)
    async def meme_labels(asset_id: str, body: MemeLabelEdit):
        return memes.update_labels(
            asset_id, body.model_dump(include=set(MemeLabels.model_fields), exclude_unset=True),
            title=body.title, emotions=body.emotions, release_manual_fields=body.release_manual_fields,
        )

    @app.delete(prefix + "/memes/{asset_id}", **rk)
    async def delete_meme(asset_id: str):
        return memes.delete(asset_id)
