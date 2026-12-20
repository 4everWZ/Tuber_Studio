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
