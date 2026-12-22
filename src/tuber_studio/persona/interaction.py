"""A turn-level policy shared by public threads, private channels and speech.

Private turns retain only opaque scope keys, control signals and action decisions.
A decision never means delivery and cannot settle a platform action or a promise.
"""

from __future__ import annotations

import re

from pydantic import Field

from ..core.expression import (
    ambiguous_overlap,
    repeated_expression,
    reported_measurements,
    reuses_fragments,
    same_point,
)
from ..core.interaction import Outcome
from ..core.models import InteractionSignals, StrictModel
from .interaction_ledger import DecisionLedger, _key, bound_public_proposal, public_proposal
from .interaction_questions import (
    _QUESTION,
    _accepts_declared_pending,
    _ack,
    _clauses,
    _is_substantive_question,
    _normalized,
    _text_question_kind,
)
from .memory.relationships import is_familiar
from .public_contribution import (
    body_has_novel_substance,
    build_review_payload,
    effective_contribution_for_fragments,
    effective_emotion_changed,
    has_external_evidence,
    needs_contribution_review,
    prior_own_questions,
    public_like_block_reason,
    repeated_outgoing_questions,
    source_shifts_from_parent,
)

_CORRECTION_TEXT = re.compile(
    r"(?:写反|说反|记反|搞反|弄反|看反|写错|说错|记错|算错|标错|弄错|搞错|看错)了?|"
    r"其实(?:是|应该)|实际(?:上是|为)|应该(?:先|是)|不是.{1,16}(?:而是|是)"
)
_WARY_TIERS = frozenset({"HOSTILE", "WARY"})


def _is_wary(relationship) -> bool:
    if isinstance(relationship, dict):
        raw_tier = str(relationship.get("tier") or "").strip().upper()
        if raw_tier:
            return raw_tier in _WARY_TIERS
    elif isinstance(relationship, str):
        return relationship.strip().upper() in _WARY_TIERS
    return False


def _is_correction(signal: InteractionSignals, text: str, *, addressed: bool) -> bool:
    if _ack(text) or signal.relevant is False:
        return False
    if _text_question_kind(text) == "phatic" and len(_clauses(text)) == 1:
        return False
    if signal.correction:
        return bool(addressed or signal.contribution.strip() or signal.evidence.strip())
    return bool(
        signal.novelty is True
        and signal.contribution.strip()
        and signal.evidence.strip()
        and _CORRECTION_TEXT.search(text)
    )


class PublicContributionReview(StrictModel):
    supported: bool
    reason: str = Field(min_length=1, max_length=180)


PUBLIC_CONTRIBUTION_REVIEW = (
    "以拟回复正文或点赞对象与原文证据为准，独立复核是否带来具体解答、新观点、笑点或有意义的进展。"
    "对照已送达的父评和对方原话：不要因概要复述原话而误杀有效解答，也不要放过复述、无依据断言、沿同一笑点换比喻或顺着父评互相捧场。"
    "被夸后的礼貌回夸、开心或顺带的通用叮嘱不构成新进展。对照本楼已问的问题，看本次是否补充了实际进展，"
    "仍缺关键参数时可继续讨论。从实际已读材料区分亲自观看、对方转述与有条件的推测。"
    "判断删去这句后，对方会错过什么。把对方的结论说成自己的体会、补一句泛泛的认同或换种说法继续同一个梗，都不算新进展。"
    "保留真实解答、纠错、共同经历、真正的笑点转折和受挫倾诉。只判定原稿，不改稿。"
)


def _continuation(
    signal,
    text,
    history,
    relationship,
    pending,
    *,
    correction=False,
    substantive_question=False,
    emotion_changed=None,
):
    """A confirmed parent distinguishes reciprocal riffing from a fresh contribution elsewhere."""
    parent = next((h for h in history if isinstance(h, dict) and h.get("parent")), None)
    effective_emotion = signal.emotion_changed if emotion_changed is None else bool(emotion_changed)
    if (not parent or pending or signal.resolved or correction or substantive_question
            or effective_emotion or is_familiar(relationship)):
        return ""
    pattern = _normalized(signal.expression_pattern)
    same_form = bool(pattern and pattern == _normalized(parent.get("expression_pattern")))
    # A self-declared novelty flag is not independent corroboration of an acknowledgement.
    quote = _normalized(signal.evidence)
    if signal.acknowledgement and signal.novelty is False and (not quote or quote in _normalized(text)):
        return "close"
    if signal.acknowledgement and same_form and (not quote or quote in _normalized(text)):
        return "close"
    return "review" if same_form or signal.acknowledgement else ""


def public_appreciation(signals, target_text):
    """An explicit, non-tautological reason and an exact quotation of the item being liked."""
    signal = InteractionSignals.model_validate(signals or {})
    reason = signal.appreciation.strip()
    quote = signal.appreciation_quote.strip()
    if (
        reason
        and quote
        and quote in target_text
        and not _ack(quote)
        and _normalized(reason) != _normalized(quote)
        and not same_point(reason, quote)
    ):
        return reason
    return ""


def public_disapproval(signals, target_text):
    """An explicit, non-tautological reason and an exact quotation of the item being disliked."""
    signal = InteractionSignals.model_validate(signals or {})
    reason = signal.disapproval.strip()
    quote = signal.disapproval_quote.strip()
    if reason and quote and quote in target_text and _normalized(reason) != _normalized(quote):
        return reason
    return ""


class Interaction:
    """Decide using the authorized turn. Transport and delivery belong to the caller."""

    proposal = staticmethod(public_proposal)
    bound_proposal = staticmethod(bound_public_proposal)

    def __init__(self, store):
        self.ledger = DecisionLedger(store)

    def records(self, account, character, limit=40):
        return self.ledger.records(account, character, limit)

    def topic_links(self, *, channel, account, character, thread, sources):
        identities = {
            self.event_id(channel=channel, account=account, character=character,
                          thread=thread, actor=actor, event=event): source
            for source, actor, event in sources
        }
        links = self.ledger.topic_links(account, character, identities)
        return {identities[key]: value for key, value in links.items()}

    def confirm(self, identity, *, public_body=""):
        self.ledger.confirm(identity, public_body)

    def replace_proposal(self, identity, previous_text, text, signals, *, account, character):
        self.ledger.replace_proposal(identity, previous_text, text, InteractionSignals.model_validate(signals or {}),
                                     account=account, character=character)

    @staticmethod
    def event_id(*, channel, account, character, thread, actor, event, **_):
        return _key(_key(channel, account, character, thread, actor), event)

    def context(
        self,
        *,
        channel,
        account,
        character,
        thread,
        actor,
        addressed=True,
        pending=False,
        relationship=None,
        world=None,
        allowed=("reply",),
        participation=None,
        history=(),
        resource="",
        exclude_decision="",
        **_,
    ):
        """Only authorized public points may be recalled across discussion threads."""
        pair = _key(channel, account, character, thread, actor)
        last = self.ledger.last(pair, excluding=exclude_decision)
        silence_streak = self.ledger.silence_streak(pair, excluding=exclude_decision)
        relation = relationship or {}
        state = world or {}
        habits = self.ledger.habits(account, character)
        questions = prior_own_questions(history) if resource else []
        return {
            **({"recent_style_counts": habits} if habits else {}),
            **({"recent_own_questions": questions} if questions else {}),
            "addressed": bool(addressed),
            "participation": participation or ("direct" if addressed else "unknown"),
            **(
                {
                    "spoken_points": [
                        {
                            "point": item.get("contribution") or item["body"][:140],
                            "pattern": item.get("expression_pattern") or "",
                            "scope": (
                                "parent" if item.get("parent") else
                                "same_thread" if item.get("same_thread") else
                                "other_work" if item.get("cross_resource") else "public"
                            ),
                            **({"parent": True} if item.get("parent") else {}),
                            "excerpt": item["body"][-60:],
                        }
                        for item in history[:8]
                        if isinstance(item, dict) and item.get("body")
                    ]
                }
                if resource and history
                else {}
            ),
            "pending": bool(pending or self.ledger.has_pending(pair, excluding=exclude_decision)),
            "previously_closed": last.get("action") in {"silence", "meme", "like", "dislike"},
            **({"prior_silence_count": silence_streak} if silence_streak else {}),
            "relationship_stage": relation.get("stage", "") if isinstance(relation, dict) else "",
            **(
                {"relationship_tier": relation["tier"]}
                if isinstance(relation, dict) and relation.get("tier")
                else {}
            ),
            **(
                {"relationship_cues": list(relation["cues"][:4])}
                if isinstance(relation, dict) and relation.get("cues")
                else {}
            ),
            **(
                {"current_emotion": relation["current_emotion"]}
                if isinstance(relation, dict) and relation.get("current_emotion")
                else {}
            ),
            **(
                {"expression_desire": state["expression_desire"]}
                if isinstance(state, dict) and "expression_desire" in state
                else {}
            ),
            "available_actions": sorted(set(allowed) | {"silence"}),
        }

    def should_listen(self, *, text, **turn):
        """Avoid spinning up a second work response to a bare voice acknowledgement."""
        return _ack(text) and not _QUESTION.search(text) and not self.context(**turn)["pending"]

    def cached_review(self, decision, reply):
        """Read-only lookup of a persisted independent review for pre-send revalidation."""
        store = self.ledger.store
        if not decision or store is None:
            return None
        if not (
            getattr(store, "_interaction_ready", False)
            or store.one("SELECT 1 FROM sqlite_master WHERE type='table' AND name='interaction_reviews'")
        ):
            return None
        candidates = [_key(decision, reply)]
        stripped = (reply or "").strip()
        if stripped != reply:
            candidates.append(_key(decision, stripped))
        for identity in candidates:
            row = store.one("SELECT result FROM interaction_reviews WHERE id=?", (identity,))
            if row is not None:
                if row["result"]:
                    return PublicContributionReview.model_validate_json(row["result"])
                return PublicContributionReview(supported=False, reason="独立复核未完成，本次暂缓回应")
        return None

    def review_needed(self, *, proposed, reply, signals=None, exclude_decision="", **turn):
        """Only doubtful public contributions or unverified parent-reply likes need one bounded check."""
        signal = InteractionSignals.model_validate(signals or {})
        resource = turn.get("resource")
        participation = turn.get("participation")
        if not resource or not participation or proposed not in ("reply", "reply_meme", "like"):
            return False
        if proposed in ("reply", "reply_meme") and (not (reply or "").strip() or participation == "third_party"):
            return False
        if proposed not in set(turn.get("allowed", ("reply",))):
            return False
        desire = signal.desire
        world = turn.get("world")
        if desire is None and isinstance(world, dict):
            desire = world.get("expression_desire")
        if signal.relevant is False or desire == 0:
            return False
        context = self.context(**turn, exclude_decision=exclude_decision)
        history = turn.get("history", ())
        pair = _key(turn["channel"], turn["account"], turn["character"], turn["thread"], turn["actor"])
        previous = self.ledger.last(pair, excluding=exclude_decision)
        has_parent = any(isinstance(h, dict) and h.get("parent") for h in history)
        has_exchange = bool(previous or has_parent or history)
        addressed = participation in ("direct", "own")
        uninvited = participation in ("discussion", "unknown")
        familiar = is_familiar(turn.get("relationship"))
        wary = _is_wary(turn.get("relationship"))
        text = turn["text"]
        phatic_followup = _text_question_kind(text, history=history) == "phatic"
        correction = _is_correction(signal, text, addressed=addressed)
        prior_pending = bool(context["pending"])
        substantive_question = _is_substantive_question(
            text,
            signal,
            has_exchange=has_exchange,
            previously_closed=context["previously_closed"],
            correction=correction,
            prior_pending=prior_pending,
            history=history,
            public=True,
            has_thread_exchange=bool(previous or has_parent),
        )
        if proposed == "like":
            if turn.get("reaction_text") is not None:
                return False
            appreciation = public_appreciation(signal, text)
            if not appreciation:
                return False
            if public_like_block_reason(
                signal,
                target_text=text,
                history=history,
                has_parent=has_parent,
                uninvited=uninvited,
                reaction_text=None,
                question=substantive_question,
                correction=correction,
                independent=False,
                phatic_followup=phatic_followup,
                is_ack_target=_ack(text),
                fresh=bool(substantive_question or correction or signal.novelty is True),
            ):
                return False
            return needs_contribution_review(
                signal,
                proposed="like",
                reply="",
                text=text,
                history=history,
                has_parent=has_parent,
                familiar=familiar,
                uninvited=uninvited,
                addressed=addressed,
                previous=previous,
                previously_closed=context["previously_closed"],
                question=substantive_question,
                correction=correction,
                phatic_followup=phatic_followup,
                prior_pending=prior_pending,
                addition=False,
                independent=False,
                echo=False,
                parent_like_basis=True,
            )
        measurements = reported_measurements(reply, signal)
        if repeated_expression(reply, signal, history):
            return False
        if repeated_outgoing_questions(reply, history):
            return True
        # A completion flag is a claim about the proposed response, not evidence
        # that a genuine question has already been answered.
        disputed_question = signal.question is True and not phatic_followup and not (has_parent or previous)
        if (uninvited and (substantive_question or disputed_question) and signal.novelty is not True
                and not same_point(reply, text, measurements=measurements)
                and body_has_novel_substance(reply, text, history, measurements=measurements)):
            return True
        # A first, specific reaction to a personal invitation may be valuable
        # even when the writer marked it as an acknowledgement. Verify it
        # against the observed work before considering it an independent reply.
        if (turn.get("personal_invitation") and participation == "direct"
                and not (previous or has_parent or substantive_question or correction or prior_pending)
                and signal.acknowledgement is True and signal.novelty is not True):
            return True
        material = turn.get("source_materials")
        if (material is not None and correction and not material.get("video_segments") and not material.get("attachments")
                and body_has_novel_substance(reply, text, history, measurements=measurements)):
            return True
        echo = not correction and same_point(reply, text, measurements=measurements)
        addition = bool(
            signal.contribution.strip()
            and (correction or not same_point(signal.contribution, text, measurements=measurements))
            and not echo
        )
        independent = (addition and signal.novelty is True) or (
            correction and bool(signal.contribution.strip() or signal.evidence.strip() or addressed)
        )
        if wary and uninvited and not (correction or prior_pending) and (desire is None or desire < 0.5):
            return False
        if (
            wary
            and context["previously_closed"]
            and not (substantive_question or correction or prior_pending or (desire is not None and desire >= 0.7))
        ):
            return False
        if (
            (uninvited or (has_parent and not (substantive_question or (signal.emotion_changed and familiar) or familiar)))
            and not (prior_pending or correction)
            and reuses_fragments(
                reply,
                text,
                measurements=measurements,
                contribution=effective_contribution_for_fragments(signal, text, familiar=familiar, measurements=measurements),
            )
        ):
            return False
        if (uninvited and independent and signal.acknowledgement is True
                and not (substantive_question or correction or prior_pending or has_external_evidence(signal, text))):
            return True
        # Incoming direct replies can refer to a parent outside the local receipt window.
        # A conflicting mood label alone neither proves distress nor authorizes a reply.
        if (participation == "direct" and signal.acknowledgement is True
                and signal.novelty is False and signal.emotion_changed
                and not (substantive_question or correction or prior_pending)):
            return bool(
                signal.evidence.strip() and signal.contribution.strip()
                and (not has_parent or source_shifts_from_parent(text, history))
                and body_has_novel_substance(reply, text, history, measurements=measurements)
            )
        emotion_changed = effective_emotion_changed(
            signal,
            resource=resource,
            has_parent=has_parent,
            familiar=familiar,
            independent=independent,
            question=substantive_question,
            correction=correction,
            prior_pending=prior_pending,
        )
        # Judge a recurring exchange against delivered turns before accepting
        # self-reported novelty, familiarity, or a change of mood as a new reason.
        if (has_parent and not (substantive_question or correction or prior_pending or echo)
                and any(isinstance(h, dict) and h.get("same_thread") and not h.get("parent") for h in history)
                and not has_external_evidence(signal, text)
                and (independent or emotion_changed)):
            return True
        if (
            signal.resolved
            or prior_pending
            or (correction and (addressed or signal.evidence.strip()))
            or (emotion_changed and familiar)
            or (addressed and substantive_question)
            or (addressed and signal.pending and independent and not signal.acknowledgement)
        ):
            return False
        followup = _continuation(
            signal,
            text,
            history,
            turn.get("relationship"),
            context["pending"],
            correction=correction,
            substantive_question=substantive_question,
            emotion_changed=emotion_changed,
        )
        if followup:
            return followup == "review" and independent
        if needs_contribution_review(
            signal,
            proposed=proposed,
            reply=reply,
            text=text,
            history=history,
            has_parent=has_parent,
            familiar=familiar,
            uninvited=uninvited,
            addressed=addressed,
            previous=previous,
            previously_closed=context["previously_closed"],
            question=substantive_question,
            correction=correction,
            phatic_followup=phatic_followup,
            prior_pending=prior_pending,
            addition=addition,
            independent=independent,
            echo=echo,
            measurements=measurements,
            is_ack_text=_ack(text),
            is_ack_reply=_ack(reply),
        ):
            return True
        if not signal.novelty or not signal.contribution:
            return False
        if echo or reuses_fragments(
            reply,
            text,
            measurements=measurements,
            contribution=effective_contribution_for_fragments(signal, text, familiar=familiar, measurements=measurements),
        ):
            return False  # The ordinary policy already has sufficient evidence to decline.
        overlap = ambiguous_overlap(reply, text, signal.contribution) or any(
            isinstance(old, dict) and ambiguous_overlap(reply, old.get("body", ""), signal.contribution)
            for old in history
        )
        uncorroborated_parent_reply = (
            has_parent
            and not familiar
            and not has_external_evidence(signal, text)
        )
        if not overlap and not uncorroborated_parent_reply and not (context["previously_closed"] and not signal.evidence):
            return False
        return True

    async def review_public_contribution(self, reviewer, *, proposed, reply, signals=None, exclude_decision="", **turn):
        if not self.review_needed(
            proposed=proposed, reply=reply, signals=signals, exclude_decision=exclude_decision, **turn
        ):
            return None
        signal = InteractionSignals.model_validate(signals or {})
        persist = self.ledger.store is not None and not turn.get("preview") and bool(turn.get("event"))
        review_subject = (
            reply
            if proposed in ("reply", "reply_meme")
            else f"{proposed}:{signal.appreciation.strip()}:{signal.appreciation_quote.strip()}"
        )
        identity = _key(self.event_id(**turn), review_subject)
        interrupted = PublicContributionReview(supported=False, reason="独立复核未完成，本次暂缓回应")
        if persist:
            start, existing = self.ledger.begin_review(identity)
            if not start:
                return PublicContributionReview.model_validate_json(existing) if existing else interrupted
        data = build_review_payload(
            proposed=proposed,
            reply=reply,
            signal=signal,
            text=turn["text"],
            public_context=self.context(**turn, exclude_decision=exclude_decision),
            reaction_text=turn.get("reaction_text"),
            source_materials=turn.get("source_materials"),
        )
        if turn.get("personal_invitation") and proposed in ("reply", "reply_meme"):
            data["personal_invitation"] = (
                "搭档主动邀请一起看。针对实际读到的具体细节表达自己的感受也有交流价值，"
                "不要求知识增量。空泛附和、催对方解释为什么提及、替对方猜动机或重复接话仍不通过。"
            )
        try:
            result = PublicContributionReview.model_validate(await reviewer(data))
        except Exception:
            result = interrupted
        if persist:
            self.ledger.finish_review(identity, result.model_dump_json())
        return result

    def decide(
        self,
        *,
        channel,
        account,
        character,
        thread,
        actor,
        event,
        text,
        proposed="reply",
        reply="",
        allowed=("reply",),
        addressed=True,
        relationship=None,
        world=None,
        signals=None,
        pending=False,
        history=(),
        participation=None,
        resource="",
        reaction_text=None,
        review=None,
        personal_invitation=False,
        exclude_decision="",
        preview=False,
        defer=False,
    ) -> Outcome:
        signal = InteractionSignals.model_validate(signals or {})
        pair = _key(channel, account, character, thread, actor)
        identity = self.event_id(
            channel=channel, account=account, character=character, thread=thread, actor=actor, event=event
        )
        incoming = _key(_normalized(text) or text.strip())
        persist = self.ledger.store is not None and not preview and bool(event)
        with self.ledger.transaction(write=persist):
            if persist and self.ledger.exists(identity):
                return Outcome(id=identity, action="silence", reason="同一来源已处理", duplicate=True)
            public = bool(resource)
            topic = _key(_normalized(signal.topic)) if signal.topic.strip() else ""
            previous = self.ledger.last(pair, excluding=exclude_decision)
            last = self.ledger.last(pair, topic, excluding=exclude_decision) if topic and topic != previous.get("topic") else previous
            topic = topic or last.get("topic") or _key(pair)
            prior = self.ledger.has_pending(pair, topic, excluding=exclude_decision)
            prior_pending = bool(prior or pending)
            if participation:
                addressed = participation in ("direct", "own")
            uninvited = participation in ("discussion", "unknown")
            speech = proposed in ("reply", "reply_meme")
            previously_closed = previous.get("action") in ("silence", "like", "dislike", "meme")
            has_parent = any(isinstance(h, dict) and h.get("parent") for h in history)
            has_thread_exchange = bool(previous or has_parent)
            has_exchange = bool(has_thread_exchange or history)
            phatic_followup = _text_question_kind(text, history=history) == "phatic"
            correction = _is_correction(signal, text, addressed=addressed)
            familiar = is_familiar(relationship)
            wary = _is_wary(relationship)
            desire = signal.desire
            if desire is None and isinstance(world, dict):
                desire = world.get("expression_desire")
            duplicate_point = repeated_expression(reply, signal, history) if resource and speech else ""
            measurements = reported_measurements(reply, signal) if resource and speech else None
            echo = resource and speech and not correction and same_point(reply, text, measurements=measurements)
            addition = bool(
                signal.contribution.strip()
                and (correction or not same_point(signal.contribution, text, measurements=measurements))
                and not echo
            )
            independent = (addition and signal.novelty is True) or (correction and bool(signal.contribution.strip() or signal.evidence.strip() or addressed))
            verified_contribution = bool(
                review is not None
                and review.supported
                and resource
                and speech
                and not echo
                and not duplicate_point
                and signal.relevant is not False
                and desire != 0
            )
            effective_independent = independent or verified_contribution
            question = _is_substantive_question(
                text,
                signal,
                has_exchange=has_exchange,
                previously_closed=previously_closed,
                correction=correction,
                prior_pending=prior_pending,
                history=history,
                public=public,
                has_thread_exchange=has_thread_exchange,
            )
            emotion_changed = effective_emotion_changed(
                signal,
                resource=resource,
                has_parent=has_parent,
                familiar=familiar,
                independent=effective_independent,
                question=question,
                correction=correction,
                prior_pending=prior_pending,
                verified_review=verified_contribution,
            )
            rephrased_followup = bool(
                not (prior_pending or correction or emotion_changed or question)
                and (
                    (phatic_followup and has_exchange and not effective_independent)
                    or (previously_closed and signal.novelty is False and not effective_independent)
                )
            )
            ack = signal.acknowledgement if signal.acknowledgement is not None else _ack(text)
            repeated = last.get("incoming") == incoming or any(
                isinstance(old, str) and old and _normalized(old) and _normalized(old) == _normalized(text)
                for old in history or ()
            )
            fresh = question or correction or emotion_changed or signal.novelty is True or verified_contribution
            resolved_by_silence = proposed == "silence" and signal.resolved and not signal.pending and not pending
            prior_outstanding = bool(
                pending or (prior and not resolved_by_silence and (defer or not signal.resolved))
            )
            declared_pending = _accepts_declared_pending(
                signal,
                public=public,
                addressed=addressed,
                previously_closed=previously_closed,
                fresh=fresh,
                independent=effective_independent,
                correction=correction,
                phatic_followup=phatic_followup,
                ack=ack,
                emotion_changed=emotion_changed,
                desire=desire,
            )
            outstanding = bool(prior_outstanding or declared_pending)
            reason = "有新的问题、纠错或变化" if fresh else "结合当前关系和话题继续"
            if personal_invitation and verified_contribution and not independent:
                reason = "主动分享作品后，有具体感受想告诉搭档"
            choice = proposed
            target_text = text if reaction_text is None else reaction_text
            appreciation = public_appreciation(signal, target_text) if proposed == "like" else ""
            disapproval = public_disapproval(signal, target_text) if proposed == "dislike" else ""
            like_block_reason = (
                public_like_block_reason(
                    signal,
                    target_text=target_text,
                    history=history,
                    has_parent=has_parent,
                    uninvited=uninvited,
                    reaction_text=reaction_text,
                    question=question,
                    correction=correction,
                    independent=effective_independent,
                    phatic_followup=phatic_followup,
                    is_ack_target=_ack(target_text),
                    fresh=fresh,
                )
                if proposed == "like" and resource and participation
                else ""
            )
            followup = (
                _continuation(
                    signal,
                    text,
                    history,
                    relationship,
                    outstanding,
                    correction=correction,
                    substantive_question=question,
                    emotion_changed=emotion_changed,
                )
                if resource and participation == "direct" and reaction_text is None
                else ""
            )
            if proposed == "silence":
                reason = "还有待跟进的事项，本次先听" if outstanding else "本次自然收尾"
            elif proposed not in set(allowed):
                choice, reason = "silence", "当前账号或位置未授权该动作"
            elif (
                resource and participation == "direct" and (speech or proposed == "like")
                and signal.acknowledgement is True and signal.novelty is False
                and not (effective_independent or prior_pending or question or correction)
            ):
                # A verified direct response need not have a locally confirmed parent receipt.
                choice, reason = "silence", "只有礼貌回应，无需继续附和或点赞"
            elif followup == "close" and (speech or proposed in ("like", "dislike")):
                choice, reason = "silence", "已回应过同一表达，当前只是顺着对方继续附和"
            elif (proposed == "like" and resource and participation
                  and not appreciation):
                choice, reason = "silence", "没有独立、可定位的点赞依据"
            elif proposed == "like" and participation and (desire == 0 or signal.relevant is False):
                choice, reason = "silence", "本次没有认可意愿或与目标无关"
            elif like_block_reason:
                choice, reason = "silence", like_block_reason
            elif (proposed == "dislike" and resource and participation
                  and not disapproval):
                choice, reason = "silence", "没有独立、可定位的点踩依据"
            elif proposed == "dislike" and participation and (desire == 0 or signal.relevant is False):
                choice, reason = "silence", "本次没有反对意愿或与目标无关"
            elif proposed == "dislike" and resource and participation and _ack(target_text) and not fresh:
                choice, reason = "silence", "简短附和无需额外点踩"
            elif (speech or proposed == "like") and review is not None and not review.supported:
                choice, reason = "silence", review.reason
            elif duplicate_point:
                choice, reason = "silence", duplicate_point
            elif speech and participation == "third_party":
                choice, reason = "silence", "对方在与别人交谈"
            elif speech and participation and (signal.relevant is False or desire == 0):
                choice, reason = "silence", "与当前话题无关" if signal.relevant is False else "本次没有表达意愿"
            elif speech and rephrased_followup:
                choice, reason = "silence", "本楼话题已收尾，换词追问无需再接"
            elif speech and wary and uninvited and not (correction or prior or pending) and (desire is None or desire < 0.5):
                choice, reason = "silence", "结合既往摩擦，本次暂不主动介入"
            elif (
                speech and wary and previously_closed
                and not (question or correction or prior or pending or (desire is not None and desire >= 0.7))
            ):
                choice, reason = "silence", "结合既往摩擦且话题已收尾，本次保持沉默"
            elif (
                speech
                and (uninvited or (has_parent and not (question or emotion_changed or familiar)))
                and not (prior or pending or correction)
                and reuses_fragments(
                    reply, text, measurements=measurements,
                    contribution=effective_contribution_for_fragments(
                        signal, text, familiar=familiar, measurements=measurements,
                    ),
                )
            ):
                choice, reason = "silence", "复述了原评论的多个片段，未见独立补充"
            elif (
                speech
                and uninvited
                and not (
                    effective_independent
                    or prior
                    or pending
                    or (familiar and signal.relevant is True and emotion_changed and addition)
                )
            ):
                choice, reason = "silence", (
                    "未说明补充是否有新意" if addition and signal.novelty is None
                    else "普通讨论中没有独立补充"
                )
            elif (
                not addressed
                and not (uninvited and effective_independent)
                and proposed not in ("like", "dislike")
                and (
                    signal.relevant is False
                    or (
                        signal.relevant is not True
                        and not outstanding
                        and not emotion_changed
                        and not (signal.novelty is True and familiar and desire and desire > 0)
                    )
                )
            ):
                choice, reason = "silence", "未指向自己，暂不插话"
            elif not fresh and ack and _ack(reply) and proposed in ("reply", "reply_meme"):
                choice, reason = "silence", "相互附和没有推进话题"
            elif (
                speech and resource and addressed and not (question or correction or outstanding or emotion_changed)
                and (echo or ((previous or has_parent) and not effective_independent))
            ):
                # A new topic label alone cannot reopen a closed exchange. Initial direct
                # contact and real questions can still be answered without annotations.
                choice, reason = "silence", "本楼没有新的问题、补充或情绪变化"
            elif proposed in ("reply", "reply_meme") and not reply.strip():
                choice, reason = "silence", "没有可发送的正文"
            elif (
                not outstanding
                and not fresh
                and (repeated or (ack or signal.novelty is False) and last.get("action") in ("like", "dislike", "meme"))
            ):
                choice, reason = "silence", "同一话题没有新进展"
            elif (
                not outstanding
                and not fresh
                and proposed in ("reply", "reply_meme")
                and (ack or signal.novelty is False or desire == 0)
            ):
                choice, reason = "silence", "已收到对方的回应，无需再接一句"
            elif proposed == "like" and resource and participation:
                reason = appreciation
            elif proposed == "dislike" and resource and participation:
                reason = disapproval
            elif proposed == "dislike":
                reason = "用点踩表达反对"
            elif proposed in ("like", "meme"):
                reason = "用轻量回应收尾"
            elif outstanding:
                reason = "继续处理未答问题或约定"
            # Never mark a proposed action as delivered. A substantive question that received
            # no answer stays visible on later turns. Bare follow-ups in closed exchanges do
            # not fabricate pending obligations. Only an explicit resolution clears prior obligations.
            answers = choice in ("reply", "reply_meme")
            accepted_pending = (
                bool(declared_pending and (answers or proposed == "silence"))
                if public
                else bool(signal.pending)
            )
            due = bool(
                accepted_pending
                or (
                    question
                    and addressed
                    and not (previously_closed and signal.relevant is False)
                    and (defer or not answers)
                )
            )
            settles = 0
            if answers and not accepted_pending:
                settles = 2 if signal.resolved else 1
            elif resolved_by_silence:
                settles = 2
            waiting = bool(
                prior_outstanding
                or due
                or (prior and not settles and (defer or not signal.resolved))
            )
            result = Outcome(
                id=identity,
                action=choice,
                reason=reason,
                pending=waiting,
                reopened=bool(
                    fresh
                    and previous.get("action") in ("silence", "like", "dislike", "meme")
                    and choice in ("reply", "reply_meme")
                ),
            )
            if persist:
                self.ledger.record(
                    result,
                    account,
                    character,
                    channel,
                    pair,
                    topic,
                    incoming,
                    due,
                    settles,
                    reply if resource and answers else "",
                    signal.model_copy(
                        update={"question": question, "correction": correction, "pending": accepted_pending}
                    ),
                )
                if (not defer and settles) or resolved_by_silence:
                    self.confirm(identity)
            return result
