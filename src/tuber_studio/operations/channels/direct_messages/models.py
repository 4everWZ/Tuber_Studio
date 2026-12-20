"""Typed schemas and domain errors for direct-message inbox and conversation windows."""

import time
from dataclasses import dataclass

from pydantic import Field, StrictInt

from ....core.errors import (
    PlatformRejected,
    SendLimitReached,
    is_media_permission_rejection,
    is_terminal_target_rejection,
    platform_recovery_condition,
    platform_rejection_kind,
)
from ....core.inbound import InboundKind
from ....core.models import ReflectionDirection, StrictModel, content_hash
from ....infra.inference.providers import public_error

_TERMINAL_DM_REJECTION_CODES = frozenset(
    {2, 21007, 21015, 21020, 21021, 21022, 21026, 21036, 21046, 21047, 21050, 21051, 21052}
)
_TERMINAL_DM_ERROR_MARKERS = (
    "非法参数",
    "黑名单",
    "拉黑",
    "拒收",
    "隐私设置",
    "对方未关注",
    "无法发送",
    "不能发送",
    "账号受限",
    "账号异常",
)


def classify_dm_rejection(error: PlatformRejected) -> str:
    """Classify DM platform rejection as transient, media_permission, text_violation, terminal, or other."""
    code = getattr(error, "code", None)
    wait_for = getattr(error, "wait_for", None)
    recovery = platform_recovery_condition(code)
    if wait_for in {"rate_limit", "login"} or recovery in {"rate_limit", "login"}:
        return "transient"
    if is_media_permission_rejection(code):
        return "media_permission"
    if platform_rejection_kind(code) == "text_violation":
        return "text_violation"
    if (
        is_terminal_target_rejection(code)
        or code in _TERMINAL_DM_REJECTION_CODES
        or any(marker in str(error) for marker in _TERMINAL_DM_ERROR_MARKERS)
    ):
        return "terminal"
    return "other"


def record_dm_send_error(store, memes, operations, identity, attempt, previous, error, token, payload):
    """Persist failed DM attempt & draft state without enabling retry loops on terminal rejections."""
    if token:
        operations.finish(token, "rejected")
    if isinstance(error, SendLimitReached):
        store.execute("UPDATE dm_drafts SET status=?,updated_at=? WHERE id=?", (previous, time.time(), identity))
        store.execute(
            "UPDATE dm_attempts SET status='cancelled',error='达到私信发送频率上限，等待重试' WHERE id=?",
            (attempt,),
        )
        return
    rejection_kind = classify_dm_rejection(error) if isinstance(error, PlatformRejected) else "other"
    is_terminal = isinstance(error, PlatformRejected) and rejection_kind == "terminal"
    next_status = "failed" if is_terminal else previous
    err_text = public_error(error)
    # Keep the draft and the attempt together across a restart. A terminal
    # rejection must never look like an interrupted generation.
    with store.db:
        store.db.execute(
            "UPDATE dm_drafts SET status=?,error=?,updated_at=? WHERE id=?",
            (next_status, err_text, time.time(), identity),
        )
        store.db.execute("UPDATE dm_attempts SET status='failed',error=? WHERE id=?", (err_text, attempt))
    if is_terminal and memes:
        memes.release(f"dm-draft:{identity}")
    if isinstance(error, PlatformRejected) and rejection_kind == "text_violation":
        error.write_token = token
        error.body_hash = content_hash(payload)
        error.sent_payload = payload


class MessagePolicy(StrictModel):
    enabled: bool = False
    auto_poll: bool = False
    auto_send: bool = False
    allow_comment_handoff: bool = True
    channel_max_tokens: int = Field(default=2048, ge=256, le=65536)
    poll_interval_seconds: int = Field(default=60, ge=20, le=86400)
    max_per_hour: int = Field(default=5, ge=0)
    max_per_day: int = Field(default=20, ge=0)
    recipient_cooldown_seconds: int = Field(default=120, ge=10, le=86400)


def effective_message_policy(operations, base: dict) -> dict:
    """Merge Base MessagePolicy dict with active operations override (excluding auto_send)."""
    ov_root = operations.overrides.effective_dict() if hasattr(operations, "overrides") else {}
    msg_ov = ov_root.get("messages") if isinstance(ov_root, dict) else None
    if not isinstance(msg_ov, dict) or not msg_ov:
        return base
    safe_ov = {k: v for k, v in msg_ov.items() if k in MessagePolicy.model_fields and k != "auto_send"}
    return MessagePolicy.model_validate(base | safe_ov).model_dump() if safe_ov else base


class IncomingMessage(StrictModel):
    """Already normalized by the channel adapter, never accepted as HTTP input."""
    source_kind: InboundKind = InboundKind.USER
    platform: str = Field(default="bilibili", pattern=r"^[a-z0-9_-]{1,32}$")
    message_id: str = Field(min_length=1, max_length=100)
    platform_user_id: str = Field(min_length=1, max_length=100)
    display_name: str = Field(default="", max_length=80)
    text: str = Field(min_length=1, max_length=4000)
    timestamp: float = Field(ge=0)
    account_id: str = Field(default="", max_length=100)
    media_unreadable: bool = False
    metadata: dict = Field(default_factory=dict)


class MessageInputChanged(ValueError):
    """New incoming messages superseded a draft before submission."""


class MessageIdentityChanged(MessageInputChanged):
    """The account profile changed after the latest pre-send refresh."""


class IncomingSettlement(StrictModel):
    incoming: StrictInt
    outgoing: StrictInt
    quote: str = Field(min_length=1, max_length=300)


class ConversationReply(StrictModel):
    text: str = ""
    reason: str = Field(min_length=1, max_length=1024)
    reply_to: list[StrictInt] = Field(default_factory=list, max_length=8)
    handled: list[IncomingSettlement] = Field(default_factory=list, max_length=8)
    public_reflection: ReflectionDirection | None = None


@dataclass(frozen=True)
class ConversationWindow:
    timeline: list[dict]
    refs: dict[int, int]
    links: dict[tuple[int, int], str | None]
    fingerprint: str
    latest_outgoing_id: str | None = None
    unanswered_refs: dict[int, int] = None  # type: ignore[assignment]
    prior_settled: list[tuple[int, str]] = ()  # type: ignore[assignment]
    ambiguous: bool = False
