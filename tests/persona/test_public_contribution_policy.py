"""Independent tests for public comment contribution, emotion, like, and pre-send revalidation policy."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from tuber_studio.core.models import InteractionSignals
from tuber_studio.operations.channels.comments.interaction import (
    apply_public_turn,
    public_turn,
    revalidate_public_reply,
    review_refreshed_reply,
)
from tuber_studio.operations.kernel.models import ResponseDecision
from tuber_studio.persona.interaction import Interaction, PublicContributionReview


async def test_same_floor_prior_questions_are_visible_and_repeated_request_gets_one_review(store):
    character = store.character()["id"]
    body = "先看铭牌再决定供电，原标额定电压是多少？鳍片密度和噪音也有影响。"
    _seed_confirmed_parent(store, account="42", character=character, bvid="BV1fish00001", rpid="81", body=body)
    _seed_confirmed_parent(store, account="42", character=character, bvid="BV1fish00001", rpid="82",
                           body="另一个电源的输出电流是多少？")
    store.execute("UPDATE browsing_intents SET target=json_set(target,'$.root','90') WHERE json_extract(receipt,'$.rpid')='81'")
    store.execute("UPDATE browsing_intents SET target=json_set(target,'$.root','99') WHERE json_extract(receipt,'$.rpid')='82'")
    from tuber_studio.operations.kernel.public_expression import public_history

    history = public_history(store, "42", character, "BV1fish00001", root_id="90", parent_id="81")
    turn = dict(channel="video_comment", account="42", character=character, actor="viewer", thread="BV1fish00001/90",
                event="new", text="把鳍片密封后漏风少了一些。", resource="BV1fish00001", history=history,
                participation="direct", allowed=("reply",))
    service = Interaction(store)
    assert service.context(**turn)["recent_own_questions"] == ["原标额定电压是多少？"]
    records = [*history, {"body": "无关公开发言", "cross_resource": True}]
    points = service.context(**(turn | {"history": records}))["spoken_points"]
    assert points[0]["scope"] == "parent" and points[-1]["scope"] == "other_work"
    candidate = "还是按铭牌来，原标额定电压是多少？"
    signals = {"relevant": True, "novelty": True, "contribution": "确认风扇额定电压"}
    calls = []

    async def review(packet):
        calls.append(packet)
        return {"supported": False, "reason": "重复询问上一轮的问题"}

    result = await service.review_public_contribution(review, **turn, proposed="reply", reply=candidate, signals=signals)
    assert len(calls) == 1
    assert calls[0]["public_context"]["recent_own_questions"] == ["原标额定电压是多少？"]
    assert service.decide(**turn, proposed="reply", reply=candidate, signals=signals, review=result).action == "silence"
    assert not service.review_needed(**(turn | {"event": "other", "thread": "other-floor", "history": []}), proposed="reply",
                                     reply=candidate, signals=signals)


async def test_unseen_material_correction_review_includes_actual_source_availability(store):
    service = Interaction(store)
    turn = dict(channel="video_comment", account="42", character=store.character()["id"], actor="viewer", thread="floor",
                event="new-fact", text="热成像看反了，黑色部分才可能是反射。", resource="BV1fish00001",
                participation="direct", allowed=("reply",), source_materials={"video_segments": [], "attachments": []})
    reply = "我放大核查图片确认核心区域正好被盖板挡住，之前的判断需要改。"
    signals = {"correction": True, "relevant": True, "novelty": True, "contribution": "核心区域被盖板挡住"}
    packets = []

    async def review(packet):
        packets.append(packet)
        return {"supported": False, "reason": "本轮只有观众描述，无法确认画面"}

    result = await service.review_public_contribution(review, **turn, proposed="reply", reply=reply, signals=signals)
    assert packets[0]["available_source_materials"] == {"video_segments": [], "attachments": []}
    assert not result.supported
    assert service.decide(**{key: value for key, value in turn.items() if key != "source_materials"},
                          proposed="reply", reply=reply, signals=signals, review=result).action == "silence"


def _seed_confirmed_parent(store, *, account: str, character: str, bvid: str, rpid: str, body: str,
                           contribution: str = "", pattern: str = "") -> None:
    from tuber_studio.core.models import content_hash

    store.execute(
        "CREATE TABLE IF NOT EXISTS browsing_intents("
        "account_id,character_id,text,target,status,kind,receipt,updated_at)"
    )
    store.execute(
        "CREATE TABLE IF NOT EXISTS operation_write_attempts("
        "token,resolved_status,started_at,account_id,character_id)"
    )
    store.execute(
        "CREATE TABLE IF NOT EXISTS public_expression_claims("
        "token,scope,body,contribution,evidence,expression_pattern)"
    )
    token = f"tok-{bvid}-{rpid}"
    store.execute(
        "INSERT INTO browsing_intents VALUES(?,?,?,?,?,?,?,10)",
        (account, character, body, json.dumps({"bvid": bvid}), "published", "reply_public", json.dumps({"rpid": rpid})),
    )
    store.execute(
        "INSERT INTO operation_write_attempts VALUES(?,'published',10,?,?)",
        (token, account, character),
    )
    store.execute(
        "INSERT INTO public_expression_claims VALUES(?,?,?,?,?,?)",
        (token, content_hash([account, character, bvid]), body, contribution, "", pattern),
    )


def _reval_runtime(character, account_uid: str = "42", relationship: dict | None = None):
    return SimpleNamespace(
        relationships=SimpleNamespace(prompt_directive_view=lambda *a, **k: dict(relationship or {})),
        identity_snapshot=lambda *a, **k: {
            "account_uid": account_uid,
            "character_id": character["id"],
            "identity_version": "v1",
        },
        browsing=None,
    )


@pytest.mark.parametrize(
    "signals",
    [
        # Model echoed the viewer's question inside contribution while body adds real checks.
        {
            "novelty": True,
            "relevant": True,
            "contribution": "旧风扇改 9V 供电后风压是否够吹透散热鳍片",
        },
        # Model provided a valid contribution summary but omitted novelty.
        {
            "novelty": None,
            "relevant": True,
            "contribution": "建议先核对额定电压、鳍片间距和降压后实测转速",
        },
        # Model conservatively set novelty=False on an uninvited concrete question with concrete advice.
        {
            "novelty": False,
            "relevant": True,
            "contribution": "建议先核对额定电压、鳍片间距和降压后实测转速",
        },
    ],
    ids=["echoed-contribution", "missing-novelty", "conservative-false-novelty"],
)
async def test_uninvited_useful_answer_verified_once_and_revalidated_consistently(store, signals):
    character = store.character()
    row = {"account_id": "42", "character_id": character["id"], "character_version": character["version"]}
    thread = {
        "resource_author_uid": "999",
        "source": {
            "comment_id": "701",
            "author_uid": "88",
            "text": "旧风扇改 9V 供电后风压够吹透散热鳍片吗？",
        },
        "target": {"bvid": "BV1FAN00001", "root": "701", "parent": "701"},
        "addressing": {"source_root_comment_id": "701", "source_parent_comment_id": None},
    }
    reply_text = "要看风扇原本的额定电压、扇叶静压和鳍片间距，降到 9V 后转速掉得快，最好实测下出风风速。"

    review_calls = []

    async def reviewer(data):
        review_calls.append(data)
        assert data["source_text"] == thread["source"]["text"]
        assert data["candidate_reply"] == reply_text
        return {"supported": True, "reason": "给出了核对额定电压、鳍片间距和实测转速的具体排查方向"}

    turn = public_turn(store, row, thread, allow_public=True, allow_like=True, dynamic=False)
    assert turn[1]["participation"] == "discussion"
    response = ResponseDecision(
        action="reply_public",
        reason="specific_detail",
        text=reply_text,
        interaction=InteractionSignals.model_validate(signals),
    )
    decided = await apply_public_turn(turn, response, reviewer=reviewer)
    assert decided.action == "reply_public" and decided._interaction_id
    assert len(review_calls) == 1

    # Calling review_public_contribution again reuses the persisted review with zero extra calls.
    service, params, _ = turn
    cached = await service.review_public_contribution(
        reviewer, **params, proposed="reply", reply=reply_text, signals=signals
    )
    assert cached is not None and cached.supported and len(review_calls) == 1

    # Pre-send revalidation reuses the persisted review (zero extra model calls) and agrees.
    rt = _reval_runtime(character)
    revalidate_public_reply(rt, store, row, thread, decision=decided._interaction_id, text=reply_text)
    assert len(review_calls) == 1

    # If another floor publishes the same point before send, revalidation still blocks despite cached approval.
    _seed_confirmed_parent(
        store,
        account="42",
        character=character["id"],
        bvid="BV1FAN00001",
        rpid="999",
        body=reply_text,
        contribution="建议先核对额定电压、鳍片间距和降压后实测转速",
    )
    with pytest.raises(ValueError, match="不再适合参与"):
        revalidate_public_reply(rt, store, row, thread, decision=decided._interaction_id, text=reply_text)


async def test_uninvited_unsupported_echo_filler_and_irrelevant_replies_stay_blocked(store):
    service = Interaction(store)
    base = dict(
        channel="bilibili_comment",
        account="42",
        character="fish",
        resource="BV1FAN00002",
        thread="BV1FAN00002/801",
        actor="88",
        participation="discussion",
        allowed=("reply", "like"),
        defer=True,
    )

    # 1. Short filler / echo / fragment reshuffle / irrelevant / zero-desire never waste a review call.
    no_review_cases = [
        ("e1", "作者能给个下载地址吗？", "我也想要", {}),
        ("e2", "旧风扇改 9V 供电后风压够吹透散热鳍片吗？", "旧风扇改 9V 供电后风压够不够吹透散热鳍片呢？", {"novelty": True, "contribution": "问风压"}),
        ("e3", "昨天把温控模块、散热风道、供电排线和风扇转速全校准了一遍", "确实，供电排线、散热风道、温控模块、风扇转速挺折腾的", {"novelty": True, "contribution": "供电排线散热风道温控模块风扇转速"}),
        ("e4", "顺便问下今天股价涨了吗？", "我也不太清楚大盘走势，你可以去行情软件直接查一下。", {"relevant": False, "novelty": True, "contribution": "建议查行情软件"}),
        ("e5", "旧风扇改 9V 供电后风压够吹透散热鳍片吗？", "建议测一下额定电压、鳍片间距和降压后的实测风速。", {"novelty": None, "desire": 0, "contribution": "测额定电压和风速"}),
        ("e6", "这个转场看起来挺丝滑的，画得真不错。", "确实很丝滑，整体观感非常舒服自然。", {"novelty": False}),
    ]
    for ev, text, reply, signals in no_review_cases:
        assert not service.review_needed(**base, event=ev, text=text, proposed="reply", reply=reply, signals=signals), ev
        assert service.decide(**base, event=ev, text=text, reply=reply, signals=signals).action == "silence", ev

    # 2. Unsupported factual fabrication on an uninvited technical comment is caught by independent review.
    calls = []

    async def reject_unsupported(data):
        calls.append(data)
        return {"supported": False, "reason": "拟回复声称已放大看到核心被挡住，但缺少原文或画面依据"}

    ev_turn = base | {
        "event": "e7",
        "text": "另外 P1 00:42 那张热成像其实测的是供电模组不是核心，我刚才放大才看出来。",
    }
    unsupported_reply = "我也放大看了那张热成像，核心确实被导风罩挡住一半所以读数偏低。"
    unsupported_signals = {"novelty": None, "contribution": "声称放大看到核心被导风罩挡住"}
    review = await service.review_public_contribution(
        reject_unsupported, **ev_turn, proposed="reply", reply=unsupported_reply, signals=unsupported_signals
    )
    assert len(calls) == 1 and review is not None and not review.supported
    out = service.decide(**ev_turn, reply=unsupported_reply, signals=unsupported_signals, review=review)
    assert out.action == "silence" and "缺少" in out.reason


async def test_revalidation_rejects_unreviewed_or_refreshed_mismatch_and_persists_refresh_review(store, monkeypatch):
    character = store.character()
    row = {"account_id": "42", "character_id": character["id"], "character_version": character["version"]}
    thread = {
        "resource_author_uid": "999",
        "source": {
            "comment_id": "711",
            "author_uid": "88",
            "text": "旧风扇改 9V 供电后风压够吹透散热鳍片吗？",
        },
        "target": {"bvid": "BV1FAN00003", "root": "711", "parent": "711"},
        "addressing": {"source_root_comment_id": "711", "source_parent_comment_id": None},
    }
    reply_v1 = "要看原额定电压、鳍片间距和降压后实测转速，单看 9V 不一定吹得透。"
    reply_v2 = "得结合原额定电压、鳍片密度和 9V 实测转速判断，低静压扇叶容易憋风。"
    signals_v1 = InteractionSignals(novelty=None, relevant=True, contribution="核对额定电压和鳍片间距")

    # Approved with bounded review -> record decision, then verify missing review blocks revalidation.
    turn = public_turn(store, row, thread, allow_public=True, allow_like=False, dynamic=False)
    service, params, _ = turn
    approved = PublicContributionReview(supported=True, reason="有具体排查方向")
    decided = service.decide(**params, proposed="reply", reply=reply_v1, signals=signals_v1, defer=True, review=approved)
    assert decided.action == "reply"
    rt = _reval_runtime(character)
    # Without a persisted review in interaction_reviews, pre-send revalidation refuses to auto-send.
    with pytest.raises(ValueError, match="缺少可核验的独立复核结论"):
        revalidate_public_reply(rt, store, row, thread, decision=decided.id, text=reply_v1)

    # Refreshing the reply runs bounded review, persists it for (decision, reply_v2), and aligns revalidation.
    refresh_calls = []

    async def fake_generate_review(_runtime, data):
        refresh_calls.append(data)
        return {"supported": True, "reason": "修订后仍保留具体风压排查维度"}

    import tuber_studio.operations.channels.comments.interaction as comment_interaction

    monkeypatch.setattr(comment_interaction, "generate_contribution_review", fake_generate_review)
    refreshed_service, outcome = await review_refreshed_reply(
        rt, store, row, thread, previous_decision=decided.id, text=reply_v2, signals=signals_v1
    )
    assert outcome.action == "reply" and len(refresh_calls) == 1
    refreshed_service.replace_proposal(
        decided.id, reply_v1, reply_v2, signals_v1, account="42", character=character["id"]
    )
    revalidate_public_reply(rt, store, row, thread, decision=decided.id, text=reply_v2)
    assert len(refresh_calls) == 1


async def test_reciprocal_praise_with_emotion_tag_blocked_for_both_reply_and_like(store):
    service = Interaction(store)
    parent = [{
        "body": "杯壁反光像装了一小片夜景，拍得挺有感觉。",
        "contribution": "夸奖杯壁反光夜景感",
        "expression_pattern": "意象夸奖",
        "parent": True,
    }]
    base = dict(
        channel="bilibili_comment",
        account="42",
        character="fish",
        resource="BV1PRAISE01",
        thread="BV1PRAISE01/901",
        actor="viewer-praise",
        participation="direct",
        allowed=("reply", "like"),
        relationship={"tier": "STRANGER", "stage": "陌生"},
        history=parent,
        defer=True,
    )
    praise_text = "哈哈哈你也太会夸了，今晚心情瞬间拉满！"
    praise_reply = "哈哈，我只是说实话而已，今晚被你夸得也跟着满血了。"

    # 1. Exact workstation failure: novelty=False + acknowledgement=True + emotion_changed=True.
    #    Both reply and like close deterministically with zero review calls.
    exact_signals = {
        "novelty": False,
        "acknowledgement": True,
        "emotion_changed": True,
        "appreciation": "对方因夸奖心情变好",
        "appreciation_quote": "今晚心情瞬间拉满",
    }
    assert not service.review_needed(**base, event="p1", text=praise_text, proposed="reply", reply=praise_reply, signals=exact_signals)
    assert not service.review_needed(**base, event="p2", text=praise_text, proposed="like", reply="", signals=exact_signals)
    assert service.decide(**base, event="p1", text=praise_text, proposed="reply", reply=praise_reply, signals=exact_signals).action == "silence"
    assert service.decide(**base, event="p2", text=praise_text, proposed="like", reply="", signals=exact_signals).action == "silence"

    # 2. Missing acknowledgement + emotion_changed=True + novelty=None/False:
    #    Like is blocked deterministically; reply goes to bounded review and is rejected.
    mood_like_signals = {
        "novelty": None,
        "emotion_changed": True,
        "appreciation": "对方因夸奖心情变好",
        "appreciation_quote": "今晚心情瞬间拉满",
    }
    assert not service.review_needed(**base, event="p3", text=praise_text, proposed="like", reply="", signals=mood_like_signals)
    assert service.decide(**base, event="p3", text=praise_text, proposed="like", reply="", signals=mood_like_signals).action == "silence"

    review_calls = []

    async def reject_praise(data):
        review_calls.append(data)
        return {"supported": False, "reason": "顺着父评互相捧场，没有新的观点或实质情绪倾诉"}

    reply_review = await service.review_public_contribution(
        reject_praise, **base, event="p4", text=praise_text, proposed="reply", reply=praise_reply, signals=mood_like_signals
    )
    assert len(review_calls) == 1 and reply_review is not None and not reply_review.supported
    assert service.decide(**base, event="p4", text=praise_text, proposed="reply", reply=praise_reply,
                          signals=mood_like_signals, review=reply_review).action == "silence"

    # 3. Adversarial confirmed-parent like claiming novelty=True + emotion_changed=True still routes to review.
    adv_like_signals = {
        "novelty": True,
        "emotion_changed": True,
        "appreciation": "对方因夸奖心情变好",
        "appreciation_quote": "今晚心情瞬间拉满",
    }
    like_review = await service.review_public_contribution(
        reject_praise, **base, event="p5", text=praise_text, proposed="like", reply="", signals=adv_like_signals
    )
    assert len(review_calls) == 2 and like_review is not None and not like_review.supported
    assert service.decide(**base, event="p5", text=praise_text, proposed="like", reply="",
                          signals=adv_like_signals, review=like_review).action == "silence"

    # 4. Echoing our parent back in a confirmed-parent like is blocked deterministically.
    echo_parent = [{
        "body": "把进风口垫高 1cm 就能明显压住风噪。",
        "contribution": "建议垫高进风口降噪",
        "parent": True,
    }]
    echo_like = service.decide(
        **(base | {"thread": "BV1PRAISE01/902", "history": echo_parent}),
        event="p6",
        text="确实牛，我也觉得把进风口垫高 1cm 就能压住风噪太机智了。",
        proposed="like",
        reply="",
        signals={"appreciation": "赞同了垫高进风口做法", "appreciation_quote": "垫高 1cm 就能压住风噪"},
    )
    assert echo_like.action == "silence"

    # 5. Uninvited discussion like cannot use emotion_changed=True to override novelty=False or acknowledgement=True.
    bystander = base | {"thread": "BV1PRAISE01/903", "participation": "discussion", "history": ()}
    assert service.decide(
        **bystander,
        event="p7",
        text="看饿了，我也想冲一杯咖啡。",
        proposed="like",
        reply="",
        signals={"novelty": False, "emotion_changed": True, "appreciation": "表示看饿了想喝咖啡", "appreciation_quote": "想冲一杯咖啡"},
    ).action == "silence"

    # 6. Bare-acknowledgement quote cannot pass public_appreciation.
    assert service.decide(
        **bystander,
        event="p8",
        text="哈哈哈确实",
        proposed="like",
        reply="",
        signals={"appreciation": "觉得好笑并赞同", "appreciation_quote": "哈哈哈确实"},
    ).action == "silence"


async def test_genuine_frustration_disclosure_and_sincere_specific_likes_preserved(store):
    character = store.character()
    row = {"account_id": "42", "character_id": character["id"], "character_version": character["version"]}
    _seed_confirmed_parent(
        store,
        account="42",
        character=character["id"],
        bvid="BV1DRAW0001",
        rpid="501",
        body="第一组杯子切镜头确实藏得很巧。",
        contribution="指出第一组转场手法",
        pattern="细节点评",
    )
    thread = {
        "resource_author_uid": "999",
        "source": {
            "comment_id": "502",
            "parent_comment_id": "501",
            "author_uid": "77",
            "text": "其实这周练透视练到有点心态崩，怎么画近景杯子都歪，有点想放弃了。",
        },
        "parent": {
            "comment_id": "501",
            "author_uid": "42",
            "text": "第一组杯子切镜头确实藏得很巧。",
        },
        "target": {"bvid": "BV1DRAW0001", "root": "501", "parent": "502"},
        "addressing": {"is_reply_to_self": True, "source_parent_comment_id": "501", "source_root_comment_id": "501"},
        "confirmed_relationship": {"tier": "FAMILIAR", "stage": "熟悉"},
    }
    comfort_reply = "先歇两天缓口气，别一口气死磕整张透视，后面单拎杯口椭圆练几组手感会稳很多。"

    # 1. Familiar user with emotion_changed=True passes directly with ZERO review calls.
    turn_direct = public_turn(store, row | {"preview": True}, thread, allow_public=True, allow_like=True, dynamic=False)
    calls = []

    async def approve_comfort(data):
        calls.append(data)
        return {"supported": True, "reason": "真实接住受挫倾诉并给出先歇再单练杯口的具体建议"}

    res_emo = await apply_public_turn(
        turn_direct,
        ResponseDecision(
            action="reply_public",
            reason="light_interaction",
            text=comfort_reply,
            interaction=InteractionSignals(emotion_changed=True, novelty=False),
        ),
        reviewer=approve_comfort,
    )
    assert res_emo.action == "reply_public" and len(calls) == 0

    # 2. Even if model missed emotion_changed=True AND novelty (the exact workstation miss),
    #    bounded single review rescues the genuine comfort + concrete advice AND revalidates consistently.
    turn_missed = public_turn(store, row, thread, allow_public=True, allow_like=True, dynamic=False)
    res_rescued = await apply_public_turn(
        turn_missed,
        ResponseDecision(
            action="reply_public",
            reason="specific_detail",
            text=comfort_reply,
            interaction=InteractionSignals(emotion_changed=False, novelty=False),
        ),
        reviewer=approve_comfort,
    )
    assert res_rescued.action == "reply_public" and res_rescued._interaction_id
    assert len(calls) == 1
    rt = _reval_runtime(character, relationship={"tier": "FAMILIAR", "stage": "熟悉"})
    revalidate_public_reply(rt, store, row, thread, decision=res_rescued._interaction_id, text=comfort_reply)
    assert len(calls) == 1

    # 3. Sincere, content-grounded likes are preserved without unnecessary review calls:
    service = Interaction(store)
    base_like = dict(
        channel="bilibili_comment",
        account="42",
        character="fish",
        resource="BV1LIKE0001",
        actor="viewer-detail",
        allowed=("reply", "like"),
        preview=True,
    )
    # 3a. First goodwill comment on own work.
    own_turn = base_like | {
        "thread": "BV1LIKE0001/1",
        "event": "l1",
        "participation": "own",
        "text": "第一次刷到这期实验，步骤讲解特别清楚，配色也舒服。",
    }
    own_sig = {"appreciation": "认真肯定了实验步骤讲解节奏", "appreciation_quote": "步骤讲解特别清楚"}
    assert not service.review_needed(**own_turn, proposed="like", reply="", signals=own_sig)
    assert service.decide(**own_turn, proposed="like", reply="", signals=own_sig).action == "like"

    # 3b. Standalone bystander comment with concrete measurements.
    disc_turn = base_like | {
        "thread": "BV1LIKE0001/2",
        "event": "l2",
        "participation": "discussion",
        "text": "实测肋骨间距从 4mm 扩到 6mm 后，细粉堵水延迟了整整 18 秒，尾段苦味轻很多。",
    }
    disc_sig = {"appreciation": "给出了肋骨尺寸与 18 秒实测对比", "appreciation_quote": "细粉堵水延迟了整整 18 秒"}
    assert not service.review_needed(**disc_turn, proposed="like", reply="", signals=disc_sig)
    assert service.decide(**disc_turn, proposed="like", reply="", signals=disc_sig).action == "like"

    # 3c. Confirmed-parent reply adding concrete new measurement readings (even without novelty flag).
    parent_meas = [{
        "body": "把进风口垫高 1cm 就能明显压住风噪。",
        "contribution": "建议垫高进风口降噪",
        "parent": True,
    }]
    meas_turn = base_like | {
        "thread": "BV1LIKE0001/3",
        "event": "l3",
        "participation": "direct",
        "history": parent_meas,
        "text": "我照着垫高 1cm 后拿分贝仪测了下，满载噪音从 42dB 降到了 36dB。",
    }
    meas_sig = {"appreciation": "补充了垫高前后的实测分贝降幅", "appreciation_quote": "满载噪音从 42dB 降到了 36dB"}
    assert not service.review_needed(**meas_turn, proposed="like", reply="", signals=meas_sig)
    assert service.decide(**meas_turn, proposed="like", reply="", signals=meas_sig).action == "like"

    # 3d. Confirmed-parent reply sharing concrete non-numeric technique with novelty=True.
    parent_photo = [{"body": "杯壁反光像装了一小片夜景，拍得挺有感觉。", "parent": True}]
    tech_turn = base_like | {
        "thread": "BV1LIKE0001/4",
        "event": "l4",
        "participation": "direct",
        "history": parent_photo,
        "text": "其实我是用台灯隔着磨砂玻璃斜打的背光，所以杯壁才映出一条暖色光带。",
    }
    tech_sig = {
        "novelty": True,
        "appreciation": "分享了隔着磨砂玻璃斜打背光的拍摄手法",
        "appreciation_quote": "用台灯隔着磨砂玻璃斜打的背光",
    }
    assert not service.review_needed(**tech_turn, proposed="like", reply="", signals=tech_sig)
    assert service.decide(**tech_turn, proposed="like", reply="", signals=tech_sig).action == "like"


def test_review_not_invoked_indiscriminately_for_clear_independent_replies(store):
    service = Interaction(store)
    base = dict(
        channel="bilibili_comment",
        account="42",
        character="fish",
        resource="BV1CLEAR001",
        thread="BV1CLEAR001/1",
        actor="viewer-1",
        allowed=("reply", "like"),
        preview=True,
    )
    # Clear uninvited reply with non-overlapping contribution and novelty=True.
    assert not service.review_needed(
        **base,
        event="c1",
        participation="discussion",
        text="盐水里的鸡蛋能浮起来！",
        proposed="reply",
        reply="用同一颗蛋先测清水再测盐水，就能排除蛋的差别。",
        signals={"novelty": True, "contribution": "用同一颗蛋排除个体差异", "relevant": True},
    )
    # Direct concrete question.
    assert not service.review_needed(
        **base,
        event="c2",
        participation="direct",
        text="这个参数需要调到 16k 吗？",
        proposed="reply",
        reply="16k 就能稳住延迟。",
        signals={"question": True},
    )
    # Grounded correction.
    assert not service.review_needed(
        **base,
        event="c3",
        participation="discussion",
        text="第三步写反了，应该先断电再拆排线",
        proposed="reply",
        reply="确实应该先断开电源再拆排线，避免带电短路。",
        signals={"correction": True, "novelty": True, "contribution": "纠正应先断电再拆排线", "evidence": "先断电再拆排线"},
    )


@pytest.mark.parametrize("action", ["reply", "like"])
def test_direct_reciprocal_praise_cannot_reopen_without_local_parent_receipt(store, action):
    result = Interaction(store).decide(
        channel="public", account="owner", character="role", thread="t", event="thanks",
        resource="video", participation="direct", actor="viewer", proposed=action, history=[],
        allowed=("reply", "like"), text="哈哈哈你也太会夸了，今晚心情瞬间拉满！",
        reply="夸准了就好，今晚心情拉满。" if action == "reply" else "",
        signals={"novelty": False, "acknowledgement": True, "resolved": True, "emotion_changed": True,
                 "appreciation": "心情变好了", "appreciation_quote": "心情瞬间拉满"},
    )
    assert result.action == "silence" and not result.pending


def test_independent_question_not_discarded_on_contradictory_self_assessment(store):
    service = Interaction(store)
    turn = dict(channel="video_comment", account="42", character=store.character()["id"], actor="visitor",
                thread="floor", event="incoming", text="为什么分体键盘很少见？", resource="work",
                history=[], participation="discussion", allowed=("reply",))
    assert service.review_needed(**turn, proposed="reply", reply="两侧独立的电路板和外壳会增加制造和装配成本。",
                                 signals={"question": True, "resolved": True, "novelty": False})
