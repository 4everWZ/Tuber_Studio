"""Settle rejected sends and unavailable source evidence."""
import time

from ...core.errors import (
    PlatformReadError,
    PlatformRejected,
    is_media_permission_rejection,
    is_terminal_target_rejection,
)
from ...core.store import dump
from ...infra.inference.providers import public_error
from ...infra.platforms.bilibili.account import record_comment_capability_restriction


def is_unavailable_read_error(error) -> bool:
    """Return True when a PlatformReadError indicates deleted/closed/missing video or comment source."""
    return isinstance(error, PlatformReadError) and (
        error.kind in {"not_found", "closed"} or (error.kind == "invalid" and "已删除" in str(error))
    )


def mark_intent_source_unavailable(store, identity: str, error_message: str, *, rejected=False):
    """Settle a `browsing_intents` row when its target video or comment no longer exists / is closed."""
    store.execute(
        "UPDATE browsing_intents SET status='rejected_by_platform',auto_authorized=0,error=?,updated_at=? "
        "WHERE id=? AND status NOT IN ('published','publish_uncertain') AND (status<>'publishing' OR ?)",
        (str(error_message or "平台目标不存在或已关闭")[:240], time.time(), identity, rejected),
    )


def degrade_intent_text_only(store, row: dict, *, reason: str = "", reset_status: str | None = None) -> dict:
    """Replace `target.image_ref` with `text_only` cleanly for disallowed media fallback."""
    target = dict(row["target"]) | {"image_ref": {"text_only": True}}
    if reason:
        target["image_degraded_reason"] = str(reason)[:240]
    if reset_status:
        store.execute(
            "UPDATE browsing_intents SET status=?,target=?,error=NULL,updated_at=? WHERE id=?",
            (reset_status, dump(target), time.time(), row["id"]),
        )
        return dict(row) | {"status": reset_status, "target": target}
    store.execute(
        "UPDATE browsing_intents SET target=?,error=NULL,updated_at=? WHERE id=?",
        (dump(target), time.time(), row["id"]),
    )
    return dict(row) | {"target": target}


def settle_browsing_rejection(browsing, row: dict, error: PlatformRejected, *, automatic: bool, is_like: bool, had_image: bool) -> str:
    """Record capability restrictions, target termination, or review parking after a `PlatformRejected`."""
    identity = row["id"]
    if is_media_permission_rejection(error.code):
        record_comment_capability_restriction(
            browsing.store,
            row["account_id"],
            gif_allowed=False if error.code == 49044 else None,
            image_allowed=False if error.code == 49045 else None,
            reason=public_error(error),
        )
        if automatic and had_image:
            degrade_intent_text_only(browsing.store, row, reason=public_error(error), reset_status="pending_review")
            return "retry_text_only"
        browsing.store.execute(
            "UPDATE browsing_intents SET status='pending_review',auto_authorized=0,error=?,updated_at=? WHERE id=?",
            (public_error(error) + "（已记录账号不支持此类评论配图，请改用静态图或纯文字后重发）", time.time(), identity),
        )
        return "pending_review"
    if is_terminal_target_rejection(error.code):
        mark_intent_source_unavailable(browsing.store, identity, public_error(error), rejected=True)
        return "rejected_by_platform"
    status = row["status"] if not is_like else "rejected_by_platform"
    browsing.store.execute(
        "UPDATE browsing_intents SET status=?,error=?,updated_at=? WHERE id=?",
        (status, public_error(error), time.time(), identity),
    )
    return status
