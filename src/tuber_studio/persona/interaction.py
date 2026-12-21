"""A turn-level policy shared by public threads, private channels and speech.

Private turns retain only opaque scope keys, control signals and action decisions.
A decision never means delivery and cannot settle a platform action or a promise.
"""

from __future__ import annotations

import re
import unicodedata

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
from .memory.relationships import is_familiar


def _normalized(text):
    return re.sub(r"[\s\W_]+", "", unicodedata.normalize("NFKC", text or "").casefold())


# Conservative fallbacks for endpoints without structured semantic input.
# Never use partial matches to veto a sentence containing additional information.
_ACK = re.compile(
    r"(?>嗯+|噢+|哦+|啊+|好+[的吧哒呀嘞]?|行吧?|对[啊呀的]?|是[啊呀的]|确实|没错|同意|"
    r"有道理|我也是|懂了|收到|知道了|明白了|谢+你?|多谢|不客气|辛苦了|再见|拜拜|晚安|"
    r"哈{2,}|笑死我了|ok(?:ay)?|yes|yep|thanks?|agreed|exactly)+"
)
_QUESTION = re.compile(r"[?？]|(?:吗|么|呢|嘛|如何|怎么回事|为什么|怎么样|多少|谁|在哪)[。！!…\s]*$")
_CLAUSE_SPLIT = re.compile(r"(?<=[，,。！？!?;；\n…~～])")
_CONCRETE_INFO = re.compile(
    r"\d|第[一二三四五六七八九十两百千万]|"
    r"(?:为什么|为何|怎么[做算弄办回事实现选用解决处理写画装调改查测分]|怎样|如何|在哪|哪里|哪儿|哪个|哪些|哪种|谁|多久|多少|几点|还是)"
)
_PHATIC_QUESTION_CLAUSE = re.compile(
    r"^(?:那|所以|不过|可是|但是|话说|其实|顺便)?(?:"
    r"(?:你|您|大家|咱|咱们)?(?:"
    r"觉得(?:呢|怎么样|如何|对吗|对不对|行吗|可以吗|好不好|是不是|好吗)|"
    r"怎么(?:看|想|说|样)(?:呢|呀|啊)?|"
    r"说(?:呢|是吧|对吧|是不是|对不对|对吗|是吗|行不行|好不好)|"
    r"(?:同不同意|同意吗|认同吗|赞同吗)|"
    r"是(?:不是|吧|吗|这样吧|这个理吧|不是这个理)|"
    r"对(?:不对|吧|吗)|"
    r"行(?:不行|吗)|可以吗|好不好|好吗|怎么样|如何|真的吗|真的假的|不会吧|然后呢"
    r")|"
    r"(?:还有|还能|能不?能|可以)(?:再)?(?:有|来|整|编|讲|说|给|换|续)?(?:"
    r"一?[个句段波次发番]|更[\u4e00-\u9fff]{1,2}的?|别的|其他|其它|类似的?|新[的梗]?"
    r"){0,2}(?:吗|么|呢|不|嘛)?|"
    r"(?:也?太|真|好|挺|超)[\u4e00-\u9fff]{1,3}了(?:吧|吗|呢)"
    r")(?:呀|啊|呢|吧|嘛)*$"
)
_CORRECTION_TEXT = re.compile(
    r"(?:写反|说反|记反|搞反|弄反|看反|写错|说错|记错|算错|标错|弄错|搞错|看错)了?|"
    r"其实(?:是|应该)|实际(?:上是|为)|应该(?:先|是)|不是.{1,16}(?:而是|是)"
)
_WARY_TIERS = frozenset({"HOSTILE", "WARY"})


def _ack(text: str) -> bool:
    normalized = _normalized(text)
    return bool(_ACK.fullmatch(normalized)) or (
        not normalized and bool(text.strip()) and any(unicodedata.category(ch) == "So" for ch in text)
    )


def _clauses(text: str) -> list[str]:
    parts = [part.strip() for part in _CLAUSE_SPLIT.split(text or "") if part.strip()]
    return parts or ([text.strip()] if (text or "").strip() else [])


def _is_phatic_question_clause(clause: str, *, context_text: str = "") -> bool:
    norm = _normalized(clause)
    if not norm:
        return False
    if _PHATIC_QUESTION_CLAUSE.fullmatch(norm):
        return True
    if _CONCRETE_INFO.search(clause):
        return False
    ctx_norm = _normalized(context_text)
    if ctx_norm and len(norm) <= 16:
        for length in (4, 3, 2):
            for i in range(len(norm) - length + 1):
                span = norm[i : i + length]
                if span in ctx_norm and span not in {"还有", "还能", "可以", "觉得", "怎么", "不是", "不对"}:
                    candidate = norm[:i] + norm[i + length :]
                    if candidate and _PHATIC_QUESTION_CLAUSE.fullmatch(candidate):
                        return True
    return False


def _has_concrete_question_info(text: str, *, history=()) -> bool:
    """Check whether any non-phatic question clause carries concrete interrogative or numeric detail."""
    clauses = _clauses(text)
    question_clauses = [clause for clause in clauses if _QUESTION.search(clause)]
    if not question_clauses:
        return False
    non_question_clauses = [clause for clause in clauses if not _QUESTION.search(clause)]
    parent = next((h for h in (history or ()) if isinstance(h, dict) and h.get("parent")), None)
    context_text = " ".join(
        [*non_question_clauses, str(parent.get("body") or "") if parent else ""]
    )
    return any(
        _CONCRETE_INFO.search(clause) and not _is_phatic_question_clause(clause, context_text=context_text)
        for clause in question_clauses
    )


def _text_question_kind(text: str, *, history=()) -> str:
    """Classify text questions as 'substantive', 'phatic', or 'none' by clause semantics and context."""
    clauses = _clauses(text)
    question_clauses = [clause for clause in clauses if _QUESTION.search(clause)]
    if not question_clauses:
        return "none"
    non_question_clauses = [clause for clause in clauses if not _QUESTION.search(clause)]
    parent = next((h for h in (history or ()) if isinstance(h, dict) and h.get("parent")), None)
    context_text = " ".join(
        [*non_question_clauses, str(parent.get("body") or "") if parent else ""]
    )
    if any(not _is_phatic_question_clause(clause, context_text=context_text) for clause in question_clauses):
        return "substantive"
    if any(_CONCRETE_INFO.search(clause) for clause in non_question_clauses):
        return "substantive"
    return "phatic"


def _is_substantive_question(
    text: str,
    signal: InteractionSignals,
    *,
    has_exchange: bool,
    previously_closed: bool = False,
    correction: bool = False,
    prior_pending: bool = False,
    history=(),
    public: bool = False,
    has_thread_exchange: bool | None = None,
) -> bool:
    """Single source of truth for substantive inquiry across continuation, review and decide.

    `prior_pending` represents previously established obligations (ledger or caller) only,
    never the current turn's model-reported `signal.pending`.
    """
    if signal.question is False:
        return False
    kind = _text_question_kind(text, history=history)
    grounded_override = bool(prior_pending or correction or signal.emotion_changed)
    if kind == "phatic":
        if (has_exchange or (public and signal.novelty is False)) and not grounded_override:
            return False
        if signal.question is None:
            return False
    thread_exchange = has_exchange if has_thread_exchange is None else has_thread_exchange
    no_novelty_guard = bool(
        signal.novelty is False
        and not grounded_override
        and (
            previously_closed
            or (public and (thread_exchange or not _has_concrete_question_info(text, history=history)))
        )
    )
    if signal.question is True:
        return not no_novelty_guard
    if kind != "substantive":
        return False
    return not no_novelty_guard


def _accepts_declared_pending(
    signal: InteractionSignals,
    *,
    public: bool,
    addressed: bool,
    previously_closed: bool,
    fresh: bool,
    independent: bool,
    correction: bool,
    phatic_followup: bool,
    ack: bool,
    desire: float | None,
) -> bool:
    """Validate whether a current-turn model-reported `signal.pending` may open a new obligation."""
    if not signal.pending:
        return False
    if not public:
        return True
    if not (addressed or independent) or signal.relevant is False or desire == 0:
        return False
    grounded_shift = bool(independent or correction or signal.emotion_changed)
    if signal.novelty is False and not (correction or signal.emotion_changed):
        return False
    if phatic_followup and not grounded_shift:
        return False
    if ack and not grounded_shift:
        return False
    if previously_closed and not (fresh or independent):
        return False
    return True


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
    "独立复核这条拟回复是否带来具体新观点、笑点或有意义的进展。"
    "对照已送达的父评和对方原话。沿同一笑点换比喻、推演下一个结果或互相捧场都没有推进。"
    "保留真实问题、纠错、共同经历和情绪变化，只判定是否值得发出原稿，不改稿。"
)


def _continuation(signal, text, history, relationship, pending, *, correction=False, substantive_question=False):
    """A confirmed parent distinguishes reciprocal riffing from a fresh contribution elsewhere."""
    parent = next((h for h in history if isinstance(h, dict) and h.get("parent")), None)
    if (not parent or pending or signal.pending or signal.resolved or correction or substantive_question
            or signal.emotion_changed or is_familiar(relationship)):
        return ""
    pattern = _normalized(signal.expression_pattern)
    same_form = bool(pattern and pattern == _normalized(parent.get("expression_pattern")))
    # A self-declared novelty flag is not independent corroboration of an acknowledgement.
    quote = _normalized(signal.evidence)
    if signal.acknowledgement and same_form and (not quote or quote in _normalized(text)):
        return "close"
    return "review" if same_form or signal.acknowledgement else ""


def public_appreciation(signals, target_text):
    """An explicit, non-tautological reason and an exact quotation of the item being liked."""
    signal = InteractionSignals.model_validate(signals or {})
    reason = signal.appreciation.strip()
    quote = signal.appreciation_quote.strip()
    if reason and quote and quote in target_text and _normalized(reason) != _normalized(quote):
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
        **_,
    ):
        """Only authorized public points may be recalled across discussion threads."""
        pair = _key(channel, account, character, thread, actor)
        last = self.ledger.last(pair)
        silence_streak = self.ledger.silence_streak(pair)
        relation = relationship or {}
        state = world or {}
        habits = self.ledger.habits(account, character)
        return {
            **({"recent_style_counts": habits} if habits else {}),
            "addressed": bool(addressed),
            "participation": participation or ("direct" if addressed else "unknown"),
            **(
                {
                    "spoken_points": [
                        {
                            "point": item.get("contribution") or item["body"][:140],
                            "pattern": item.get("expression_pattern") or "",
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
            "pending": bool(pending or self.ledger.has_pending(pair)),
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

    def review_needed(self, *, proposed, reply, signals=None, **turn):
        """Only the doubtful public contribution needs an independent semantic check."""
        signal = InteractionSignals.model_validate(signals or {})
        if (not turn.get("resource") or not turn.get("participation") or proposed not in ("reply", "reply_meme")
                or not signal.novelty or not signal.contribution):
            return False
        context = self.context(**turn)
        history = turn.get("history", ())
        pair = _key(turn["channel"], turn["account"], turn["character"], turn["thread"], turn["actor"])
        previous = self.ledger.last(pair)
        has_parent = any(isinstance(h, dict) and h.get("parent") for h in history)
        has_exchange = bool(previous or has_parent or history)
        correction = _is_correction(signal, turn["text"], addressed=context["addressed"])
        substantive_question = _is_substantive_question(
            turn["text"],
            signal,
            has_exchange=has_exchange,
            previously_closed=context["previously_closed"],
            correction=correction,
            prior_pending=bool(context["pending"] or signal.pending),
            history=history,
        )
        if (signal.pending or signal.resolved or context["pending"]
                or (correction and (context["addressed"] or signal.evidence.strip()))
                or (signal.emotion_changed and is_familiar(turn.get("relationship")))
                or (context["addressed"] and substantive_question)):
            return False
        followup = _continuation(signal, turn["text"], history, turn.get("relationship"),
                                 context["pending"], correction=correction,
                                 substantive_question=substantive_question)
        if followup:
            return followup == "review"
        if same_point(reply, turn["text"]) or reuses_fragments(reply, turn["text"], contribution=signal.contribution):
            return False  # The ordinary policy already has sufficient evidence to decline.
        overlap = ambiguous_overlap(reply, turn["text"], signal.contribution) or any(
            isinstance(old, dict) and ambiguous_overlap(reply, old.get("body", ""), signal.contribution)
            for old in history
        )
        quote = _normalized(signal.evidence)
        uncorroborated_parent_reply = (
            has_parent
            and not signal.emotion_changed
            and not is_familiar(turn.get("relationship"))
            and (not quote or quote in _normalized(turn["text"]))
        )
        if not overlap and not uncorroborated_parent_reply and not (context["previously_closed"] and not signal.evidence):
            return False
        return True

    async def review_public_contribution(self, reviewer, *, proposed, reply, signals=None, **turn):
        if not self.review_needed(proposed=proposed, reply=reply, signals=signals, **turn):
            return None
        persist = self.ledger.store is not None and not turn.get("preview") and bool(turn.get("event"))
        identity = _key(self.event_id(**turn), reply)
        interrupted = PublicContributionReview(supported=False, reason="独立复核未完成，本次暂缓回应")
        if persist:
            start, existing = self.ledger.begin_review(identity)
            if not start:
                return PublicContributionReview.model_validate_json(existing) if existing else interrupted
        signal = InteractionSignals.model_validate(signals or {})
        data = {"source_text": turn["text"], "candidate_reply": reply, "proposed_contribution": signal.contribution,
                "source_evidence": signal.evidence, "public_context": self.context(**turn)}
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
            duplicate_point = repeated_expression(reply, signal, history) if resource and speech else ""
            measurements = reported_measurements(reply, signal) if resource and speech else None
            echo = resource and speech and not correction and same_point(reply, text, measurements=measurements)
            addition = bool(
                signal.contribution.strip()
                and (correction or not same_point(signal.contribution, text, measurements=measurements))
                and not echo
            )
            independent = (addition and signal.novelty is True) or (correction and bool(signal.contribution.strip() or signal.evidence.strip() or addressed))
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
            rephrased_followup = bool(
                not (prior_pending or correction or signal.emotion_changed or question)
                and (
                    (phatic_followup and has_exchange and not independent)
                    or (previously_closed and signal.novelty is False and not independent)
                )
            )
            ack = signal.acknowledgement if signal.acknowledgement is not None else _ack(text)
            repeated = last.get("incoming") == incoming or any(
                isinstance(old, str) and old and _normalized(old) and _normalized(old) == _normalized(text)
                for old in history or ()
            )
            fresh = question or correction or signal.emotion_changed or signal.novelty is True
            desire = signal.desire
            if desire is None and isinstance(world, dict):
                desire = world.get("expression_desire")
            familiar = is_familiar(relationship)
            wary = _is_wary(relationship)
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
                independent=independent,
                correction=correction,
                phatic_followup=phatic_followup,
                ack=ack,
                desire=desire,
            )
            outstanding = bool(prior_outstanding or declared_pending)
            reason = "有新的问题、纠错或变化" if fresh else "结合当前关系和话题继续"
            choice = proposed
            target_text = text if reaction_text is None else reaction_text
            appreciation = public_appreciation(signal, target_text) if proposed == "like" else ""
            disapproval = public_disapproval(signal, target_text) if proposed == "dislike" else ""
            followup = (_continuation(signal, text, history, relationship, prior_outstanding,
                                      correction=correction, substantive_question=question)
                        if resource and participation == "direct" and reaction_text is None else "")
            if proposed == "silence":
                reason = "还有待跟进的事项，本次先听" if outstanding else "本次自然收尾"
            elif proposed not in set(allowed):
                choice, reason = "silence", "当前账号或位置未授权该动作"
            elif followup == "close" and (speech or proposed in ("like", "dislike")):
                choice, reason = "silence", "已回应过同一表达，当前只是顺着对方继续附和"
            elif (proposed == "like" and resource and participation
                  and not appreciation):
                choice, reason = "silence", "没有独立、可定位的点赞依据"
            elif proposed == "like" and participation and (desire == 0 or signal.relevant is False):
                choice, reason = "silence", "本次没有认可意愿或与目标无关"
            elif (
                proposed == "like"
                and resource
                and participation
                and has_parent
                and not (question or correction or signal.emotion_changed)
                and (
                    (signal.acknowledgement is True and (not _normalized(signal.evidence) or _normalized(signal.evidence) in _normalized(target_text)))
                    or (phatic_followup and not independent)
                )
            ):
                choice, reason = "silence", "顺着父评附和或泛泛反问无需额外点赞"
            elif (
                proposed == "like"
                and resource
                and uninvited
                and not (question or correction or signal.emotion_changed)
                and (signal.novelty is False or signal.acknowledgement is True)
            ):
                choice, reason = "silence", "普通讨论中的附和或无新意内容无需额外点赞"
            elif proposed == "like" and resource and participation and _ack(target_text) and not fresh:
                choice, reason = "silence", "简短附和无需额外点赞"
            elif (proposed == "dislike" and resource and participation
                  and not disapproval):
                choice, reason = "silence", "没有独立、可定位的点踩依据"
            elif proposed == "dislike" and participation and (desire == 0 or signal.relevant is False):
                choice, reason = "silence", "本次没有反对意愿或与目标无关"
            elif proposed == "dislike" and resource and participation and _ack(target_text) and not fresh:
                choice, reason = "silence", "简短附和无需额外点踩"
            elif speech and review is not None and not review.supported:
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
                and (uninvited or (has_parent and not (question or signal.emotion_changed or familiar)))
                and not (prior or pending or correction)
                and reuses_fragments(
                    reply, text, measurements=measurements,
                    contribution=signal.contribution if not familiar else "",
                )
            ):
                choice, reason = "silence", "复述了原评论的多个片段，未见独立补充"
            elif (
                speech
                and uninvited
                and not (
                    independent
                    or prior
                    or pending
                    or (familiar and signal.relevant is True and signal.emotion_changed and addition)
                )
            ):
                choice, reason = "silence", (
                    "未说明补充是否有新意" if addition and signal.novelty is None
                    else "普通讨论中没有独立补充"
                )
            elif (
                not addressed
                and not (uninvited and independent)
                and proposed not in ("like", "dislike")
                and (
                    signal.relevant is False
                    or (
                        signal.relevant is not True
                        and not outstanding
                        and not signal.emotion_changed
                        and not (signal.novelty is True and familiar and desire and desire > 0)
                    )
                )
            ):
                choice, reason = "silence", "未指向自己，暂不插话"
            elif not fresh and ack and _ack(reply) and proposed in ("reply", "reply_meme"):
                choice, reason = "silence", "相互附和没有推进话题"
            elif (
                speech and resource and addressed and not (question or correction or outstanding or signal.emotion_changed)
                and (echo or ((previous or has_parent) and not independent))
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
