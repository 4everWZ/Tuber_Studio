"""Deterministic inbound relationship signals and explicit audience privacy commands."""

from __future__ import annotations

import re
from typing import Literal

from ..runtime.models import SemanticEvent

_OPT_OUT_QUOTE_MARKERS_RE = re.compile(r"[「」『』“”‘’\"']")
_OPT_OUT_INDIRECT_RE = re.compile(
    r"(?:他说|她说|TA说|有人说|别人说|评论里?说|朋友说|网友说|假如|如果|比如|举例|例句|开玩笑|试着说|不是让你|别真)"
)
_OPT_OUT_FORGET_RE = re.compile(
    r"^(?:(?:麻烦|请|帮我|希望|以后|从现在起|能不能|可以)\s*)*"
    r"(?:忘了我(?:吧|好吗|行吗)?|忘记我(?:吧|好吗|行吗)?|"
    r"(?:清除|清空|删除|抹掉|取消)(?:对我)?的?记忆|"
    r"(?:请)?(?:别|不要)(?:再)?记住我(?:了|吧)?|"
    r"取消记住我)"
    r"(?:[，,、\s]*(?:谢谢|感谢|拜托了?|好吗|了))*$"
)
_OPT_OUT_REMEMBER_RE = re.compile(
    r"^(?:(?:麻烦|请|帮我|希望|可以)\s*)*"
    r"(?:重新记住我(?:吧|好吗)?|恢复记住我(?:吧|好吗)?|"
    r"再记住我(?:吧|好吗)?|恢复对我的记忆|取消遗忘)"
    r"(?:[，,、\s]*(?:谢谢|感谢|好吗|了))*$"
)


def detect_memory_opt_out_command(text: str) -> Literal["forget", "remember"] | None:
    """Deterministically detect explicit direct opt-out/opt-in memory commands while ignoring quotes/indirect speech."""
    raw = " ".join(str(text or "").split()).strip()
    if not raw or len(raw) > 80:
        return None
    if _OPT_OUT_QUOTE_MARKERS_RE.search(raw) or _OPT_OUT_INDIRECT_RE.search(raw):
        return None
    stripped = re.sub(r"^(?:@\S+\s+)+", "", raw).strip()
    stripped = stripped.rstrip("！!。.~～呀啊吧啦呢嘛")
    stripped = re.sub(r"^(?:麻烦|请|帮我)\s*", "", stripped).strip()
    stripped = stripped.rstrip("！!。.~～呀啊吧啦呢嘛").strip()
    if not stripped or len(stripped) > 48:
        return None
    if _OPT_OUT_FORGET_RE.fullmatch(stripped):
        return "forget"
    if _OPT_OUT_REMEMBER_RE.fullmatch(stripped):
        return "remember"
    return None


def detect_negative_sentiment(text: str) -> int:
    """Detect hostile, toxic, or abusive input in live chat or comments.

    Returns a widened negative signal (-12 or -30) or 0 if neutral/positive.
    """
    text_clean = "".join(text.casefold().split())
    severe = ("去死", "滚出去", "nmsl", "cnm", "傻逼", "弱智", "恶心死了", "垃圾主播", "废物")
    if any(pattern in text_clean for pattern in severe):
        return -30
    mild = (
        "真菜", "好菜", "真下饭", "退订", "取关", "别叫了", "闭嘴", "真无聊", "关播吧",
        "人工智障", "智障", "讨饭",
    )
    if any(pattern in text_clean for pattern in mild):
        return -12
    return 0


def detect_positive_sentiment(text: str) -> int:
    """Detect positive engagement strength for deterministic interaction signals."""
    if detect_negative_sentiment(text) < 0:
        return 0
    stripped = text.strip()
    if len(set(stripped)) <= 1:
        return 0
    text_clean = "".join(stripped.casefold().split())
    warm = ("喜欢", "可爱", "支持", "谢谢", "感谢", "真棒", "太棒", "好听", "厉害", "有趣", "贴心", "辛苦", "宝藏", "神回")
    has_warm = any(pattern in text_clean for pattern in warm)
    if has_warm and (len(stripped) >= 40 or any(k in text_clean for k in ("超喜欢", "太喜欢", "太棒了", "一直支持", "宝藏", "神回"))):
        return 25
    if has_warm or len(stripped) >= 40:
        return 15
    return 5


def _signal_to_semantic_event(
    text: str,
    *,
    source_id: str | None = None,
    delta: int | None = None,
    now: float,
    live: bool = False,
) -> tuple[SemanticEvent | None, int]:
    """Map deterministic text sentiment or explicit delta into a bounded SemanticEvent."""
    if delta is not None:
        score = int(delta)
        if score == 0:
            return None, 0
        if score <= -25:
            ev_type = "HOSTILE_ATTACK"
            conf = 0.95
        elif score < 0:
            ev_type = "TROLL_BAIT"
            conf = 0.85
        elif score >= 20:
            ev_type = "WARM_ACKNOWLEDGEMENT"
            conf = 0.9
        else:
            ev_type = "LIGHT_ENGAGEMENT"
            conf = 0.85
        return (
            SemanticEvent(
                event_type=ev_type,
                confidence=conf,
                evidence="explicit_signal",
                source_id=source_id,
                timestamp=now,
            ),
            score,
        )

    neg = detect_negative_sentiment(text)
    if neg <= -25:
        return (
            SemanticEvent(
                event_type="HOSTILE_ATTACK",
                confidence=0.95,
                evidence="deterministic_severe_negative",
                source_id=source_id,
                timestamp=now,
            ),
            neg,
        )
    if neg < 0:
        return (
            SemanticEvent(
                event_type="TROLL_BAIT",
                confidence=0.85,
                evidence="deterministic_mild_negative",
                source_id=source_id,
                timestamp=now,
            ),
            neg,
        )

    stripped = text.strip()
    if len(stripped) >= 4 and len(set(stripped)) <= 1:
        return (
            SemanticEvent(
                event_type="REPEATED_SPAM",
                confidence=0.85,
                evidence="deterministic_repeated_spam",
                source_id=source_id,
                timestamp=now,
            ),
            -10,
        )

    if live and len(set(stripped)) < 4:
        return None, 0

    pos = detect_positive_sentiment(text)
    if pos >= 25:
        return (
            SemanticEvent(
                event_type="WARM_ACKNOWLEDGEMENT",
                confidence=0.9,
                evidence="deterministic_warm_positive",
                source_id=source_id,
                timestamp=now,
            ),
            pos,
        )
    if pos >= 15:
        return (
            SemanticEvent(
                event_type="WARM_ACKNOWLEDGEMENT",
                confidence=0.82,
                evidence="deterministic_positive",
                source_id=source_id,
                timestamp=now,
            ),
            pos,
        )
    if pos > 0:
        return (
            SemanticEvent(
                event_type="LIGHT_ENGAGEMENT",
                confidence=0.8,
                evidence="deterministic_light_engagement",
                source_id=source_id,
                timestamp=now,
            ),
            pos,
        )
    return None, 0
