"""Validated operation image references. Source and recipient are chosen by the domain."""

import asyncio
import hashlib
import json

from ....core.models import content_hash
from ....core.store import dump
from ....infra.platforms.bilibili.urls import COMMENT_ID, VIDEO_ID
from ....persona.assets.workstation_images import gateway_base
from ...kernel.models import PENDING_IMAGE_STATES
from .capabilities import comment_attachment_allowed, video_top_level_images
from .images import ImageScope, image_permissions

TEXT_ONLY_IMAGE = {"text_only": True}


def bound_comment(row):
    parent = row.get("platform_comment_id") or row.get("comment_id")
    return (
        row.get("platform", "bilibili") == "bilibili"
        and VIDEO_ID.fullmatch(str(row.get("video_id")))
        and all(
            COMMENT_ID.fullmatch(str(value))
            for value in (parent, row.get("thread_id"), row.get("platform_user_id"))
        )
    )


def image_scope(channel, row):
    if channel == "comments":
        if not bound_comment(row):
            raise ValueError("配图回复需要原 BV、楼层、父评论及对方 UID")
        source = [
            "reply",
            row["video_id"],
            row["thread_id"],
            row.get("platform_comment_id") or row["comment_id"],
            row["platform_user_id"],
        ]
    elif channel == "browsing":
        source = ImageScope.video_source(row["target"])
    elif channel == "messages":
        source = ["message", row["source_kind"], str(row["source_id"]), row["platform_user_id"]]
    elif channel == "dynamics":
        source = ["dynamic", str(row["id"])]
    else:
        raise ValueError("未知配图渠道")
    channels = {
        "comments": "comment",
        "browsing": "comment",
        "messages": "direct_message",
        "dynamics": "dynamic",
    }
    return {
        "channel": channels[channel],
        "account_id": row["account_id"],
        "character_id": row["character_id"],
        "source_id": json.dumps([row["character_version"], *source], separators=(",", ":")),
    }


def workstation_image_decisions(runtime):
    if not hasattr(runtime, "operation_images"):
        return False
    try:
        gateway_base(runtime.settings)
    except ValueError:
        return False
    return True


def can_attach_comment_image(channel, row):
    if channel != "browsing" or row.get("kind") != "top_level":
        return False
    target = row["target"]
    return bool(
        row.get("account_id") and VIDEO_ID.fullmatch(str(target.get("bvid")))
        and video_top_level_images(target.get("resource_type") or target.get("type"),
                                   target.get("root"), target.get("parent"))
    )


def queue_image(runtime, channel, row, context, text, *, comment_card=None, require_choice=False):
    if not row.get("account_id") or not workstation_image_decisions(runtime):
        return None
    if channel in {"comments", "browsing"} and not can_attach_comment_image(channel, row):
        return None
    scope = image_scope(channel, row)
    options = image_permissions(runtime.store)
    if not (any(options) or comment_card or require_choice):
        return None
    if callable(context):
        context = context()
    if channel == "browsing":
        origin = runtime.store.one("SELECT preview FROM browsing_rounds WHERE id=?", (row.get("round_id"),))
        autonomous = bool(origin and not origin["preview"])
    elif channel == "messages":
        raw = row.get("trigger_source") or {}
        source = (json.loads(raw) or {}) if isinstance(raw, str) else raw
        autonomous = bool(source.get("continuous") or source.get("automatic_epoch") is not None)
    else:
        autonomous = channel == "dynamics" and not row.get("manual", True)
    key = content_hash([scope, row["character_version"], text, context, options, comment_card, autonomous])
    job = runtime.operation_images.decide(
        scope, request_key=key, context=context, draft=text, character_version=row["character_version"],
        comment_card=comment_card,
        autonomous=autonomous,
    )
    return {"job_id": job["job_id"]}


def decision(runtime, channel, row, ref):
    if ref == TEXT_ONLY_IMAGE:
        return None
    if not ref or "job_id" not in ref:
        return ref
    scope = image_scope(channel, row)
    try:
        job = runtime.operation_images.status(scope, ref["job_id"])
    except LookupError:
        return {"job_id": ref["job_id"], "status": "failed", "error": "配图任务与当前草稿来源不符"}
    if job["status"] == "text_only":
        return None
    if job["status"] == "comment_card":
        if job.get("asset_id") and job.get("asset_sha256"):
            try:
                catalog = runtime.operation_images.catalog
                current = (
                    image_permissions(runtime.store)[0]
                    and catalog
                    and catalog.require_usage(job["asset_id"], **ImageScope(**scope).gallery_scope())["sha256"]
                ) == job["asset_sha256"]
            except (LookupError, ValueError, OSError):
                current = False
            if not current:
                if row["status"] == "pending_review" and not row.get("attempted_at"):
                    runtime.operation_images.reselect(scope, job["job_id"])
                return {"job_id": job["job_id"], "status": "awaiting_choice", "error": "图库配图已变更，等待重新选图。"}
            return {
                "comment_card_sha256": job["comment_card_sha256"],
                "asset_id": job["asset_id"],
                "sha256": job["asset_sha256"],
            }
        return {"comment_card_sha256": job["comment_card_sha256"]}
    if job["status"] == "gallery":
        try:
            catalog = runtime.operation_images.catalog
            current = (image_permissions(runtime.store)[0] and catalog
                       and catalog.require_usage(job["asset_id"], **ImageScope(**scope).gallery_scope())["sha256"]) == job["asset_sha256"]
        except (LookupError, ValueError, OSError):
            current = False
        if not current:
            if row["status"] == "pending_review" and not row.get("attempted_at"):
                runtime.operation_images.reselect(scope, job["job_id"])
            return {"job_id": job["job_id"], "status": "awaiting_choice", "error": "图库配图已变更，等待重新选图。"}
        return {"asset_id": job["asset_id"], "sha256": job["asset_sha256"]}
    if job["status"] != "ready":
        return {"job_id": job["job_id"], "status": job["status"], "error": job.get("error")}
    if not image_permissions(runtime.store)[1] and row["status"] in {"pending_review", "approved", "publishing"}:
        return {"job_id": job["job_id"], "status": "awaiting_choice",
                "error": "生成图片的权限已关闭，可以重新选图。"}
    try:
        artifact = runtime.operation_images.read(scope, job["artifact_id"])
    except LookupError:
        return {"job_id": job["job_id"], "status": "awaiting_choice", "error": "生成的图片暂时读不到。"}
    if artifact["character_version"] != row["character_version"]:
        return {"job_id": job["job_id"], "status": "failed", "error": "工件绑定的角色版本不同，请重新选图"}
    return {"artifact_id": artifact["artifact_id"], "sha256": artifact["sha256"]}


def image_choice(runtime, channel, row, raw, resolved):
    if raw == TEXT_ONLY_IMAGE:
        return "text_only"
    if resolved:
        if resolved.get("job_id"):
            return "awaiting_choice"
        return "image"
    if raw and "job_id" in raw:
        try:
            if runtime.operation_images.status(image_scope(channel, row), raw["job_id"])["status"] == "text_only":
                return "text_only"
        except LookupError:
            pass
    return None


def rebind_image(runtime, channel, row, text, *, retry=False):
    raw = row_ref(row)
    if not raw or "job_id" not in raw:
        if retry:
            raise ValueError("这份草稿没有可恢复的选图记录")
        return raw
    scope = image_scope(channel, row)
    material = runtime.operation_images.material(scope, raw["job_id"])
    if retry and material["draft"] == text:
        job = runtime.operation_images.reselect(scope, raw["job_id"])
        return {"job_id": job["job_id"]}
    result = queue_image(
        runtime, channel, row, material["context"], text,
        comment_card=material.get("comment_card"), require_choice=True,
    )
    return result or raw


def image_decision_pending(runtime, channel, row, *, include_choice=True):
    ref = row_ref(row)
    if not ref or "job_id" not in ref:
        return False
    status = runtime.operation_images.status(image_scope(channel, row), ref["job_id"])["status"]
    if status in PENDING_IMAGE_STATES:
        return True
    return include_choice and "job_id" in (decision(runtime, channel, row, ref) or {})


async def wait_decision(runtime, channel, row, authorized):
    ref = row_ref(row)
    if not ref or "job_id" not in ref:
        return
    while authorized():
        if not image_decision_pending(runtime, channel, row, include_choice=False):
            return
        await asyncio.sleep(0.5)
    raise ValueError("等待配图期间原发送授权已停止")


def require_comment_attachment(channel, row, ref):
    if ref and ref != TEXT_ONLY_IMAGE and not can_attach_comment_image(channel, row):
        raise ValueError("仅视频一级评论可配图。已有附件可从草稿移除。")


def validate_comment_attachment_permissions(store, catalog, row, ref, *, runtime=None):
    """Check whether the resolved gallery asset in `ref` is allowed for `row['account_id']`."""
    if not ref or not isinstance(ref, dict) or "asset_id" not in ref or catalog is None:
        return True, None
    try:
        scope = ImageScope(**image_scope("browsing", row))
        asset = catalog.require_usage(ref["asset_id"], **scope.gallery_scope())
    except (LookupError, ValueError, OSError):
        return False, "所选图片或授权已变化，请重新选图"
    return comment_attachment_allowed(store, row.get("account_id"), asset, runtime=runtime)


def degrade_intent_to_text_only(store, row, *, reason=""):
    """Replace an intent's `image_ref` with `TEXT_ONLY_IMAGE` and persist cleanly."""
    import time

    target = dict(row["target"]) | {"image_ref": TEXT_ONLY_IMAGE}
    if reason:
        target["image_degraded_reason"] = str(reason)[:240]
    store.execute(
        "UPDATE browsing_intents SET target=?,error=NULL,updated_at=? WHERE id=?",
        (dump(target), time.time(), row["id"]),
    )
    return dict(row) | {"target": target}


def checked_image(catalog, ref, character, *, runtime=None, scope=None):
    if isinstance(ref, dict) and set(ref) == {"artifact_id", "sha256", "scene_version"}:
        if not scope or scope["channel"] != "dynamic" or scope["character_id"] != character:
            raise ValueError("画面不属于该动态")
        return runtime.home.read_dynamic(scope, ref)
    if isinstance(ref, dict) and set(ref) == {"artifact_id", "sha256"} and runtime and scope:
        try:
            asset = runtime.operation_images.read(scope, ref["artifact_id"])
        except LookupError:
            raise ValueError("创作工件不属于当前草稿的来源与身份") from None
        if asset["sha256"] != ref["sha256"] or hashlib.sha256(asset["content"]).hexdigest() != ref["sha256"]:
            raise ValueError("创作工件内容已变化")
        return {
            "content": asset["content"],
            "mime_type": asset["mime_type"],
            "asset": ref | {"title": "创作配图"},
        }
    if not isinstance(ref, dict) or set(ref) != {"asset_id", "sha256"} or catalog is None:
        raise ValueError("配图须使用已登记的工件及内容指纹")
    audience = ImageScope.model_validate(scope).gallery_scope() if scope else None
    image = catalog.read(ref["asset_id"], character, audience=audience)
    if image["asset"]["sha256"] != ref["sha256"]:
        raise ValueError("配图与审核的内容指纹不符")
    return image


def row_ref(row):
    target = row.get("target")
    ref = row.get("image_ref") or (target.get("image_ref") if isinstance(target, dict) else None)
    return json.loads(ref) if isinstance(ref, str) else ref


def image_payload(ref):
    if not ref:
        return {}
    if "job_id" in ref:
        raise ValueError(ref.get("error") or "配图待决定")
    key = "meme_id" if "asset_id" in ref else "artifact_id"
    return {key: ref.get("asset_id") or ref["artifact_id"], "asset_sha256": ref["sha256"]}


def comment_payload(row, runtime=None, channel="comments"):
    from ..mentions import draft_mentions

    ref = row_ref(row)
    if runtime:
        ref = decision(runtime, channel, row, ref)
    mentions = draft_mentions(row).get("mentions")
    return {"text": row["text"]} | ({"mentions": mentions} if mentions else {}) | image_payload(ref)


def comment_image(catalog, payload, character, *, runtime=None, scope=None):
    if "meme_id" in payload:
        return checked_image(
            catalog, {"asset_id": payload["meme_id"], "sha256": payload["asset_sha256"]}, character, scope=scope
        )
    if "artifact_id" in payload:
        return checked_image(
            catalog,
            {"artifact_id": payload["artifact_id"], "sha256": payload["asset_sha256"]},
            character,
            runtime=runtime,
            scope=scope,
        )


def record_upload(store, channel, draft_id, ref, picture, *, payload=None):
    return store.execute(
        "INSERT INTO operation_image_uploads(channel,draft_id,asset_id,sha256,picture,upload_hash) VALUES(?,?,?,?,?,?)",
        (
            channel,
            str(draft_id),
            ref.get("asset_id") or ref["artifact_id"],
            ref["sha256"],
            json.dumps(picture),
            content_hash([payload, picture]) if payload else None,
        ),
    ).lastrowid


def bind_comment_upload(db, draft_id, upload_id, token):
    """Run inside write admission. An upload abandoned before admission is never a receipt."""
    if db.execute(
        "UPDATE operation_image_uploads SET write_token=? WHERE id=? AND channel='browsing' "
        "AND draft_id=? AND upload_hash IS NOT NULL AND write_token IS NULL",
        (token, upload_id, str(draft_id)),
    ).rowcount != 1:
        raise ValueError("评论上传与原始提交不一致")


def comment_upload(store, draft_id, attempt, payload):
    """Resolve one submitted picture. Legacy uploads predate per-attempt bindings."""
    records = store.all(
        "SELECT asset_id,sha256,picture,write_token,upload_hash FROM operation_image_uploads "
        "WHERE channel='browsing' AND draft_id=?",
        (str(draft_id),),
    )
    matches = [record for record in records if record["write_token"] == attempt["token"]]
    if len(matches) == 1:
        record = matches[0]
    elif (len(records) == 1 and records[0]["write_token"] is None and records[0]["upload_hash"] is None
          and not attempt["previous_token"]):
        record = records[0]
    else:
        return None
    assets = [payload[key] for key in ("meme_id", "artifact_id") if payload.get(key)]
    if assets != [record["asset_id"]] or record["sha256"] != payload.get("asset_sha256"):
        return None
    picture = json.loads(record["picture"])
    if matches and record["upload_hash"] != content_hash([payload, picture]):
        return None
    return picture if isinstance(picture, dict) else None


def uploads(store, channel, draft_id):
    return [
        row | {"picture": json.loads(row["picture"])}
        for row in store.all(
            "SELECT asset_id,sha256,picture FROM operation_image_uploads WHERE channel=? AND draft_id=? ORDER BY id",
            (channel, str(draft_id)),
        )
    ]


def attach_operator_draft_image(browsing, channel, post_id, asset_id, *, account_id, character_id, character_version, sha256):
    """Bind one already authorized asset via the domain that owns the selected draft."""
    # The owner workbench uses this boundary; unsupported domains are explicit.
    # Additional channels can expose their native draft review capability here.
    if channel != "dynamics":
        raise ValueError("当前渠道尚未接入号主附件与待审稿件绑定")
    dynamics = browsing.dynamics
    row = dynamics._post(post_id)
    if (not account_id or row["account_id"] != account_id or row["character_id"] != character_id
            or row["character_version"] != character_version or row["status"] != "pending_review"
            or row.get("attempted_at")):
        raise ValueError("稿件不属于当前角色、账号或可编辑状态")
    asset = dynamics._dynamic_asset(row, asset_id)
    if asset["sha256"] != sha256:
        raise ValueError("配图字节已变化")
    # Keep the original creative intent; an externally delivered image supplies media only.
    original = {"draft_review_key": row["review_key"], "draft_content_hash": row["content_hash"],
                "prior_image_job": (row.get("image_ref") or {}).get("job_id")}
    updated = dynamics.review(post_id, "edit", meme_id=asset_id, review_key=row["review_key"])
    return updated, original
