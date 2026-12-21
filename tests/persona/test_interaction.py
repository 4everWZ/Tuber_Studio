"""Run the same discussion traces across adapters with no external submissions."""

from types import SimpleNamespace

import pytest

from tuber_studio.core.models import LiveSkipDecision, Reply
from tuber_studio.live.session.interaction import audience_context, audience_reply, confirm_audience_reply
from tuber_studio.persona.interaction import Interaction
from tuber_studio.persona.memory.live_receipts import HANDOFF_PLATFORM


@pytest.mark.parametrize(
    "channel",
    ["bilibili_comment", "bilibili_dynamic", "bilibili_dm", "qq", "weixin", "weixin_ilink", "live", "voice"],
)
def test_conversation_traces_are_content_based(store, channel):
    service = Interaction(store)
    base = dict(channel=channel, account="acct", character="fish", thread="discussion", actor="peer")

    def act(event, text, **kwargs):
        return service.decide(**base, event=event, text=text, **({"reply": "继续说"} | kwargs))

    assert act("ack", "嗯嗯", reply="好呀").action == "silence"
    assert act("exchange", "你说得很对呀！", signals={"acknowledgement": True}).action == "silence"
    assert act("like", "谢谢", proposed="like").action == "silence"
    assert act("one", "我找到了新证据", proposed="meme", allowed=["meme"], reply="").action == "meme"
    assert (
        act(
            "echo",
            "我也同意",
            proposed="meme",
            allowed=["meme"],
            signals={"novelty": False, "acknowledgement": True},
        ).action
        == "silence"
    )
    reopened = act("question", "对了，这个动作是怎么做出来的？")
    assert reopened.reopened and reopened.action == "reply"
    for i in range(37):
        assert act(f"point-{i}", f"我找到了第{i}处不同", signals={"novelty": True}).action == "reply"
    assert act("affect", "嗯", signals={"emotion_changed": True}).action == "reply"
    assert act("decline", "路过", world={"expression_desire": 0}).action == "silence"
    assert act("bystander", "去哪里吃饭？", addressed=False, signals={"relevant": False}).action == "silence"
    assert (
        act(
            "friend",
            "有人想听听后续",
            addressed=False,
            relationship={"stage": "熟悉"},
            signals={"novelty": True, "desire": 0.8},
        ).action
        == "reply"
    )
    assert act("dupe", "刚刚有结果", proposed="like", allowed=["like"]).action == "like"
    again = Interaction(store).decide(**base, event="dupe", text="换过的正文", reply="好的")
    assert again.duplicate and again.action == "silence"
    assert service.records("else", "fish") == [] and service.records("acct", "another") == []
    assert "换过的正文" not in str(store.all("SELECT * FROM interaction_decisions"))


def test_commitments_follow_scope_and_topic_across_preview_and_reentry(store):
    scope = dict(channel="plugin", account="owner", character="role", thread="abc", actor="a")
    service = Interaction(store)

    def request(n, topic, **facts):
        return service.decide(
            **scope,
            event=n,
            text="帮我核对下结果" if facts.get("resolved") else "知道了",
            reply="处理好了",
            signals={"topic": topic, **facts},
        )

    assert request("promise", "快递", pending=True).pending
    assert not request("out", "散步").pending
    assert service.context(**scope)["pending"]
    assert request("follow", "快递").action == "reply"
    assert not service.context(**(scope | {"actor": "b"}))["pending"]
    assert not service.context(**(scope | {"thread": "other"}))["pending"]
    assert not request("done", "快递", resolved=True).pending
    assert request("ok", "快递").action == "silence"
    assert service.decide(**scope, event="user", text="还有多久？", proposed="silence", preview=True).pending
    assert not service.decide(**scope, event="user", text="还有多久？", reply="一小时").duplicate
    assert not service.should_listen(**scope, text="好的，那明天呢？")
    assert service.should_listen(**scope, text="好的")
    assert not service.should_listen(**scope, text="哈哈" * 1900 + "这回真猜错了")
    assert not service.should_listen(**scope, pending=True, text="好的")


def test_public_participation_uses_familiarity_and_respects_an_explicit_decline(store):
    service = Interaction(store)
    scope = dict(
        channel="public", account="acct", character="role", resource="video", thread="t",
        actor="peer", event="1", participation="discussion", text="又碰见那只猫了。",
        reply="我想起咱们上回一起找它的事了。", preview=True,
    )
    shared = dict(relevant=True, novelty=False, emotion_changed=True, contribution="共同经历")
    for relationship in ({}, {"stage": "陌生"}, {"tier": "STRANGER", "stage": "熟悉"}, {"tier": "WARY"}):
        assert service.decide(**scope, relationship=relationship, signals=shared).action == "silence"
    for relationship in ({"tier": "FAMILIAR"}, {"tier": "CLOSE"}):
        assert service.decide(**scope, relationship=relationship, signals=shared).action == "reply"
        assert service.decide(**scope, relationship=relationship, signals=shared | {"desire": 0}).action == "silence"
    missing = service.decide(**scope, signals={"contribution": "新发现"})
    assert missing.action == "silence" and "未说明" in missing.reason
    question = scope | {"participation": "direct", "text": "它后来回家了么？"}
    for decline in ({"relevant": False}, {"desire": 0}):
        result = service.decide(**question, signals=decline | {"novelty": True})
        assert result.action == "silence" and result.pending
    assert service.decide(**question).action == "reply"


def test_public_continuation_depends_on_content_not_the_topic_label(store):
    service = Interaction(store)
    scope = dict(
        channel="public", account="acct", character="role", resource="video", thread="t",
        actor="peer", participation="direct", defer=True,
    )

    def turn(event, text, reply, **signals):
        return service.decide(**scope, event=event, text=text, reply=reply, signals=signals)

    first = turn("start", "刚装好散热器", "安装时记得留出风口。")
    assert first.action == "reply"
    assert turn("echo", "我留了出风口", "那就让风吹吧", topic="吹风").action == "silence"
    assert turn("rename", "风量确实挺足", "那就是风量足了", topic="风量", novelty=True).action == "silence"
    correction = turn(
        "correction", "重新量了一遍", "电压读数要乘以探头的倍率。", topic="测量",
        novelty=True, contribution="示波器读数需要换算",
    )
    assert correction.action == "reply" and correction.reopened
    assert turn("feeling", "刚刚吓了一跳", "先缓缓。", emotion_changed=True).action == "reply"


async def test_ambiguous_public_contribution_reviews_once_and_never_converts_to_like(store):
    service = Interaction(store)
    turn = dict(channel="public", account="acct", character="role", thread="comment", actor="peer",
                resource="video", participation="discussion", event="dice", allowed=("reply", "like"),
                text="今天又把提示词写成了随机掷骰子，结果选中了第三行")
    reply = "骰子还挺会挑行数的，要不看看提示词下一次结果"
    signals = {"novelty": True, "contribution": "提示词骰子挑行数", "relevant": True}
    calls = []

    async def review(data):
        calls.append(data)
        return {"supported": False, "reason": "只是换词继续原来的笑点，没有新内容"}

    one = await service.review_public_contribution(review, **turn, proposed="reply", reply=reply, signals=signals)
    two = await Interaction(store).review_public_contribution(review, **turn, proposed="reply", reply=reply, signals=signals)
    assert len(calls) == 1 and one == two
    assert service.decide(**turn, reply=reply, signals=signals, review=one).action == "silence"
    genuine = turn | {"event": "question", "participation": "direct", "text": "你知道这次骰子怎样选到第三行的吗？"}
    assert await service.review_public_contribution(review, **genuine, proposed="reply", reply=reply, signals=signals) is None
    assert len(calls) == 1
    assert service.decide(**genuine, reply="先按种子生成一个随机序号。", signals={"question": True}).action == "reply"
    baseline = turn | {"event": "like", "preview": True}
    assert service.decide(**baseline, proposed="like").action == "silence"
    liked = service.decide(**baseline, proposed="like", signals={"appreciation": "公开了所用的选择方法",
                                                                  "appreciation_quote": "随机掷骰子"})
    assert liked.action == "like" and liked.reason == "公开了所用的选择方法"


def test_live_first_turn_end_and_reopen_does_not_cancel_executed_effects(store):
    live = SimpleNamespace(session_id="session", store=store)
    event = dict(platform="demo", event_id="first", type="chat", platform_user_id="person", text="嗯嗯")
    role = {"id": "role"}
    reply = Reply(spoken_text="嗯嗯")
    assert isinstance(audience_reply(live, role, event, reply), LiveSkipDecision)
    followup = event | {"event_id": "next", "text": "为什么它在发光？"}
    assert audience_reply(live, role, followup, reply) is reply
    assert audience_context(live, role, followup)["pending"]
    confirm_audience_reply(live, role, followup)
    assert not audience_context(live, role, followup)["pending"]
    assert audience_reply(live, role, event | {"live_outcome": {"ok": True}}, reply) is reply
    assert audience_reply(live, role, event | {"type": "gift"}, reply) is reply
    handoff = event | {"platform": HANDOFF_PLATFORM, "event_id": "handoff"}
    assert not audience_context(live, role, handoff)
    assert audience_reply(live, role, handoff, reply) is reply
    assert audience_reply(live, role, handoff, reply) is reply
    assert len(Interaction(store).records("", "role")) == 2


def test_only_proven_answers_settle_and_late_receipt_preserves_newer_commitment(store):
    s = Interaction(store)
    who = dict(channel="chat", account="one", character="a", thread="t", actor="b")

    def turn(index, **signals):
        return s.decide(**who, event=index, text="后来呢？", reply="我查到了", signals=signals, defer=True)

    first = turn("first")
    assert s.context(**who)["pending"]
    s.confirm(first.id)
    assert not s.context(**who)["pending"]
    second = turn("second", pending=True)
    s.confirm(second.id)
    assert s.context(**who)["pending"]
    drafted = turn("draft", resolved=True)
    assert s.context(**who)["pending"]
    new = turn("third", pending=True)
    s.confirm(drafted.id)
    s.confirm(drafted.id)
    assert s.context(**who)["pending"]
    assert store.one("SELECT due FROM interaction_decisions WHERE id=?", (new.id,))["due"]
    s.confirm(turn("actual", resolved=True).id)
    assert not s.context(**who)["pending"]


def test_closed_thread_ab_bare_followup_vs_unpunctuated_correction_and_revisit(store):
    service = Interaction(store)
    base = dict(
        channel="bilibili_comment", account="acct", character="fish",
        resource="BV1DEMO00001", participation="direct", defer=True,
    )
    history = [{"body": "一般先拆排线再断电就好。", "parent": True}]

    def setup_closed(thread):
        first = service.decide(
            **base, thread=thread, actor="uid-1", event="c1",
            text="第三步先拆排线再断电对吗？", reply="一般先拆排线再断电就好。",
        )
        service.confirm(first.id, public_body="一般先拆排线再断电就好。")
        closed = service.decide(
            **base, thread=thread, actor="uid-1", event="c2",
            text="懂了谢谢", reply="不客气", signals={"acknowledgement": True},
        )
        assert closed.action == "silence" and not closed.pending

    # Branch A1: model proposes silence on bare 「你觉得呢？」 -> stays closed, no pending task on next revisit.
    setup_closed("BV1DEMO00001/100")
    before_a = service.context(**base, thread="BV1DEMO00001/100", actor="uid-1", history=history)
    assert before_a["previously_closed"] and not before_a["pending"]
    a_silence = service.decide(
        **base, thread="BV1DEMO00001/100", actor="uid-1", event="c3",
        text="你觉得呢？", proposed="silence", reply="", history=history,
    )
    assert a_silence.action == "silence" and not a_silence.pending and not a_silence.reopened
    revisit_a = service.context(**base, thread="BV1DEMO00001/100", actor="uid-1", history=history)
    assert not revisit_a["pending"] and revisit_a["previously_closed"]
    assert revisit_a["prior_silence_count"] == 2

    # Branch A2: model proposes reply on bare 「你觉得呢？」 (even marking question=True) -> silenced, no pending.
    setup_closed("BV1DEMO00001/101")
    a_reply = service.decide(
        **base, thread="BV1DEMO00001/101", actor="uid-1", event="c3",
        text="你觉得呢？", proposed="reply", reply="我也觉得差不多吧。",
        signals={"question": True}, history=history,
    )
    assert a_reply.action == "silence" and not a_reply.pending and not a_reply.reopened
    assert not service.context(**base, thread="BV1DEMO00001/101", actor="uid-1", history=history)["pending"]

    # Branch B: concrete correction without question mark in the same closed topic -> reopens cleanly!
    setup_closed("BV1DEMO00001/102")
    corr_text = "第三步写反了，应该先断开电源再拆排线，不然容易短路"
    corr_reply = "确实写反了，第三步应该先断开电源再拆排线，带电拔排线容易短路。"
    corr_signals = {
        "novelty": True,
        "contribution": "纠正第三步顺序应先断开电源再拆排线",
        "evidence": "先断开电源再拆排线",
    }
    assert not service.review_needed(
        **base, thread="BV1DEMO00001/102", actor="uid-1", event="c3",
        text=corr_text, proposed="reply", reply=corr_reply, signals=corr_signals, history=history,
    )
    b_corr = service.decide(
        **base, thread="BV1DEMO00001/102", actor="uid-1", event="c3",
        text=corr_text, proposed="reply", reply=corr_reply, signals=corr_signals, history=history,
    )
    assert b_corr.action == "reply" and b_corr.reopened and not b_corr.pending


def test_reopen_triggers_silence_persistence_and_relationship_stability(store):
    from tuber_studio.persona.memory.relationships import Relationships

    relationships = Relationships(store)
    service = Interaction(store)
    relationships.observe("fish", "bilibili", "uid-peer", "观众甲", "src-0", "讲得很清楚，谢谢分享", account_id="acct")
    before_rel = relationships.state_for("fish", "bilibili", "uid-peer", account_id="acct").model_dump()

    scope = dict(
        channel="bilibili_comment", account="acct", character="fish",
        resource="BV1DEMO00002", thread="BV1DEMO00002/200", actor="uid-peer",
        participation="direct", defer=True,
    )
    # Valuable long conversation without fixed turn cap.
    for i in range(12):
        turn = service.decide(
            **scope, event=f"long-{i}", text=f"第{i}步的采样率设为{100 + i}Hz行吗？",
            reply=f"第{i}步用{100 + i}Hz足够覆盖信号。",
            signals={"question": True, "novelty": True, "contribution": f"确认第{i}步采样率{100 + i}Hz"},
        )
        assert turn.action == "reply"
        service.confirm(turn.id, public_body=f"第{i}步用{100 + i}Hz足够覆盖信号。")

    # Mutual praise, rephrased follow-up, and irrelevant content all stay silent without deducting relationship.
    assert service.decide(**scope, event="praise", text="太棒了说得太对了", reply="你也很厉害呀",
                          signals={"acknowledgement": True}).action == "silence"
    assert service.decide(**scope, event="rephrase", text="那换个说法，你还是觉得够用吗？", reply="够用的。",
                          signals={"question": True, "novelty": False}).action == "silence"
    assert service.decide(**scope, event="offtopic", text="顺便问下今天股价涨了吗？", reply="不清楚。",
                          signals={"relevant": False}).action == "silence"
    assert not service.context(**scope)["pending"]
    after_rel = relationships.state_for("fish", "bilibili", "uid-peer", account_id="acct").model_dump()
    assert after_rel == before_rel  # Silence never deducts relationship.

    # Independent punchline reopens the closed exchange.
    punchline = service.decide(
        **scope, event="joke", text="结果通电才发现侧板风扇全装反了，风直吹桌子底下",
        reply="这下直接给桌底配了台抽油烟机。",
        signals={"novelty": True, "contribution": "反装风扇像桌底抽油烟机", "evidence": "侧板风扇全装反了"},
    )
    assert punchline.action == "reply" and punchline.reopened

    # User-resolved silence clears prior pending obligation even under defer=True.
    pending_turn = service.decide(
        **scope, event="ask-wait", text="明天帮我再核对一下新版参数", reply="收到，等新版出来我核对。",
        signals={"pending": True},
    )
    service.confirm(pending_turn.id, public_body="收到，等新版出来我核对。")
    assert service.context(**scope)["pending"]
    resolved = service.decide(
        **scope, event="self-resolved", text="不用啦我自己核对完了", proposed="silence",
        reply="", signals={"resolved": True},
    )
    assert resolved.action == "silence" and not resolved.pending
    assert not service.context(**scope)["pending"]


def test_past_interactions_same_nickname_different_uid_and_multi_floor_isolation(store):
    service = Interaction(store)
    base = dict(channel="bilibili_comment", account="acct", character="fish", resource="BV1DEMO00003")

    # Same nickname/style on a different UID never inherits familiarity or pending state.
    familiar_turn = service.decide(
        **base, thread="BV1DEMO00003/1", actor="uid-familiar", event="f1",
        participation="discussion", text="又碰见那只橘猫了", reply="想起上次咱们找它的事了。",
        relationship={"tier": "FAMILIAR", "stage": "熟悉", "cues": ["你们目前的关系是熟悉。"]},
        signals={"relevant": True, "novelty": False, "emotion_changed": True, "contribution": "共同经历"},
    )
    assert familiar_turn.action == "reply"
    impostor_same_style = service.decide(
        **base, thread="BV1DEMO00003/1", actor="uid-stranger-same-nick", event="f2",
        participation="discussion", text="又碰见那只橘猫了", reply="想起上次咱们找它的事了。",
        relationship={"tier": "STRANGER", "stage": "陌生"},
        signals={"relevant": True, "novelty": False, "emotion_changed": True, "contribution": "共同经历"},
    )
    assert impostor_same_style.action == "silence"

    # Wary past interactions reduce uninvited willingness, without blocking a concrete correction.
    wary_rel = {"tier": "WARY", "stage": "戒备", "cues": ["你们有些摩擦，还有点别扭。"]}
    ctx = service.context(**base, thread="BV1DEMO00003/2", actor="uid-wary", relationship=wary_rel)
    assert ctx["relationship_tier"] == "WARY" and ctx["relationship_cues"]
    assert service.decide(
        **base, thread="BV1DEMO00003/2", actor="uid-wary", event="w1",
        participation="discussion", text="这期背景音乐有点吵", reply="后半段鼓点确实偏大。",
        relationship=wary_rel, signals={"novelty": True, "relevant": True, "contribution": "指出后半段鼓点偏大"},
    ).action == "silence"
    assert service.decide(
        **base, thread="BV1DEMO00003/2", actor="uid-wary", event="w2",
        participation="discussion", text="这里的公式写反了，应该是分母减一", reply="确实分母要减一，这里写反了。",
        relationship=wary_rel,
        signals={"novelty": True, "correction": True, "relevant": True, "contribution": "纠正分母减一", "evidence": "分母减一"},
    ).action == "reply"

    # Same actor across two floors keeps floor-level pending/closed states isolated.
    floor1 = service.decide(
        **base, thread="BV1DEMO00003/floor-1", actor="uid-multi", event="m1",
        participation="direct", text="等会儿告诉我结论？", reply="好，测完告诉你。",
        signals={"pending": True}, defer=True,
    )
    assert floor1.pending
    assert service.context(**base, thread="BV1DEMO00003/floor-1", actor="uid-multi")["pending"]
    assert not service.context(**base, thread="BV1DEMO00003/floor-2", actor="uid-multi")["pending"]
    floor2_close = service.decide(
        **base, thread="BV1DEMO00003/floor-2", actor="uid-multi", event="m2",
        participation="direct", text="嗯嗯", reply="好的", signals={"acknowledgement": True}, defer=True,
    )
    assert floor2_close.action == "silence" and not floor2_close.pending
    assert service.context(**base, thread="BV1DEMO00003/floor-1", actor="uid-multi")["pending"]


def test_single_dislike_checks_capability_basis_and_never_falls_back(store):
    service = Interaction(store)
    turn = dict(
        channel="verified_comment", account="acct", character="fish",
        resource="BV1DEMO00004", thread="BV1DEMO00004/400", actor="uid-x",
        participation="discussion", text="把电池正负极短接就能快速激活", preview=True,
    )
    basis = {"disapproval": "短接电池正负极存在明显安全风险", "disapproval_quote": "正负极短接"}
    # Disallowed by account/channel capability -> silence (never falls back to reply or like).
    denied = service.decide(**turn, event="d1", proposed="dislike", allowed=("reply", "like"), signals=basis)
    assert denied.action == "silence" and "未授权" in denied.reason
    # Allowed, but missing verifiable quote -> silence.
    no_quote = service.decide(
        **turn, event="d2", proposed="dislike", allowed=("reply", "dislike"),
        signals={"disapproval": "危险操作", "disapproval_quote": "原文里没有这句话"},
    )
    assert no_quote.action == "silence" and "点踩依据" in no_quote.reason
    # Allowed, bare ack -> silence.
    bare = service.decide(
        **(turn | {"text": "嗯嗯"}), event="d3", proposed="dislike", allowed=("dislike",),
        signals={"disapproval": "不喜欢", "disapproval_quote": "嗯嗯"},
    )
    assert bare.action == "silence"
    # Allowed with exact quote -> dislike with explicit reason.
    ok = service.decide(**turn, event="d4", proposed="dislike", allowed=("reply", "like", "dislike"), signals=basis)
    assert ok.action == "dislike" and ok.reason == basis["disapproval"]


def test_replay_anonymized_comment_decision_cases(store):
    import json
    from pathlib import Path

    fixture = Path(__file__).resolve().parents[2] / "evaluations/cases/comment-decisions-replay-v1.json"
    payload = json.loads(fixture.read_text("utf8"))
    assert payload["cases"] and payload["platform_gaps"]
    service = Interaction(store)
    for case in payload["cases"]:
        scope = dict(
            channel=case["channel"], account="replay-acct", character="replay-role",
            resource=case["resource"], thread=case["thread"], actor=case["actor"],
            participation=case["participation"], relationship=case.get("relationship"),
            allowed=tuple(case.get("allowed", ["reply"])), defer=True,
        )
        history = []
        for step in case["setup"]:
            out = service.decide(
                **scope, event=step["event"], text=step["text"],
                proposed=step.get("proposed", "reply"), reply=step.get("reply", ""),
                signals=step.get("signals"), history=history,
            )
            if body := step.get("confirm_public_body"):
                service.confirm(out.id, public_body=body)
                step_signals = step.get("signals") or {}
                history.append({
                    "body": body,
                    "parent": True,
                    **({"expression_pattern": step_signals["expression_pattern"]} if step_signals.get("expression_pattern") else {}),
                    **({"contribution": step_signals["contribution"]} if step_signals.get("contribution") else {}),
                })
        turn = case["turn"]
        result = service.decide(
            **scope, event=turn["event"], text=turn["text"],
            proposed=turn.get("proposed", "reply"), reply=turn.get("reply", ""),
            signals=turn.get("signals"), history=history,
        )
        exp = case["expected"]
        assert result.action == exp["action"], case["id"]
        assert result.pending == exp["pending"], case["id"]
        assert result.reopened == exp["reopened"], case["id"]
        ctx = service.context(**scope, history=history)
        if "next_context_pending" in exp:
            assert ctx["pending"] == exp["next_context_pending"], case["id"]
        if "next_context_previously_closed" in exp:
            assert ctx["previously_closed"] == exp["next_context_previously_closed"], case["id"]


def test_confirmed_parent_prefixed_phatic_followups_never_pending_like_or_riff(store):
    service = Interaction(store)
    parent = [{
        "body": "抽到上签才显示错误的行数。",
        "contribution": "抽签查错误",
        "evidence": "上签",
        "expression_pattern": "顺势调侃",
        "parent": True,
    }]
    base = dict(
        channel="bilibili_comment", account="42", character="r",
        resource="BV1PARENT01", participation="direct",
        allowed=("reply", "like"), history=parent, defer=True,
    )
    phatic_cases = [
        ("t1", "说得太对了，你觉得呢？", "说得太对了"),
        ("t2", "说得太对了，你觉得呢", "说得太对了"),
        ("t3", "哈哈，这比喻太形象了！还有更妙的吗？", "这比喻太形象了"),
        ("t4", "哈哈，这比喻太形象了！还有更妙的比喻吗？", "这比喻太形象了"),
    ]
    for tid, text, quote in phatic_cases:
        thread = f"BV1PARENT01/{tid}"
        # Default with no semantic signals: silence must NOT create a pending obligation.
        sil = service.decide(**base, thread=thread, actor="5", event="sil", text=text, proposed="silence", reply="")
        assert sil.action == "silence" and not sil.pending and not sil.reopened
        assert not service.context(**base, thread=thread, actor="5")["pending"]

        # Default with no semantic signals: replying or liking pure reciprocal praise is blocked.
        rep_none = service.decide(
            **base, thread=thread, actor="5", event="rep-none", text=text,
            proposed="reply", reply="那下签直接给你朗诵一首诗。", preview=True,
        )
        assert rep_none.action == "silence" and not rep_none.pending
        lik_bare = service.decide(
            **base, thread=thread, actor="5", event="lik-bare", text=text,
            proposed="like", reply="",
            signals={"appreciation": "对方表示赞同", "appreciation_quote": quote},
            preview=True,
        )
        assert lik_bare.action == "silence" and not lik_bare.pending

        # Riffing signals with acknowledgement=True, novelty=True, parent pattern, quote from text,
        # and appreciation="对方表示赞同": neither reply nor like passes, and no semantic review is wasted.
        riff_signals = {
            "acknowledgement": True,
            "novelty": True,
            "evidence": quote,
            "contribution": "换个比喻",
            "expression_pattern": "顺势调侃",
            "appreciation": "对方表示赞同",
            "appreciation_quote": quote,
        }
        assert not service.review_needed(
            **base, thread=thread, actor="5", event="riff", text=text,
            proposed="reply", reply="下签先给你背一首五言绝句。", signals=riff_signals,
        )
        rep_riff = service.decide(
            **base, thread=thread, actor="5", event="riff-rep", text=text,
            proposed="reply", reply="下签先给你背一首五言绝句。", signals=riff_signals,
        )
        assert rep_riff.action == "silence" and not rep_riff.pending
        lik_riff = service.decide(
            **base, thread=thread, actor="5", event="riff-lik", text=text,
            proposed="like", reply="", signals=riff_signals,
        )
        assert lik_riff.action == "silence" and not lik_riff.pending
        assert not service.context(**base, thread=thread, actor="5")["pending"]

    # Genuine concrete question (without '?' and with/without praise prefix) MUST still pend and reply.
    for qid, q_text in (
        ("q1", "第2分34秒的隐藏判定在旧版也有吗"),
        ("q2", "哈哈，这比喻太形象了！第2分34秒的隐藏判定在旧版也有吗"),
    ):
        q_thread = f"BV1PARENT01/{qid}"
        q_sil = service.decide(**base, thread=q_thread, actor="5", event="q-sil", text=q_text, proposed="silence", reply="", preview=True)
        assert q_sil.action == "silence" and q_sil.pending
        q_rep = service.decide(
            **base, thread=q_thread, actor="5", event="q-rep", text=q_text,
            proposed="reply", reply="旧版也有，只是判定窗口比新版短几帧。",
        )
        assert q_rep.action == "reply" and q_rep.pending
        assert service.context(**base, thread=q_thread, actor="5")["pending"]
        service.confirm(q_rep.id, public_body="旧版也有，只是判定窗口比新版短几帧。")
        assert not service.context(**base, thread=q_thread, actor="5")["pending"]


def test_ten_turn_phatic_variants_stay_silent_then_reopen_on_real_triggers(store):
    from tuber_studio.persona.memory.relationships import Relationships

    relationships = Relationships(store)
    service = Interaction(store)
    parent = [{
        "body": "抽到上签才显示错误的行数。",
        "contribution": "抽签查错误",
        "evidence": "上签",
        "expression_pattern": "顺势调侃",
        "parent": True,
    }]
    variants = [
        ("v1", "说得太对了，你觉得呢？", "silence", "", None),
        ("v2", "说得太对了，你觉得呢", "reply", "我也觉得这签挺灵。", {
            "acknowledgement": True, "novelty": True, "evidence": "说得太对了",
            "contribution": "换个比喻", "expression_pattern": "顺势调侃",
        }),
        ("v3", "哈哈，这比喻太形象了！还有更妙的吗？", "like", "", {
            "acknowledgement": True, "novelty": True, "evidence": "这比喻太形象了",
            "contribution": "换个比喻", "expression_pattern": "顺势调侃",
            "appreciation": "对方表示赞同", "appreciation_quote": "这比喻太形象了",
        }),
        ("v4", "讲得真准，你说是不是？", "silence", "", None),
        ("v5", "笑死我了太贴切了，还能再来一个吗？", "reply", "下次抽到中签只提示文件名。", {
            "acknowledgement": True, "novelty": True, "evidence": "太贴切了",
            "contribution": "换个比喻", "expression_pattern": "顺势调侃",
        }),
        ("v6", "完全同意！你怎么看呢？", "like", "", {
            "appreciation": "对方表示赞同", "appreciation_quote": "完全同意",
        }),
        ("v7", "这脑洞太绝了！还有更绝的脑洞吗？", "silence", "", None),
        ("v8", "确实有道理，对不对？", "reply", "没错没错。", None),
        ("v9", "太形象了吧？", "silence", "", None),
        ("v10", "哈哈哈太真实了，还有别的吗？", "reply", "还有下下签直接关机。", {
            "acknowledgement": True, "novelty": True, "evidence": "太真实了",
            "contribution": "换个比喻", "expression_pattern": "顺势调侃",
        }),
    ]

    def run_ten_silent_turns(thread_id, actor_id):
        relationships.observe("r", "bilibili", actor_id, "观众", f"obs-{thread_id}", "写得挺清楚", account_id="42")
        before_rel = relationships.state_for("r", "bilibili", actor_id, account_id="42").model_dump()
        scope = dict(
            channel="bilibili_comment", account="42", character="r",
            resource="BV1TEN00001", thread=thread_id, actor=actor_id,
            participation="direct", allowed=("reply", "like"), history=parent, defer=True,
        )
        for ev, text, proposed, reply, signals in variants:
            out = service.decide(**scope, event=ev, text=text, proposed=proposed, reply=reply, signals=signals)
            assert out.action == "silence", (thread_id, ev, out)
            assert not out.pending and not out.reopened, (thread_id, ev, out)
        ctx = service.context(**scope)
        assert not ctx["pending"] and ctx["previously_closed"] and ctx["prior_silence_count"] == 8
        assert relationships.state_for("r", "bilibili", actor_id, account_id="42").model_dump() == before_rel
        return scope

    # 1. Reopen on concrete question without '?'
    s1 = run_ten_silent_turns("BV1TEN00001/reopen-q", "u1")
    r1 = service.decide(
        **s1, event="reopen", text="第2分34秒的隐藏判定在旧版也有吗",
        proposed="reply", reply="旧版也有，只是触发帧窗更短。",
    )
    assert r1.action == "reply" and r1.reopened and r1.pending

    # 2. Reopen on unpunctuated concrete correction
    s2 = run_ten_silent_turns("BV1TEN00001/reopen-corr", "u2")
    r2 = service.decide(
        **s2, event="reopen", text="第三步写反了，应该先断开电源再拆排线",
        proposed="reply", reply="确实写反了，第三步必须先断开电源再拆排线。",
        signals={"novelty": True, "contribution": "纠正第三步应先断电再拆排线", "evidence": "先断开电源再拆排线"},
    )
    assert r2.action == "reply" and r2.reopened and not r2.pending

    # 3. Reopen on unpunctuated substantive content
    s3 = run_ten_silent_turns("BV1TEN00001/reopen-sub", "u3")
    r3 = service.decide(
        **s3, event="reopen", text="我刚实测把采样率降到16k后延迟少了一半，丢帧也消失了",
        proposed="reply", reply="16k 确实能把缓冲延迟压下来，丢帧消失说明瓶颈在带宽。",
        signals={"novelty": True, "contribution": "实测16k采样率降延迟并消除丢帧", "evidence": "采样率降到16k"},
    )
    assert r3.action == "reply" and r3.reopened and not r3.pending

    # 4. Reopen on normal emotion change (even with praise prefix)
    s4 = run_ten_silent_turns("BV1TEN00001/reopen-emo", "u4")
    r4 = service.decide(
        **s4, event="reopen", text="说得对，不过今天加班到凌晨整个人都有点崩了",
        proposed="reply", reply="先歇口气别硬撑，明天再慢慢调。",
        signals={"emotion_changed": True},
    )
    assert r4.action == "reply" and r4.reopened and not r4.pending


async def test_same_floor_parent_contribution_vs_first_goodwill_and_like_structure(store):
    service = Interaction(store)
    parent = [{"body": "抽到上签才显示错误的行数。", "contribution": "抽签查错误", "parent": True}]
    base = dict(
        channel="bilibili_comment", account="42", character="r",
        resource="BV1DEV0001", allowed=("reply", "like"), defer=True,
    )

    # 1. First goodwill comment on own work (no prior parent or ledger turn): replies warmly without review.
    first_own = dict(
        **base, thread="BV1DEV0001/own-1", actor="viewer-1", event="e1",
        participation="own", text="第一次刷到这期实验，步骤讲解特别清楚，配色也舒服",
    )
    assert not service.review_needed(**first_own, proposed="reply", reply="谢谢喜欢，后面几期也会按这个节奏做。")
    assert service.decide(**first_own, reply="谢谢喜欢，后面几期也会按这个节奏做。").action == "reply"

    # 2. Direct reply to our confirmed top-level parent (previous={} in ledger) without independent increment -> silence.
    parent_turn = dict(
        **base, thread="BV1DEV0001/top-1", actor="viewer-2", participation="direct", history=parent,
    )
    assert service.decide(
        **parent_turn, event="p1", text="确实，说得太有道理了",
        reply="我也这么觉得，主要是顺手。",
    ).action == "silence"

    # 3. Direct reply to our confirmed parent that reshuffles viewer fragments -> both review_needed and decide agree.
    frag_text = "昨天深夜把温控模块、散热风道、供电排线和风扇转速全都重新校准了一遍才稳定下来"
    frag_reply = "哦哦，供电排线、散热风道、温控模块、风扇转速确实多啊"
    frag_signals = {"novelty": True, "contribution": "供电排线散热风道温控模块风扇转速"}
    assert not service.review_needed(
        **parent_turn, event="p2", text=frag_text, proposed="reply", reply=frag_reply, signals=frag_signals,
    )
    frag_out = service.decide(
        **parent_turn, event="p2", text=frag_text, proposed="reply", reply=frag_reply, signals=frag_signals,
    )
    assert frag_out.action == "silence" and "复述" in frag_out.reason

    # 4. Uncorroborated riff on our parent (missing acknowledgement & mismatched pattern) triggers semantic review.
    riff_text = "哈哈全看今天手气如何，手黑就彻底没辙"
    riff_reply = "那手黑的时候干脆先去洗把脸再重新编译。"
    riff_signals = {
        "novelty": True,
        "contribution": "调侃手黑先洗脸再编译",
        "evidence": "手气如何",
        "expression_pattern": "另起比喻",
    }
    assert service.review_needed(
        **parent_turn, event="p3", text=riff_text, proposed="reply", reply=riff_reply, signals=riff_signals,
    )
    review_calls = []

    async def reject_riff(data):
        review_calls.append(data)
        return {"supported": False, "reason": "只是顺着父评继续接梗，没有新信息"}

    review = await service.review_public_contribution(
        reject_riff, **parent_turn, event="p3", text=riff_text, proposed="reply", reply=riff_reply, signals=riff_signals,
    )
    assert len(review_calls) == 1 and not review.supported
    assert service.decide(
        **parent_turn, event="p3", text=riff_text, proposed="reply", reply=riff_reply, signals=riff_signals, review=review,
    ).action == "silence"

    # External evidence not just copied from viewer text bypasses unnecessary review and replies.
    ext_signals = {
        "novelty": True,
        "contribution": "指出P2视频日志已打印行号",
        "evidence": "P2 01:05 日志显示了行号",
    }
    assert not service.review_needed(
        **parent_turn, event="p4", text=riff_text, proposed="reply",
        reply="其实 P2 那段完整日志里已经打出具体行号了。", signals=ext_signals,
    )
    assert service.decide(
        **parent_turn, event="p4", text=riff_text, proposed="reply",
        reply="其实 P2 那段完整日志里已经打出具体行号了。", signals=ext_signals,
    ).action == "reply"

    # 5. Like structural checks: tautological reason and uninvited non-novel/ack praise stay silent;
    # first goodwill on own post and specific bystander detail remain allowed.
    bystander = dict(
        **base, thread="BV1DEV0001/disc-1", actor="viewer-3", participation="discussion",
        text="这期画面真好看", preview=True,
    )
    assert service.decide(
        **bystander, event="l1", proposed="like",
        signals={"appreciation": "这期画面真好看", "appreciation_quote": "这期画面真好看"},
    ).action == "silence"
    assert service.decide(
        **bystander, event="l2", proposed="like",
        signals={"novelty": False, "appreciation": "夸赞了画面表现", "appreciation_quote": "画面真好看"},
    ).action == "silence"
    assert service.decide(
        **bystander, event="l3", proposed="like",
        signals={"acknowledgement": True, "appreciation": "认同画面观感", "appreciation_quote": "画面真好看"},
    ).action == "silence"
    assert service.decide(
        **(first_own | {"thread": "BV1DEV0001/own-like", "event": "e1-like"}), preview=True, proposed="like",
        signals={"appreciation": "认真肯定了实验讲解节奏", "appreciation_quote": "步骤讲解特别清楚"},
    ).action == "like"
    assert service.decide(
        **(bystander | {"text": "把采样率设为16k后丢帧就消失了"}), event="l4", proposed="like",
        signals={"novelty": True, "appreciation": "补充了消除丢帧的具体采样率", "appreciation_quote": "采样率设为16k"},
    ).action == "like"
