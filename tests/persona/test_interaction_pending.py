"""Independent tests for separating prior obligations from current-turn self-reported pending."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from tuber_studio.core.store import Store
from tuber_studio.persona.interaction import Interaction, PublicContributionReview


def _public_scope(**overrides):
    base = dict(
        channel="bilibili_comment",
        account="acct-1",
        character="role-a",
        resource="BV1PEND0001",
        thread="BV1PEND0001/100",
        actor="viewer-1",
        participation="direct",
        defer=True,
    )
    return base | overrides


def _open_due_rows(store, *, event_id: str | None = None):
    if event_id is not None:
        return store.all(
            "SELECT id, action, pending, reopened, due, settles FROM interaction_decisions WHERE id=?",
            (event_id,),
        )
    return store.all(
        "SELECT id, action, pending, reopened, due, settles FROM interaction_decisions WHERE due=1"
    )


def test_public_closed_thread_blocks_non_novel_self_reported_question_and_pending_without_self_excitation(store):
    service = Interaction(store)
    scope = _public_scope(thread="BV1PEND0001/closed-1")
    parent = [{"body": "鳍片背面风速和漏风得一起看。", "contribution": "结合背面风速与漏风判断", "parent": True}]

    first = service.decide(
        **scope,
        event="e1",
        text="前面看风挺大怎么散热还是不行？",
        reply="鳍片背面风速和漏风得一起看。",
    )
    assert first.action == "reply"
    service.confirm(first.id, public_body="鳍片背面风速和漏风得一起看。")

    closed = service.decide(
        **scope,
        event="e2",
        text="明白了，谢谢！",
        reply="不客气。",
        signals={"acknowledgement": True},
        history=parent,
    )
    assert closed.action == "silence" and not closed.pending
    assert service.context(**scope, history=parent)["previously_closed"]
    assert not service.context(**scope, history=parent)["pending"]

    # Three consecutive rephrased praise + generic prompts falsely flagged question=True, pending=True, novelty=False.
    flattery_turns = [
        (
            "e3",
            "reply",
            "抓住本质才是关键。能再分享一些独到见解吗？",
            "独到见解也就这点：鳍片背面风得够大，前面才别装没看见。",
            {"novelty": False, "question": True, "pending": True},
        ),
        (
            "e4",
            "reply",
            "说得太透彻了，你觉得如何？",
            "就是得看实际风道。",
            {"novelty": False, "question": True, "pending": True},
        ),
        (
            "e5",
            "silence",
            "讲得真有启发，还能再展开聊聊吗？",
            "",
            {"novelty": False, "question": True, "pending": True},
        ),
    ]
    for ev, proposed, text, reply, signals in flattery_turns:
        out = service.decide(
            **scope,
            event=ev,
            text=text,
            proposed=proposed,
            reply=reply,
            signals=signals,
            history=parent,
        )
        assert out.action == "silence", (ev, out)
        assert not out.pending and not out.reopened, (ev, out)
        row = _open_due_rows(store, event_id=out.id)[0]
        assert row["due"] == 0 and row["pending"] == 0 and row["settles"] == 0
        ctx = service.context(**scope, history=parent)
        assert not ctx["pending"] and ctx["previously_closed"]

    assert _open_due_rows(store) == []

    # Real new measurement after closure MUST reopen cleanly.
    reopened = service.decide(
        **scope,
        event="e6",
        text="我把探头放到鳍片后 2cm 实测风速只有 0.7m/s，比进风口低一半，这样正常吗？",
        reply="鳍片后 2cm 掉到 0.7m/s 说明风压衰减偏大，可以检查侧边漏风。",
        signals={
            "novelty": True,
            "question": True,
            "contribution": "补充鳍片后2cm实测0.7m/s并排查侧边漏风",
            "evidence": "鳍片后 2cm 实测风速只有 0.7m/s",
        },
        history=parent,
    )
    assert reopened.action == "reply" and reopened.reopened and reopened.pending
    service.confirm(reopened.id, public_body="鳍片后 2cm 掉到 0.7m/s 说明风压衰减偏大，可以检查侧边漏风。")
    assert not service.context(**scope, history=parent)["pending"]

    # Subsequent empty flattery after reopen closes again with zero leaked pending.
    again = service.decide(
        **scope,
        event="e7",
        text="分析得太到位了，能再分享些独到观点吗？",
        reply="也就是实测出来的。",
        signals={"novelty": False, "question": True, "pending": True},
        history=parent,
    )
    assert again.action == "silence" and not again.pending and not again.reopened
    assert _open_due_rows(store) == []


@pytest.mark.parametrize("participation", ["direct", "own", "discussion"])
def test_public_first_round_and_unclosed_parent_block_non_novel_flattery_pending(store, participation):
    service = Interaction(store)
    parent = [{"body": "抽到上签才显示错误的行数。", "contribution": "抽签查错误", "parent": True}]

    # 1. Literal first round (empty ledger, no parent): praise + generic prompt with novelty=False, question=True, pending=True.
    first_cases = [
        ("f1", "抓住本质才是关键。能再分享一些独到见解吗？"),
        ("f2", "第3点抓得太准了！能再多聊聊吗？"),
        ("f3", "讲得太有道理了，你觉得如何？"),
    ]
    for ev, text in first_cases:
        scope = _public_scope(
            thread=f"BV1PEND0001/first-{participation}-{ev}",
            participation=participation,
        )
        out = service.decide(
            **scope,
            event=ev,
            text=text,
            reply="也就这点想法，继续交流。",
            signals={"novelty": False, "question": True, "pending": True},
        )
        assert out.action == "silence", (participation, ev, out)
        assert not out.pending and not out.reopened, (participation, ev, out)
        assert not service.context(**scope)["pending"]

        # Follow-up turn must not see any leaked pending state.
        follow = service.decide(
            **scope,
            event=f"{ev}-next",
            text="说得太好了，还有更多看法可以分享吗？",
            reply="哈哈谢谢。",
            signals={"novelty": False, "question": True, "pending": True},
        )
        assert follow.action == "silence" and not follow.pending

    # 2. First turn under a confirmed parent (no prior silence in ledger, previously_closed=False).
    if participation == "direct":
        parent_scope = _public_scope(thread="BV1PEND0001/parent-first")
        p1 = service.decide(
            **parent_scope,
            event="pf1",
            text="抓住本质才是关键。能再分享一些独到见解吗？",
            reply="独到见解也就这点。",
            signals={"novelty": False, "question": True, "pending": True},
            history=parent,
        )
        assert p1.action == "silence" and not p1.pending and not p1.reopened
        assert not service.context(**parent_scope, history=parent)["pending"]

        # Phatic praise under confirmed parent even when novelty is omitted (None) and pending=True.
        phatic_scope = _public_scope(thread="BV1PEND0001/parent-phatic-pending")
        p2 = service.decide(
            **phatic_scope,
            event="pf2",
            text="说得太对了，你觉得如何？",
            reply="我也这么觉得。",
            signals={"question": True, "pending": True},
            history=parent,
        )
        assert p2.action == "silence" and not p2.pending and not p2.reopened
        assert not service.context(**phatic_scope, history=parent)["pending"]

    assert _open_due_rows(store) == []


def test_public_rejected_reply_never_fabricates_due_from_declared_pending(store):
    service = Interaction(store)
    scope = _public_scope(thread="BV1PEND0001/rejected-1")

    # 1. Review rejection with novelty=True, pending=True must not persist due=1.
    rejected_review = service.decide(
        **scope,
        event="rej-review",
        text="这思路挺有意思的，后面接着试试看",
        reply="行，回头我再换个比喻继续说。",
        signals={"novelty": True, "pending": True, "contribution": "换个比喻继续说"},
        review=PublicContributionReview(supported=False, reason="仅沿原思路延展，没有新信息"),
    )
    assert rejected_review.action == "silence" and not rejected_review.pending
    assert not service.context(**scope)["pending"]

    # 2. Unauthorized action with pending=True must not persist due=1.
    unauth = service.decide(
        **_public_scope(thread="BV1PEND0001/rejected-2", allowed=()),
        event="rej-unauth",
        text="明天一起看看新版本",
        reply="好，明天看。",
        signals={"novelty": True, "pending": True},
    )
    assert unauth.action == "silence" and not unauth.pending
    assert not service.context(**_public_scope(thread="BV1PEND0001/rejected-2"))["pending"]

    # 3. Empty reply with pending=True must not persist due=1.
    empty = service.decide(
        **_public_scope(thread="BV1PEND0001/rejected-3"),
        event="rej-empty",
        text="明天帮我看看新版参数",
        reply="   ",
        signals={"novelty": True, "pending": True},
    )
    assert empty.action == "silence" and not empty.pending
    assert not service.context(**_public_scope(thread="BV1PEND0001/rejected-3"))["pending"]

    assert _open_due_rows(store) == []


def test_genuine_technical_qa_measurement_correction_and_emotion_help_preserved(store):
    service = Interaction(store)

    # 1. First-round concrete technical Q&A works with novelty=None, novelty=True, and even mis-tagged novelty=False.
    for idx, (text, signals) in enumerate(
        [
            ("专栏里的数据单位是毫秒吗？", {"question": True}),
            ("旧风扇 12V 接 5V 降压线会不会停转？", {"question": True, "novelty": True}),
            ("旧风扇 12V 接 5V 降压线会不会停转？", {"question": True, "novelty": False}),
            ("散热片背面风速太小怎么测？", {"question": True, "novelty": False}),
        ],
        start=1,
    ):
        scope = _public_scope(thread=f"BV1PEND0002/tech-{idx}")
        out = service.decide(
            **scope,
            event=f"tq-{idx}",
            text=text,
            reply="12V 接 5V 容易低于起转电压，建议看规格书最低启动电压并用风速计贴近背面测。",
            signals=signals,
        )
        assert out.action == "reply" and out.pending, (idx, out)
        service.confirm(out.id, public_body="12V 接 5V 容易低于起转电压。")
        assert not service.context(**scope)["pending"]

    # 2. First comment on own video with unrelated history on the same resource (no parent, no prior with this actor).
    own_scope = _public_scope(thread="BV1PEND0002/own-new-viewer", actor="viewer-fresh", participation="own")
    unrelated_history = [{"body": "上一楼回复了另一个观众关于麦克风的问题。"}]
    own_q = service.decide(
        **own_scope,
        event="own-q1",
        text="旧风扇 12V 接 5V 会不会起转不了？",
        reply="很多 12V 风扇 5V 确实起转不了，建议至少试 7V。",
        signals={"question": True, "novelty": False},
        history=unrelated_history,
    )
    assert own_q.action == "reply" and own_q.pending

    # 3. Closed thread reopens on concrete correction (even without question mark) and on emotion求助 (even with novelty=False).
    for label, text, reply, signals in [
        (
            "correction",
            "第三步写反了，应该先断开电源再拔排线，不然会短路",
            "确实写反了，第三步必须先断电再拔排线。",
            {"novelty": False, "correction": True, "contribution": "纠正应先断电再拔排线", "evidence": "先断开电源再拔排线"},
        ),
        (
            "measurement",
            "刚拿热成像扫了一遍，MOS 管温度到了 89 度，比你估计的高 20 度",
            "89 度确实偏高了，得优先给供电区补直吹风道。",
            {"novelty": True, "contribution": "补充热成像89度实测数据", "evidence": "MOS 管温度到了 89 度"},
        ),
        (
            "emotion",
            "练透视画了一周还是歪的，真的快想放弃了",
            "先歇一天别硬磕，明天只练画十个杯口找找手感。",
            {"novelty": False, "emotion_changed": True},
        ),
    ]:
        scope = _public_scope(thread=f"BV1PEND0002/reopen-{label}")
        closed = service.decide(
            **scope,
            event=f"close-{label}",
            text="好呀",
            reply="嗯嗯",
            signals={"acknowledgement": True},
        )
        assert closed.action == "silence" and not closed.pending
        reopened = service.decide(
            **scope,
            event=f"open-{label}",
            text=text,
            reply=reply,
            signals=signals,
        )
        assert reopened.action == "reply" and reopened.reopened, (label, reopened)


def test_concrete_commitments_unanswered_retry_and_receipt_ordering(store):
    service = Interaction(store)

    # 1. Active public thread concrete commitment persists across confirm until explicitly resolved.
    c_scope = _public_scope(thread="BV1PEND0003/commit-1")
    turn1 = service.decide(
        **c_scope,
        event="c1",
        text="散热曲线明天整理好发你",
        reply="好，发过来我帮你看。",
        signals={"pending": True},
    )
    assert turn1.action == "reply" and turn1.pending
    proposal = service.bound_proposal(
        store, turn1.id, "好，发过来我帮你看。", account=c_scope["account"], character=c_scope["character"]
    )
    assert proposal is not None and proposal.pending is True
    service.confirm(turn1.id, public_body="好，发过来我帮你看。")
    assert service.context(**c_scope)["pending"]

    # Follow-up on the existing obligation works even when model marks novelty=False.
    turn2 = service.decide(
        **c_scope,
        event="c2",
        text="曲线已经发在楼里了，帮我看一眼？",
        reply="看到了，中段风压曲线掉得比较快，建议调高 20% 占空比。",
        signals={"novelty": False, "question": True, "resolved": True},
    )
    assert turn2.action == "reply" and turn2.pending
    # Still pending before delivery receipt arrives!
    assert service.context(**c_scope)["pending"]
    service.confirm(turn2.id, public_body="看到了，中段风压曲线掉得比较快，建议调高 20% 占空比。")
    assert not service.context(**c_scope)["pending"]

    # 2. Closed public thread reopens on concrete NEW commitment (novelty=True, pending=True).
    closed_scope = _public_scope(thread="BV1PEND0003/commit-closed")
    assert service.decide(**closed_scope, event="cl0", text="嗯嗯", reply="好", signals={"acknowledgement": True}).action == "silence"
    new_commit = service.decide(
        **closed_scope,
        event="cl1",
        text="周末我把实测风速曲线发过来，到时候帮我复核一下",
        reply="行，周末发过来我帮你复核。",
        signals={"novelty": True, "pending": True, "contribution": "约定周末复核风速曲线"},
    )
    assert new_commit.action == "reply" and new_commit.reopened and new_commit.pending
    service.confirm(new_commit.id, public_body="行，周末发过来我帮你复核。")
    assert service.context(**closed_scope)["pending"]

    # Voluntary silence holding a genuine new commitment keeps due=1; self-resolved silence clears it.
    hold_scope = _public_scope(thread="BV1PEND0003/commit-hold")
    held = service.decide(
        **hold_scope,
        event="h1",
        text="我明天测完再发完整数据，先不用回",
        proposed="silence",
        reply="",
        signals={"novelty": True, "pending": True},
    )
    assert held.action == "silence" and held.pending
    assert service.context(**hold_scope)["pending"]
    cleared = service.decide(
        **hold_scope,
        event="h2",
        text="不用啦我已经自己排查出来了",
        proposed="silence",
        reply="",
        signals={"resolved": True},
    )
    assert cleared.action == "silence" and not cleared.pending
    assert not service.context(**hold_scope)["pending"]

    # 3. Unanswered question retry: skipped question keeps due=1 so a subsequent nudge gets answered.
    retry_scope = _public_scope(thread="BV1PEND0003/retry-1")
    skipped_q = service.decide(
        **retry_scope,
        event="rq1",
        text="旧风扇 12V 接 5V 会不会停转？",
        proposed="silence",
        reply="",
        signals={"desire": 0},
    )
    assert skipped_q.action == "silence" and skipped_q.pending
    assert service.context(**retry_scope)["pending"]
    nudge = service.decide(
        **retry_scope,
        event="rq2",
        text="刚才那个问题还没回呢",
        reply="12V 接 5V 容易低于起转电压导致停转。",
        signals={"novelty": False, "resolved": True},
    )
    assert nudge.action == "reply" and nudge.pending
    service.confirm(nudge.id, public_body="12V 接 5V 容易低于起转电压导致停转。")
    assert not service.context(**retry_scope)["pending"]

    # 4. Out-of-order and duplicate receipts preserve newer obligations and stay idempotent.
    ord_scope = _public_scope(thread="BV1PEND0003/order-1")
    o1 = service.decide(**ord_scope, event="o1", text="第一步电压测多少？", reply="测 12V。")
    o2 = service.decide(
        **ord_scope, event="o2", text="好的明白了，已测完 12V", reply="那就稳了。", signals={"resolved": True}
    )
    o3 = service.decide(
        **ord_scope,
        event="o3",
        text="明天我再把满载温度发给你看下",
        reply="好，明天发我。",
        signals={"novelty": True, "pending": True, "contribution": "约定明天看满载温度"},
    )
    # Confirm o2 BEFORE o1: clears o1 & o2, preserves newer o3.
    service.confirm(o2.id, public_body="那就稳了。")
    service.confirm(o2.id, public_body="那就稳了。")
    service.confirm(o1.id, public_body="测 12V。")
    assert service.context(**ord_scope)["pending"]
    assert _open_due_rows(store, event_id=o1.id)[0]["due"] == 0
    assert _open_due_rows(store, event_id=o2.id)[0]["due"] == 0
    assert _open_due_rows(store, event_id=o3.id)[0]["due"] == 1
    # Confirming o3 does not clear o3 (settles=0); explicit o4 resolved+confirm clears o3.
    service.confirm(o3.id, public_body="好，明天发我。")
    assert service.context(**ord_scope)["pending"]
    o4 = service.decide(
        **ord_scope, event="o4", text="满载 62 度，不用操心啦", proposed="silence", reply="", signals={"resolved": True}
    )
    assert o4.action == "silence" and not o4.pending
    assert not service.context(**ord_scope)["pending"]


def test_preview_idempotency_persistence_and_scope_isolation_across_reopen(settings, store):
    path = settings.runtime / "pending_persist.sqlite3"
    db = Store(path, [])
    try:
        service = Interaction(db)
        scope = _public_scope(thread="BV1PEND0004/iso-1")

        # Preview writes nothing and never interferes with subsequent real decision.
        preview_out = service.decide(
            **scope,
            event="ev-preview",
            text="抓住本质才是关键。能再分享一些独到见解吗？",
            reply="独到见解也就这点。",
            signals={"novelty": False, "question": True, "pending": True},
            preview=True,
        )
        assert preview_out.action == "silence" and not preview_out.pending
        assert db.all("SELECT * FROM interaction_decisions") == []
        assert not service.context(**scope)["previously_closed"]

        # Non-preview records clean silence with due=0, and repeat event is idempotent duplicate.
        real_out = service.decide(
            **scope,
            event="ev-preview",
            text="抓住本质才是关键。能再分享一些独到见解吗？",
            reply="独到见解也就这点。",
            signals={"novelty": False, "question": True, "pending": True},
        )
        assert not real_out.duplicate and real_out.action == "silence" and not real_out.pending
        dup = service.decide(
            **scope,
            event="ev-preview",
            text="完全不同的文本",
            reply="不应执行",
            signals={"novelty": True, "question": True},
        )
        assert dup.duplicate and dup.action == "silence" and not dup.pending

        # Create a real open obligation on scope_open and verify strict isolation across floor, resource, actor, character.
        scope_open = _public_scope(thread="BV1PEND0004/floor-a")
        open_turn = service.decide(
            **scope_open,
            event="open-1",
            text="明天帮我复核一下新版参数",
            reply="收到，明天复核。",
            signals={"pending": True},
        )
        assert open_turn.action == "reply" and open_turn.pending
        service.confirm(open_turn.id, public_body="收到，明天复核。")
        assert service.context(**scope_open)["pending"]

        isolated_scopes = [
            scope_open | {"thread": "BV1PEND0004/floor-b"},
            scope_open | {"resource": "BV1OTHER0009", "thread": "BV1OTHER0009/floor-a"},
            scope_open | {"actor": "viewer-other"},
            scope_open | {"character": "role-b"},
            scope_open | {"account": "acct-2"},
        ]
        for other in isolated_scopes:
            assert not service.context(**other)["pending"], other
            blocked = service.decide(
                **other,
                event="flattery-isolated",
                text="抓住本质才是关键。能再分享一些独到见解吗？",
                reply="独到见解也就这点。",
                signals={"novelty": False, "question": True, "pending": True},
            )
            assert blocked.action == "silence" and not blocked.pending, other
    finally:
        db.close()

    # Reopen from disk: persisted due state and idempotency survive restart.
    reopened = Store(path, [])
    try:
        svc = Interaction(reopened)
        assert not svc.context(**scope)["pending"]
        assert svc.context(**scope)["previously_closed"]
        assert svc.context(**scope_open)["pending"]
        dup_after_restart = svc.decide(
            **scope_open,
            event="open-1",
            text="重试",
            reply="重试",
        )
        assert dup_after_restart.duplicate and dup_after_restart.action == "silence"
        assert svc.context(**scope_open)["pending"]
    finally:
        reopened.close()


@pytest.mark.parametrize("channel", ["bilibili_dm", "qq", "weixin", "voice"])
def test_private_channels_preserve_declared_pending_and_settlement(store, channel):
    service = Interaction(store)
    scope = dict(channel=channel, account="acct-1", character="role-a", thread="dm-peer", actor="peer-1")

    # Private ack with signal.pending=True still establishes an open commitment.
    p1 = service.decide(
        **scope,
        event="dm-1",
        text="知道了",
        reply="行，快递到了我提醒你。",
        signals={"topic": "快递", "pending": True},
        defer=True,
    )
    assert p1.action == "reply" and p1.pending
    service.confirm(p1.id)
    assert service.context(**scope)["pending"]

    # Private silence with signal.pending=True keeps waiting.
    p2 = service.decide(
        **scope,
        event="dm-2",
        text="语音测试结果出来了告诉我",
        proposed="silence",
        reply="",
        signals={"topic": "语音", "pending": True},
        defer=True,
    )
    assert p2.action == "silence" and p2.pending

    # Resolving one topic does not drop the other topic's obligation.
    done_pkg = service.decide(
        **scope,
        event="dm-3",
        text="快递收到了",
        reply="那就放心啦。",
        signals={"topic": "快递", "resolved": True},
        defer=True,
    )
    assert done_pkg.action == "reply"
    service.confirm(done_pkg.id)
    assert service.context(**scope)["pending"]  # "语音" still pending

    done_voice = service.decide(
        **scope,
        event="dm-4",
        text="语音结果我自己看了",
        proposed="silence",
        reply="",
        signals={"topic": "语音", "resolved": True},
        defer=True,
    )
    assert done_voice.action == "silence" and not done_voice.pending
    assert not service.context(**scope)["pending"]


async def test_public_comment_entry_and_revalidation_respect_prior_vs_declared_pending(store):
    from tuber_studio.core.models import InteractionSignals
    from tuber_studio.operations.channels.comments.interaction import (
        apply_public_turn,
        public_turn,
        revalidate_public_reply,
    )
    from tuber_studio.operations.kernel.models import ResponseDecision

    character = store.character()
    row = {"account_id": "42", "character_id": character["id"], "character_version": character["version"]}
    rt_reval = SimpleNamespace(
        relationships=SimpleNamespace(prompt_directive_view=lambda *a, **k: {}),
        identity_snapshot=lambda *a, **k: {"account_uid": "42", "character_id": character["id"], "identity_version": "v1"},
        browsing=None,
    )

    def make_thread(cid, text):
        return {
            "source": {"comment_id": cid, "parent_comment_id": "900", "author_uid": "88", "text": text},
            "parent": {"comment_id": "900", "author_uid": "42", "text": "鳍片背面风速和漏风得一起看。"},
            "target": {"bvid": "BV1ENTRY0001", "root": "900", "parent": cid},
            "addressing": {"is_reply_to_self": True, "source_parent_comment_id": "900", "source_root_comment_id": "900"},
        }

    # 1. Closed thread + Aqua-style flattery prompt with question=True, pending=True, novelty=False -> skipped, due=0.
    t_close = public_turn(store, row, make_thread("901", "好呀谢谢"), allow_public=True, allow_like=False, dynamic=False)
    await apply_public_turn(
        t_close,
        ResponseDecision(action="reply_public", reason="light_interaction", text="不客气", interaction=InteractionSignals(acknowledgement=True)),
    )
    t_flat = public_turn(
        store, row, make_thread("902", "抓住本质才是关键。能再分享一些独到见解吗？"),
        allow_public=True, allow_like=False, dynamic=False,
    )
    res_flat = await apply_public_turn(
        t_flat,
        ResponseDecision(
            action="reply_public",
            reason="specific_detail",
            text="独到见解也就这点：鳍片背面风得够大，前面才别装没看见。",
            interaction=InteractionSignals(novelty=False, question=True, pending=True),
        ),
    )
    assert res_flat.action == "skip"
    assert not t_flat[0].context(**t_flat[1])["pending"]

    # 2. Real new commitment reopens, persists pending=True in proposal, and passes pre-publish revalidation.
    commit_thread = make_thread("903", "周末我把实测风速曲线发过来，到时候帮我看看")
    t_commit = public_turn(store, row, commit_thread, allow_public=True, allow_like=False, dynamic=False)
    res_commit = await apply_public_turn(
        t_commit,
        ResponseDecision(
            action="reply_public",
            reason="specific_detail",
            text="行，周末发过来我帮你复核风速曲线。",
            interaction=InteractionSignals(novelty=True, pending=True, contribution="约定周末复核风速曲线"),
        ),
    )
    assert res_commit.action == "reply_public" and res_commit._interaction_id
    revalidate_public_reply(rt_reval, store, row, commit_thread, decision=res_commit._interaction_id, text=res_commit.text)
    t_commit[0].confirm(res_commit._interaction_id, public_body=res_commit.text)
    assert t_commit[0].context(**t_commit[1])["pending"]

    # 3. Follow-up answering the prior obligation stores pending=False in proposal (no pollution) and revalidates cleanly.
    follow_thread = make_thread("904", "曲线刚发出来了，帮看下吧？")
    t_follow = public_turn(store, row, follow_thread, allow_public=True, allow_like=False, dynamic=False)
    res_follow = await apply_public_turn(
        t_follow,
        ResponseDecision(
            action="reply_public",
            reason="specific_detail",
            text="看到了，中段风压掉得快，先把侧缝封住再测一次。",
            interaction=InteractionSignals(novelty=False, question=True, resolved=True),
        ),
    )
    assert res_follow.action == "reply_public" and res_follow._interaction_id
    saved_follow = t_follow[0].bound_proposal(
        store, res_follow._interaction_id, res_follow.text, account="42", character=character["id"]
    )
    assert saved_follow is not None and saved_follow.pending is False
    revalidate_public_reply(rt_reval, store, row, follow_thread, decision=res_follow._interaction_id, text=res_follow.text)
    t_follow[0].confirm(res_follow._interaction_id, public_body=res_follow.text)
    assert not t_follow[0].context(**t_follow[1])["pending"]


def test_closed_and_parent_direct_preserve_new_measurement_or_param_under_novelty_false(store):
    from tuber_studio.persona import interaction as interaction_mod
    from tuber_studio.persona import interaction_questions as questions_mod

    # Compatibility re-exports from persona.interaction remain identical to persona.interaction_questions.
    assert interaction_mod._is_substantive_question is questions_mod._is_substantive_question
    assert interaction_mod._accepts_declared_pending is questions_mod._accepts_declared_pending
    assert interaction_mod._text_question_kind is questions_mod._text_question_kind

    service = Interaction(store)

    # 1. Exact closed-thread repro: confirmed parent + closed silence, followed by new measurement (7.5V, 0.2m/s)
    # tagged question=True, pending=True, novelty=False -> MUST reopen & reply, then settle cleanly on confirm.
    parent_airflow = [{"body": "这里我好奇的是鳍片背面到底有多少风。", "parent": True}]
    scope_closed = _public_scope(thread="BV1FAN0001/100")
    closed = service.decide(
        **scope_closed,
        event="fan-close",
        text="确实挺好奇的",
        reply="嗯嗯",
        signals={"acknowledgement": True},
        history=parent_airflow,
    )
    assert closed.action == "silence" and not closed.pending

    repro_reply = "先核对探头朝向，再看缝隙。"
    reopened = service.decide(
        **scope_closed,
        event="fan-measure",
        text="我把探头从风扇口移到鳍片后，7.5V只剩0.2m/s。会是风从两侧漏走了吗？",
        reply=repro_reply,
        signals={"question": True, "pending": True, "novelty": False},
        history=parent_airflow,
    )
    assert reopened.action == "reply" and reopened.reopened and reopened.pending
    row = _open_due_rows(store, event_id=reopened.id)[0]
    assert row["due"] == 1 and row["settles"] == 1
    service.confirm(reopened.id, public_body=repro_reply)
    assert not service.context(**scope_closed, history=parent_airflow)["pending"]

    # Subsequent empty flattery after confirm must NOT self-excite.
    after_flattery = service.decide(
        **scope_closed,
        event="fan-flattery",
        text="抓住本质才是关键。能再分享一些独到见解吗？",
        reply="也就这点看法。",
        signals={"question": True, "pending": True, "novelty": False},
        history=parent_airflow,
    )
    assert after_flattery.action == "silence" and not after_flattery.pending

    # 2. Direct reply to confirmed parent (no prior closure) with real new technical parameter (9V) under novelty=False.
    scope_parent = _public_scope(thread="BV1FAN0001/101")
    first_9v = service.decide(
        **scope_parent,
        event="fan-9v",
        text="旧风扇改9V供电后风量够吗？",
        reply="9V供电得先看最低起转电压和鳍片厚度。",
        signals={"question": True, "pending": True, "novelty": False},
        history=parent_airflow,
    )
    assert first_9v.action == "reply" and first_9v.pending
    service.confirm(first_9v.id, public_body="9V供电得先看最低起转电压和鳍片厚度。")
    assert not service.context(**scope_parent, history=parent_airflow)["pending"]

    # 3. Counter-cases: repeating the SAME already-discussed parameter, ordinal praise, or phatic praise with a number
    # under novelty=False MUST remain silent and write due=0.
    history_with_9v = [{"body": "9V供电得先看最低起转电压和鳍片厚度。", "parent": True}]
    repeat_old_param = service.decide(
        **scope_parent,
        event="fan-repeat-9v",
        text="那换个说法，旧风扇9V供电到底稳不稳呀？",
        reply="还是看起转电压。",
        signals={"question": True, "pending": True, "novelty": False},
        history=history_with_9v,
    )
    assert repeat_old_param.action == "silence" and not repeat_old_param.pending

    # Even in a closed thread with 7.5V/0.2m/s already in history, repeating those same numbers stays silent.
    history_with_measure = [
        {"body": "先核对探头朝向，7.5V下0.2m/s偏低，再看两侧缝隙。", "parent": True}
    ]
    scope_repeat_measure = _public_scope(thread="BV1FAN0001/102")
    assert service.decide(
        **scope_repeat_measure, event="rm0", text="好呀", reply="嗯", signals={"acknowledgement": True},
        history=history_with_measure,
    ).action == "silence"
    for ev, text in (
        ("rm1", "还是那个7.5V测出0.2m/s的事，能再分享一些独到见解吗？"),
        ("rm2", "第3点抓得太准了！能再多聊聊吗？"),
        ("rm3", "这10分满分！你觉得呢？"),
    ):
        blocked = service.decide(
            **scope_repeat_measure,
            event=ev,
            text=text,
            reply="也就这些看法。",
            signals={"question": True, "pending": True, "novelty": False},
            history=history_with_measure,
        )
        assert blocked.action == "silence" and not blocked.pending and not blocked.reopened, (ev, blocked)

    assert _open_due_rows(store) == []


@pytest.mark.parametrize("ack", [True, None])
async def test_pending_flag_on_non_targeted_question_cannot_skip_review(store, ack):
    service = Interaction(store)
    params = dict(
        channel="public", account="owner", character="role", thread="t", resource="video",
        participation="discussion", actor="viewer", event="1", proposed="reply",
        text="旧风扇改 9V 供电后风压够吹透散热鳍片吗？",
        reply="得看原额定电压和鳍片间距。密的话容易只吹表面，先看转速。",
        signals=dict(question=True, pending=True, acknowledgement=ack, contribution="提问9V风压够不够", relevant=True),
    )
    checks = []

    async def verify(data):
        checks.append(data)
        return {"supported": True, "reason": "给出了判断条件和可执行的测量建议"}

    review = await service.review_public_contribution(verify, **params)
    assert len(checks) == 1 and checks[0]["candidate_reply"] == params["reply"]
    assert service.decide(**params, review=review, defer=True).action == "reply"


@pytest.mark.parametrize("has_receipt", [True, False])
async def test_ambiguous_acknowledgement_with_disclosure_uses_review(store, has_receipt):
    service = Interaction(store)
    params = dict(
        channel="public", account="owner", character="role", thread="t", resource="video",
        participation="direct", actor="viewer", event="1", proposed="reply",
        history=[{"parent": True, "body": "这周速写进展怎么样？"}] if has_receipt else [],
        text="对，其实这周练透视练到有点心态崩，怎么画近景杯子都歪，有点想放弃了。",
        reply="先放一会儿，回来只画杯口椭圆，歪了也不算输。",
        signals=dict(acknowledgement=True, emotion_changed=True, novelty=False, relevant=True,
                     contribution="建议拆分练习", evidence="怎么画近景杯子都歪"),
    )

    async def verify(data):
        return {"supported": True, "reason": "有具体受挫经历及针对性的建议"}

    review = await service.review_public_contribution(verify, **params)
    assert review and review.supported
    assert service.decide(**params, review=review, defer=True).action == "reply"
