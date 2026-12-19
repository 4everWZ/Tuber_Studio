"""A new source reference is not a different idea. A new fact can still reopen a topic."""
import pytest

from tuber_studio.core.expression import repeated_expression
from tuber_studio.core.models import InteractionSignals
from tuber_studio.core.store import Store
from tuber_studio.operations.kernel.control import OperationsControl
from tuber_studio.operations.kernel.public_expression import public_history, reserve_expression
from tuber_studio.persona.interaction import Interaction


def test_two_reads_same_idea_and_independent_update_across_restart(store, settings):
    character = store.character()
    scope = dict(account="account", character=character["id"], resource="sample-resource")
    point = "煎之前先让菌菇吐水"
    old = "先空锅煸到不冒水汽。"
    new = "先等水分蒸发再倒油也行。"
    different = "剩下的汁冷冻起来可以做汤底。"
    decisions = Interaction(store)
    signals = dict(novelty=True, relevant=True, contribution=point, evidence="public:21536487021233")

    def propose(n, body, **args):
        return decisions.decide(
            **scope, channel="comment", thread=str(n), actor=f"visitor{n}", event=str(n),
            participation="discussion", text="厨房里试了不同做法", reply=body, signals=signals | args,
            history=public_history(store, **scope), defer=True,
        )

    first = propose(1, old)
    second = propose(2, new, evidence="public:98764032104919")
    assert first.action == second.action == "reply"
    write = OperationsControl(store)
    token = write.reserve("account", character, "thread1", "comments", admission_hook=lambda t:
                          reserve_expression(store, t, **scope, text=old, decision=first.id))
    write.finish(token, "uncertain")
    reopened = Store(settings.runtime / "test.sqlite3", [])
    try:
        # A fresh writer may recover a queued draft before the first new generation.
        sender = OperationsControl(reopened)

        def claim(number, text, turn):
            return sender.reserve("account", character, f"thread{number}", "browsing", admission_hook=lambda t:
                                  reserve_expression(reopened, t, **scope, text=text, decision=turn.id))

        with pytest.raises(ValueError, match="待核对"):
            claim(2, new, second)
        assert not public_history(reopened, **scope)
        reopened.execute("INSERT INTO operation_write_resolutions VALUES(?,?,?)", (token, '{"rpid":"11"}', 20))
        with pytest.raises(ValueError, match="观点"):
            claim(2, new, second)
        assert propose(3, new, evidence="不同评论下的摘录").action == "silence"
        update = propose(4, different, contribution="滤出的汤汁可另做冷冻汤底", evidence="P2 01:30")
        assert update.action == "reply"
        sender.finish(claim(4, different, update), "published", receipt={"rpid": "12"})
        assert {row["body"] for row in public_history(store, **scope)} == {old, different}
    finally:
        reopened.close()


def test_old_untagged_refrain_versus_a_new_fact():
    history = [{"body": "干豆腐跟海绵似的，炖汤要先冲清水。"}]
    repeated = "干豆腐泡水跟海绵吸水似的，不挤干又回到锅里了。"
    assert repeated_expression(repeated, InteractionSignals(), history)
    assert not repeated_expression(
        "干豆腐跟海绵似的，冷冻时冰晶会撑开孔隙。",
        InteractionSignals(novelty=True, contribution="冰晶撑开细孔", evidence="第二段冷冻后切开"), history,
    )
    assert not repeated_expression("好啊，来看看这个角度。", InteractionSignals(), [{"body": "好啊，下次见。"}])
    assert not repeated_expression("这一段反转很有意思。", InteractionSignals(), history)


def test_reported_change_in_measurement_needs_matching_text_and_evidence(store):
    char = store.character()
    scope = dict(account="acct", character=char["id"], resource="sample")
    old = "测量时把探头调到十倍，输出电压稳定在12伏。"
    new = "测量时把探头调到十倍，输出电压稳定在24伏。"
    signal = InteractionSignals(novelty=True, contribution="十倍探头测得电压是24伏", evidence="P2 01:30")
    history = [{"body": old, "contribution": "十倍探头测得电压是12伏"}]
    assert repeated_expression(old, signal, history)
    assert repeated_expression(new, signal.model_copy(update={"evidence": ""}), history)
    assert repeated_expression(new, signal.model_copy(update={"contribution": "重测读数"}), history)
    service = Interaction(store)
    turn = service.decide(**scope, channel="comment", thread="root", actor="a", event="new",
                          text=old, reply=new, signals=signal, participation="discussion", history=history, defer=True)
    assert turn.action == "reply"
    write = OperationsControl(store)

    def send(n, text, decision=""):
        return write.reserve("acct", char, n, "comments", admission_hook=lambda token:
                             reserve_expression(store, token, **scope, text=text, decision=decision))

    token = send("old", old)
    with pytest.raises(ValueError, match="待核对"):
        send("new", new, turn.id)
    write.finish(token, "published", receipt={"rpid": "21"})
    write.finish(send("new", new, turn.id), "published", receipt={"rpid": "22"})
    with pytest.raises(ValueError, match="相同表达"):
        send("repeat", new, turn.id)


def test_cross_scope_proposal_and_changed_text_cannot_supply_public_evidence(store):
    actor = store.character()
    body = "后半段改成了红灯。"
    owner = dict(account="a", character=actor["id"])
    turn = Interaction(store).decide(
        **owner, resource="video", actor="one", thread="root", event="comment", channel="video",
        text="怎么换颜色？", reply=body, signals={"contribution": "第二段改为红灯"}, defer=True,
    )
    assert Interaction.proposal(store, turn.id, body, **owner).contribution
    for scope in [dict(account="other", character=actor["id"]), dict(account="a", character="other")]:
        assert not Interaction.proposal(store, turn.id, body, **scope).contribution
    assert not Interaction.proposal(store, turn.id, "编辑后的新稿", **owner).contribution
