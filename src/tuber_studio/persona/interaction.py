"""A turn-level policy shared by public threads, private channels and speech.

Private turns retain only opaque scope keys, control signals and action decisions.
A decision never means delivery and cannot settle a platform action or a promise.
"""

from __future__ import annotations

import re
import unicodedata

from ..core.expression import repeated_expression, reported_measurements, reuses_fragments, same_point
from ..core.interaction import Outcome
from ..core.models import InteractionSignals
from .interaction_ledger import DecisionLedger, _key, public_proposal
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


class Interaction:
    """Decide using the authorized turn. Transport and delivery belong to the caller."""

    proposal = staticmethod(public_proposal)

    def __init__(self, store):
        self.ledger = DecisionLedger(store)

    def records(self, account, character, limit=40):
        return self.ledger.records(account, character, limit)

    def confirm(self, identity, *, public_body=""):
        self.ledger.confirm(identity, public_body)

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
            previous = self.ledger.last(pair)
            last = self.ledger.last(pair, topic) if topic and topic != previous.get("topic") else previous
            topic = topic or last.get("topic") or _key(pair)
            prior = self.ledger.has_pending(pair, topic)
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
            if proposed == "silence":
                reason = "还有待跟进的事项，本次先听" if outstanding else "本次自然收尾"
            elif proposed not in set(allowed):
                choice, reason = "silence", "当前账号或位置未授权该动作"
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
