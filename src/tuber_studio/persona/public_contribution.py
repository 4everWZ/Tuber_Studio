"""Content-grounded contribution, emotion, and appreciation helpers for public comments.

Keeps structural evaluation grounded in candidate body, source text, confirmed parent,
and verified evidence rather than trusting self-reported flags alone or using word bans.
"""

from __future__ import annotations

import re
import unicodedata

from ..core.expression import _numbers, _shingles, reuses_fragments, same_point, words
from ..core.models import InteractionSignals


def _normalized(text: str) -> str:
    return re.sub(r"[\s\W_]+", "", unicodedata.normalize("NFKC", text or "").casefold())


def parent_item(history) -> dict | None:
    return next((h for h in (history or ()) if isinstance(h, dict) and h.get("parent")), None)


def outgoing_questions(body):
    """Keep actual question clauses rather than relying on an end-of-message flag."""
    return [match.strip()[-180:] for match in re.findall(r"[^，,。！？!?；;\n]+[?？]", body or "") if match.strip()]


def prior_own_questions(history):
    questions = []
    for item in history or ():
        if not isinstance(item, dict) or not (item.get("same_thread") or item.get("parent")):
            continue
        questions.extend(outgoing_questions(item.get("body", "")))
    return list(dict.fromkeys(questions))[:8]


def repeated_outgoing_questions(reply, history):
    previous = prior_own_questions(history)
    return [question for question in outgoing_questions(reply)
            if any(same_point(question, prior) for prior in previous)]


def has_external_evidence(signal: InteractionSignals, text: str) -> bool:
    """True when evidence cites material beyond a substring of the incoming comment."""
    quote = _normalized(signal.evidence)
    return bool(quote and quote not in _normalized(text))


def has_new_measurements(text: str, reference: str = "") -> bool:
    """True when text introduces numeric readings absent from the reference text."""
    current = _numbers(text)
    if not current:
        return False
    return bool(current - (_numbers(reference) if reference else set()))


def effective_contribution_for_fragments(signal: InteractionSignals, text: str, *, familiar: bool, measurements=None) -> str:
    """Ignore a contribution label that merely echoes the source text when checking body fragments."""
    if familiar:
        return ""
    point = signal.contribution.strip()
    if not point:
        return ""
    if same_point(point, text, measurements=measurements):
        return ""
    return point


def body_has_novel_substance(
    reply: str,
    text: str,
    history=(),
    *,
    measurements=None,
) -> bool:
    """Detect whether candidate prose carries substantial content beyond source and parent."""
    reply_words = words(reply)
    if len(reply_words) < 10:
        return False
    if same_point(reply, text, measurements=measurements):
        return False
    if reuses_fragments(reply, text, measurements=measurements):
        return False
    parent = parent_item(history)
    parent_body = str(parent.get("body") or "") if parent else ""
    if parent_body:
        if same_point(reply, parent_body, measurements=measurements):
            return False
        if reuses_fragments(reply, parent_body, measurements=measurements):
            return False
    reply_shingles = _shingles(reply_words)
    if not reply_shingles:
        return False
    known_shingles = _shingles(words(text))
    if parent_body:
        known_shingles |= _shingles(words(parent_body))
    novel_shingles = reply_shingles - known_shingles
    novel_ratio = len(novel_shingles) / len(reply_shingles)
    if len(novel_shingles) >= 8 and novel_ratio >= 0.45:
        return True
    if has_new_measurements(reply, f"{text} {parent_body}") and len(novel_shingles) >= 5:
        return True
    return False


def source_shifts_from_parent(text: str, history=()) -> bool:
    """True when a direct reply introduces substantial new context distinct from our confirmed parent."""
    source_words = words(text)
    if len(source_words) < 12:
        return False
    parent = parent_item(history)
    parent_body = str(parent.get("body") or "") if parent else ""
    if not parent_body:
        return False
    if same_point(text, parent_body) or reuses_fragments(text, parent_body):
        return False
    source_shingles = _shingles(source_words)
    parent_shingles = _shingles(words(parent_body))
    novel = source_shingles - parent_shingles
    return len(novel) >= 10 and (len(novel) / max(len(source_shingles), 1)) >= 0.65


def effective_emotion_changed(
    signal: InteractionSignals,
    *,
    resource: str,
    has_parent: bool,
    familiar: bool,
    independent: bool,
    question: bool,
    correction: bool,
    prior_pending: bool,
    verified_review: bool = False,
) -> bool:
    """Distinguish substantive emotion shifts from courtesy mood tags under a confirmed parent."""
    if not signal.emotion_changed:
        return False
    if not resource or familiar or question or correction or prior_pending or verified_review:
        return True
    if not has_parent:
        return True
    # Under a confirmed parent, a non-novel acknowledgement or explicit novelty=False
    # without independent verification is treated as a courtesy/mood reaction, not a reopen trigger.
    if signal.acknowledgement is True and not independent:
        return False
    if signal.novelty is False and not independent:
        return False
    return True


def needs_contribution_review(
    signal: InteractionSignals,
    *,
    proposed: str,
    reply: str,
    text: str,
    history,
    has_parent: bool,
    familiar: bool,
    uninvited: bool,
    addressed: bool,
    previous: dict,
    previously_closed: bool,
    question: bool,
    correction: bool,
    phatic_followup: bool,
    prior_pending: bool,
    addition: bool,
    independent: bool,
    echo: bool,
    measurements=None,
    is_ack_text: bool = False,
    is_ack_reply: bool = False,
    parent_like_basis: bool = False,
) -> bool:
    """Targeted trigger for bounded single independent review without reviewing every turn."""
    if signal.relevant is False or signal.desire == 0:
        return False
    if proposed == "like":
        # Only review a confirmed-parent like that passed deterministic guards yet lacks
        # clear independent novelty/measurement backing (or claims novelty + emotion_changed).
        parent = parent_item(history)
        parent_body = str(parent.get("body") or "") if parent else ""
        if not (has_parent and not familiar and parent_like_basis):
            return False
        if question or correction or prior_pending or has_new_measurements(text, parent_body):
            return False
        if signal.acknowledgement is True or signal.novelty is False or phatic_followup:
            return False
        return bool(
            (signal.emotion_changed and signal.novelty is True)
            or (signal.novelty is None and not signal.emotion_changed)
        )
    if proposed not in ("reply", "reply_meme"):
        return False
    if is_ack_text or is_ack_reply or echo:
        return False
    if signal.acknowledgement is True and not independent and not (uninvited and question):
        return False
    if phatic_followup and not (question or correction or prior_pending):
        return False

    # 1. Stranger under a confirmed parent claiming emotion_changed without external evidence:
    #    separates mutual-praise mood lifts from genuine distress/setback disclosures.
    if (
        has_parent
        and not familiar
        and signal.emotion_changed
        and not (question or correction or prior_pending)
        and not has_external_evidence(signal, text)
    ):
        return True

    # 2. Candidate prose carries concrete novel substance, while model metadata is missing
    #    novelty or echoed source text in contribution (or missed emotion_changed on a shift).
    if not independent and body_has_novel_substance(reply, text, history, measurements=measurements):
        if uninvited:
            if question:
                return True
            if signal.novelty is None and (signal.contribution.strip() or signal.evidence.strip()):
                return True
            if signal.novelty is True:
                return True
        elif addressed and (previous or has_parent):
            if signal.novelty is None or signal.novelty is True:
                return True
            if not previously_closed and source_shifts_from_parent(text, history):
                return True
    return False


def _echoes_parent_quote(quote: str, parent_body: str) -> bool:
    """True when the liked quotation merely recycles wording from our own confirmed parent."""
    if not quote or not parent_body or has_new_measurements(quote, parent_body):
        return False
    q_words, p_words = words(quote), words(parent_body)
    if not q_words or not p_words:
        return False
    if q_words in p_words:
        return True
    q_shingles = _shingles(q_words)
    if not q_shingles:
        return False
    overlap = len(q_shingles & _shingles(p_words))
    return overlap >= 3 and (overlap / len(q_shingles)) >= 0.55


def public_like_block_reason(
    signal: InteractionSignals,
    *,
    target_text: str,
    history,
    has_parent: bool,
    uninvited: bool,
    reaction_text,
    question: bool,
    correction: bool,
    independent: bool,
    phatic_followup: bool,
    is_ack_target: bool,
    fresh: bool,
) -> str:
    """Structural guards preventing courtesy/reciprocal-praise likes while preserving specific likes."""
    parent = parent_item(history) if (has_parent and reaction_text is None) else None
    parent_body = str(parent.get("body") or "") if parent else ""
    if parent is not None:
        if not (question or correction):
            if signal.acknowledgement is True and not has_external_evidence(signal, target_text):
                return "顺着父评附和无需额外点赞"
            if signal.novelty is False:
                return "顺着父评且无新意内容无需额外点赞"
            if phatic_followup and not independent:
                return "顺着父评泛泛反问无需额外点赞"
            if parent_body and not has_new_measurements(target_text, parent_body) and (
                same_point(target_text, parent_body)
                or reuses_fragments(target_text, parent_body)
                or _echoes_parent_quote(signal.appreciation_quote, parent_body)
            ):
                return "复述父评观点无需额外点赞"
            if signal.emotion_changed and signal.novelty is not True:
                return "顺着父评的情绪附和无需额外点赞"
    if (
        uninvited
        and not (question or correction)
        and (signal.novelty is False or signal.acknowledgement is True)
    ):
        return "普通讨论中的附和或无新意内容无需额外点赞"
    if is_ack_target and not fresh:
        return "简短附和无需额外点赞"
    return ""


def build_review_payload(
    *,
    proposed: str,
    reply: str,
    signal: InteractionSignals,
    text: str,
    public_context: dict,
    reaction_text=None,
    source_materials=None,
) -> dict:
    """Build bounded review input from candidate prose/appreciation, source text, and public context."""
    if proposed == "like":
        source_text = reaction_text if reaction_text is not None else text
        return {
            "candidate_action": "like",
            "source_text": source_text,
            "candidate_reply": "",
            "proposed_appreciation": signal.appreciation,
            "appreciation_quote": signal.appreciation_quote,
            "source_evidence": signal.evidence,
            "public_context": public_context,
        }
    return {
        "source_text": text,
        "candidate_reply": reply,
        "proposed_contribution": signal.contribution,
        "source_evidence": signal.evidence,
        "public_context": public_context,
        **({"available_source_materials": source_materials} if source_materials is not None else {}),
    }
