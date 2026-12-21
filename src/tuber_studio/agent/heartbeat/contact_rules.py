"""Pure contact routing, backoff, willingness, and commitment matching rules."""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Any, Literal

from .contact_models import (
    CommitmentRecord,
    ContactChannelTarget,
    ContactKind,
    ContactMediaKind,
    OwnerContactState,
    RouteResolution,
    ShareSource,
    TaskOriginScope,
)
from .state import is_in_quiet_hours, sanitize_pulse_text

MAX_BACKOFF_SECONDS = 604800.0
_CONFIRM_CUES = (
    "完成了",
    "搞定了",
    "做完了",
    "办完了",
    "已处理",
    "处理完了",
    "交了",
    "发了",
    "确认完成",
    "已经弄好",
    "弄好了",
    "不用提醒",
    "不用再提醒",
    "别提醒",
    "提醒可以停",
)
_CANCEL_CUES = ("取消约定", "取消提醒", "作废", "不用管了", "取消这个")
_TOKEN_RE = re.compile(r"[\u4e00-\u9fff]{2,}|[A-Za-z0-9_-]{3,}")
_GENERIC_TITLE_TOKENS = frozenset({"提醒", "记得", "一下", "今天", "明天", "晚上", "早上", "下午", "约定", "事情", "任务"})
_APPROVAL_OR_CHALLENGE_RE = re.compile(r"^(?:(?:CONFIRM|CANCEL)-[A-F0-9]{6,32}|AQUA-[A-F0-9]{6,})$", re.IGNORECASE)


def is_control_or_approval_text(text: str) -> bool:
    """Return True for approval reply codes or owner verification challenges."""
    return bool(_APPROVAL_OR_CHALLENGE_RE.fullmatch(str(text or "").strip()))


def safe_summary(text: str, *, max_len: int = 360) -> str:
    return sanitize_pulse_text(text, owner_label="你")[:max_len]


def extract_title_anchors(title: str) -> list[str]:
    cleaned = " ".join(str(title or "").split()).strip()
    anchors: list[str] = []
    if len(cleaned) >= 2:
        anchors.append(cleaned)
    for token in _TOKEN_RE.findall(cleaned):
        if token not in _GENERIC_TITLE_TOKENS and token not in anchors:
            anchors.append(token)
    return anchors


def explicitly_references_commitment(text: str, commitment: CommitmentRecord) -> bool:
    if not text:
        return False
    low = text.lower()
    if commitment.id.lower() in low:
        return True
    title = " ".join(commitment.title.split()).strip().lower()
    if len(title) >= 2 and title in low:
        return True
    anchors = [tok.lower() for tok in extract_title_anchors(commitment.title) if len(tok) >= 2]
    return any(tok in low for tok in anchors)


def detect_utterance_intent(text: str) -> Literal["none", "confirm", "cancel"]:
    cleaned = str(text or "").strip()
    if not cleaned:
        return "none"
    if any(cue in cleaned for cue in _CANCEL_CUES):
        return "cancel"
    if any(cue in cleaned for cue in _CONFIRM_CUES):
        return "confirm"
    return "none"


def compute_willingness(unreplied_daily_shares: int) -> float:
    if unreplied_daily_shares <= 0:
        return 1.0
    return round(max(0.05, 1.0 / (2 ** min(unreplied_daily_shares, 6))), 4)


def is_channel_declined(
    state: OwnerContactState,
    channel: str,
    target: ContactChannelTarget | None,
    now: float,
) -> tuple[bool, str]:
    if target is not None and target.declined:
        return True, target.unavailable_reason or "该渠道处于拒接状态"
    rec = state.declined_channels.get(channel)
    if rec is None:
        return False, ""
    if rec.binding and target is not None and target.owner_binding and rec.binding != target.owner_binding:
        return False, ""
    if rec.until is not None and rec.until <= now:
        return False, ""
    return True, rec.reason or "号主已拒接该渠道联系"


def resolve_route(
    *,
    kind: ContactKind,
    state: OwnerContactState,
    policy: Any,
    targets: dict[str, ContactChannelTarget],
    bridge_preferred: str = "",
    task_origin: TaskOriginScope | None = None,
    explicit_channel: str = "",
    required_media: Sequence[ContactMediaKind] | None = None,
    now: float,
) -> RouteResolution:
    media = list(required_media or ["text"])
    if kind == "task_report" and task_origin is not None:
        ch = task_origin.origin_channel
        target = targets.get(ch)
        declined, decl_reason = is_channel_declined(state, ch, target, now)
        if declined:
            return RouteResolution(
                ok=False, routing_mode="origin_session", channel=ch,
                session_id=task_origin.origin_session_id, target=target,
                status="declined", reason=decl_reason,
            )
        if target is None or not target.available:
            return RouteResolution(
                ok=False, routing_mode="origin_session", channel=ch,
                session_id=task_origin.origin_session_id, target=target,
                status="unavailable",
                reason=(target.unavailable_reason if target and target.unavailable_reason else f"原任务渠道 {ch} 当前不可用"),
            )
        if task_origin.owner_binding and target.owner_binding != task_origin.owner_binding:
            return RouteResolution(
                ok=False, routing_mode="origin_session", channel=ch,
                session_id=task_origin.origin_session_id, target=target,
                status="unavailable", reason="原任务渠道的号主绑定已变更",
            )
        if task_origin.authority_epoch and target.authority_epoch and target.authority_epoch != task_origin.authority_epoch:
            return RouteResolution(
                ok=False, routing_mode="origin_session", channel=ch,
                session_id=task_origin.origin_session_id, target=target,
                status="unavailable", reason="原任务渠道授权已更新",
            )
        return RouteResolution(
            ok=True, routing_mode="origin_session", channel=ch,
            session_id=task_origin.origin_session_id or target.session_id,
            target=target, status="ready",
        )

    target_marked_pref = next((t.channel for t in targets.values() if t.preferred), "")
    chosen = (
        explicit_channel.strip()
        or bridge_preferred.strip()
        or target_marked_pref.strip()
    )
    routing_mode: Literal["preferred", "explicit"] = "explicit" if explicit_channel.strip() else "preferred"

    if not chosen:
        if "chat" in targets and targets["chat"].available:
            chosen = "chat"
        else:
            chat_target = targets.get("chat")
            return RouteResolution(
                ok=False,
                routing_mode=routing_mode,
                channel="chat",
                session_id=chat_target.session_id if chat_target else "",
                target=chat_target,
                status="unavailable",
                reason=(
                    chat_target.unavailable_reason
                    if chat_target and chat_target.unavailable_reason
                    else "未设置可用的首选联系渠道且对话内提醒已关闭"
                ),
            )

    # An appointment on the workshop uses its dedicated dialer. An external
    # preference stays pinned to that channel even when it cannot take calls.
    if {"call", "video_call"}.intersection(media) and chosen == "chat" and "studio" in targets:
        chosen = "studio"
    target = targets.get(chosen)
    declined, decl_reason = is_channel_declined(state, chosen, target, now)
    if declined:
        if kind == "urgent_fault" and chosen != "chat" and "chat" in targets and targets["chat"].available:
            chat_decl, _ = is_channel_declined(state, "chat", targets["chat"], now)
            if not chat_decl:
                return RouteResolution(
                    ok=True, routing_mode="urgent_broadcast", channel="chat",
                    session_id=targets["chat"].session_id, target=targets["chat"], status="ready",
                )
        return RouteResolution(
            ok=False, routing_mode=routing_mode, channel=chosen,
            session_id=target.session_id if target else "", target=target,
            status="declined", reason=decl_reason,
        )

    if target is None or not target.available:
        if kind == "urgent_fault" and chosen != "chat" and "chat" in targets and targets["chat"].available:
            chat_decl, _ = is_channel_declined(state, "chat", targets["chat"], now)
            if not chat_decl:
                return RouteResolution(
                    ok=True, routing_mode="urgent_broadcast", channel="chat",
                    session_id=targets["chat"].session_id, target=targets["chat"], status="ready",
                )
        return RouteResolution(
            ok=False, routing_mode=routing_mode, channel=chosen,
            session_id=target.session_id if target else "", target=target,
            status="unavailable",
            reason=(target.unavailable_reason if target and target.unavailable_reason else f"首选渠道 {chosen} 当前不可用或未获准主动联系"),
        )

    if {"call", "video_call"}.intersection(media) and "call" not in target.capabilities:
        return RouteResolution(
            ok=False, routing_mode=routing_mode, channel=chosen,
            session_id=target.session_id, target=target,
            status="unavailable", reason=f"渠道 {chosen} 不支持原生来电能力",
        )
    return RouteResolution(
        ok=True, routing_mode=routing_mode, channel=chosen,
        session_id=target.session_id, target=target, status="ready",
    )


def evaluate_daily_share(
    *,
    share_source: ShareSource,
    state: OwnerContactState,
    policy: Any,
    tz_name: str,
    sent_today: int,
    now: float,
) -> tuple[bool, str]:
    if not policy.enabled or not getattr(policy, "proactive_contact_enabled", True):
        return False, "proactive_contact_disabled"
    if is_in_quiet_hours(now, tz_name, policy.quiet_hours_start, policy.quiet_hours_end):
        return False, "quiet_hours"
    if policy.max_pulses_per_day > 0 and sent_today >= policy.max_pulses_per_day:
        return False, "daily_pulse_limit"

    unreplied = state.unreplied_daily_shares
    base_backoff = float(getattr(policy, "daily_share_backoff_base_seconds", policy.pulse_cooldown_seconds))
    if state.last_daily_share_at is not None:
        if unreplied > 0 and base_backoff > 0:
            required_wait = min(MAX_BACKOFF_SECONDS, max(float(policy.pulse_cooldown_seconds), base_backoff * (2 ** (unreplied - 1))))
        else:
            required_wait = float(policy.pulse_cooldown_seconds)
        if required_wait > 0 and (now - state.last_daily_share_at) < required_wait:
            return False, "daily_share_backoff"

    if policy.max_unreplied_pulses > 0 and unreplied >= policy.max_unreplied_pulses:
        if share_source == "fresh_news":
            fresh_limit = int(getattr(policy, "daily_share_fresh_max_attempts", 1))
            if fresh_limit > 0 and state.fresh_share_attempts_since_reply < fresh_limit:
                return True, "fresh_news_opportunity"
            return False, "fresh_share_exhausted"
        return False, "unreplied_cap"

    return True, "allowed"
