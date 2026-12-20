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


def _ack(text: str) -> bool:
    normalized = _normalized(text)
    return bool(_ACK.fullmatch(normalized)) or (
        not normalized and bool(text.strip()) and any(unicodedata.category(ch) == "So" for ch in text)
    )


class PublicContributionReview(StrictModel):
    supported: bool
    reason: str = Field(min_length=1, max_length=180)


PUBLIC_CONTRIBUTION_REVIEW = (
    "独立复核这条拟回复是否带来具体新观点、笑点或有意义的进展。"
    "对照已送达的父评和对方原话。沿同一笑点换比喻、推演下一个结果或互相捧场都没有推进。"
    "保留真实问题、纠错、共同经历和情绪变化，只判定是否值得发出原稿，不改稿。"
)


def _continuation(signal, text, history, relationship, pending):
    """A confirmed parent distinguishes reciprocal riffing from a fresh contribution elsewhere."""
    parent = next((h for h in history if isinstance(h, dict) and h.get("parent")), None)
    if (not parent or pending or signal.pending or signal.resolved or signal.question or _QUESTION.search(text)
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
    """An explicit reason and an exact quotation of the item being liked."""
    signal = InteractionSignals.model_validate(signals or {})
    quote = signal.appreciation_quote.strip()
    if signal.appreciation.strip() and quote and quote in target_text:
        return signal.appreciation.strip()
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
            "previously_closed": last.get("action") in {"silence", "meme", "like"},
            "relationship_stage": relation.get("stage", "") if isinstance(relation, dict) else "",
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
        if (signal.pending or signal.resolved or context["pending"]
                or (signal.emotion_changed and is_familiar(turn.get("relationship")))
                or (context["addressed"] and _QUESTION.search(turn["text"]))):
            return False
        followup = _continuation(signal, turn["text"], turn.get("history", ()), turn.get("relationship"),
                                 context["pending"])
        if followup:
            return followup == "review"
        overlap = ambiguous_overlap(reply, turn["text"], signal.contribution) or any(
            isinstance(old, dict) and ambiguous_overlap(reply, old.get("body", ""), signal.contribution)
            for old in turn.get("history", ())
        )
        if not overlap and not (context["previously_closed"] and not signal.evidence):
            return False
        if same_point(reply, turn["text"]) or reuses_fragments(reply, turn["text"], contribution=signal.contribution):
            return False  # The ordinary policy already has sufficient evidence to decline.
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
            topic = _key(_normalized(signal.topic)) if signal.topic.strip() else ""
            previous = self.ledger.last(pair, excluding=exclude_decision)
            last = self.ledger.last(pair, topic, excluding=exclude_decision) if topic and topic != previous.get("topic") else previous
            topic = topic or last.get("topic") or _key(pair)
            prior = self.ledger.has_pending(pair, topic, excluding=exclude_decision)
            outstanding = bool(pending or signal.pending or (prior and (defer or not signal.resolved)))
            if participation:
                addressed = participation in ("direct", "own")
            uninvited = participation in ("discussion", "unknown")
            speech = proposed in ("reply", "reply_meme")
            duplicate_point = repeated_expression(reply, signal, history) if resource and speech else ""
            measurements = reported_measurements(reply, signal) if resource and speech else None
            echo = resource and speech and same_point(reply, text, measurements=measurements)
            addition = bool(
                signal.contribution.strip()
                and not same_point(signal.contribution, text, measurements=measurements)
                and not echo
            )
            independent = addition and signal.novelty is True
            question = signal.question if signal.question is not None else bool(_QUESTION.search(text))
            ack = signal.acknowledgement if signal.acknowledgement is not None else _ack(text)
            repeated = last.get("incoming") == incoming or any(
                isinstance(old, str) and old and _normalized(old) and _normalized(old) == _normalized(text)
                for old in history or ()
            )
            fresh = question or signal.emotion_changed or signal.novelty is True
            desire = signal.desire
            if desire is None and isinstance(world, dict):
                desire = world.get("expression_desire")
            familiar = is_familiar(relationship)
            reason = "有新的问题或变化" if fresh else "结合当前关系和话题继续"
            choice = proposed
            target_text = text if reaction_text is None else reaction_text
            appreciation = public_appreciation(signal, target_text) if proposed == "like" else ""
            followup = (_continuation(signal, text, history, relationship, outstanding or prior)
                        if resource and participation == "direct" and reaction_text is None else "")
            if proposed == "silence":
                reason = "还有待跟进的事项，本次先听" if outstanding else "本次自然收尾"
            elif proposed not in set(allowed):
                choice, reason = "silence", "当前账号或位置未授权该动作"
            elif followup == "close" and (speech or proposed == "like"):
                choice, reason = "silence", "已回应过同一表达，当前只是顺着对方继续附和"
            elif (proposed == "like" and resource and participation
                  and not appreciation):
                choice, reason = "silence", "没有独立、可定位的点赞依据"
            elif proposed == "like" and participation and (desire == 0 or signal.relevant is False):
                choice, reason = "silence", "本次没有认可意愿或与目标无关"
            elif proposed == "like" and resource and participation and _ack(target_text) and not fresh:
                choice, reason = "silence", "简短附和无需额外点赞"
            elif speech and review is not None and not review.supported:
                choice, reason = "silence", review.reason
            elif duplicate_point:
                choice, reason = "silence", duplicate_point
            elif speech and participation == "third_party":
                choice, reason = "silence", "对方在与别人交谈"
            elif speech and participation and (signal.relevant is False or desire == 0):
                choice, reason = "silence", "与当前话题无关" if signal.relevant is False else "本次没有表达意愿"
            elif (
                speech and uninvited and not (prior or pending)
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
                and proposed != "like"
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
                speech and resource and addressed and not (question or outstanding or signal.emotion_changed)
                and (echo or (previous and not independent))
            ):
                # A new topic label alone cannot reopen a closed exchange. Initial direct
                # contact and real questions can still be answered without annotations.
                choice, reason = "silence", "本楼没有新的问题、补充或情绪变化"
            elif proposed in ("reply", "reply_meme") and not reply.strip():
                choice, reason = "silence", "没有可发送的正文"
            elif (
                not outstanding
                and not fresh
                and (repeated or (ack or signal.novelty is False) and last.get("action") in ("like", "meme"))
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
            elif proposed in ("like", "meme"):
                reason = "用轻量回应收尾"
            elif outstanding:
                reason = "继续处理未答问题或约定"
            # Never mark a proposed action as delivered. A question that received no answer
            # stays visible on later turns. Only an explicit resolution clears prior obligations.
            answers = choice in ("reply", "reply_meme")
            due = bool(signal.pending or (question and addressed and (defer or not answers)))
            settles = 0
            if answers and not signal.pending:
                settles = 2 if signal.resolved else 1
            waiting = bool(outstanding or due or (prior and not settles and (defer or not signal.resolved)))
            result = Outcome(
                id=identity,
                action=choice,
                reason=reason,
                pending=waiting,
                reopened=bool(
                    fresh
                    and previous.get("action") in ("silence", "like", "meme")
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
                    signal.model_copy(update={"question": question, "pending": bool(outstanding or signal.pending)}),
                )
                if not defer and settles:
                    self.confirm(identity)
            return result
