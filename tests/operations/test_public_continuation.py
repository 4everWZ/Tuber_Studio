"""A small change in wording or topic label alone cannot prove independent progress."""

import json

from tuber_studio.operations.channels.comments.interaction import public_turn


def turn(store):
    return public_turn(store, {"account_id": "42", "character_id": "r"}, {
        "source": {"comment_id": "31", "parent_comment_id": "21", "author_uid": "5",
                   "text": "那要是抽到下签，它就直接把程序排成一首诗"},
        "parent": {"comment_id": "21", "author_uid": "42", "text": "抽到上签才显示错误的行数。"},
        "target": {"bvid": "video", "root": "11", "parent": "31"},
        "addressing": {"is_reply_to_self": True},
    }, allow_public=True, allow_like=True, dynamic=False)


async def test_confirmed_parent_and_ack_beats_unsupported_novelty(store):
    store.execute("""CREATE TABLE browsing_intents(account_id,character_id,text,target,status,kind,receipt,updated_at)""")
    store.execute("""INSERT INTO browsing_intents VALUES('42','r',?,?,'publish_uncertain','reply_public',?,12)""",
                  ("抽到上签才显示错误的行数。", json.dumps({"bvid": "video"}), '{"rpid":21}'))
    store.execute("CREATE TABLE operation_write_attempts(token,resolved_status,started_at,account_id,character_id)")
    store.execute("CREATE TABLE public_expression_claims(token,scope,body,contribution,evidence,expression_pattern)")
    from tuber_studio.core.models import content_hash
    store.execute("INSERT INTO operation_write_attempts VALUES('one','published',12,'42','r')")
    store.execute("INSERT INTO public_expression_claims VALUES('one',?,?,?,?,?)",
                  (content_hash(["42","r","video"]), "抽到上签才显示错误的行数。","抽签查错误","上签","顺势调侃"))
    assert not any(x.get("parent") for x in turn(store)[1]["history"])
    store.execute("UPDATE browsing_intents SET status='published'")
    service, params, _ = turn(store)
    assert params["history"][0].get("parent") is True
    reply = "下签先背诗，行数藏在韵脚里了。"
    signals = dict(novelty=True, acknowledgement=True, topic="一个全新的题名", relevant=True, desire=.9,
                   contribution="在韵脚找行数", evidence="把程序排成一首诗", expression_pattern="顺势调侃")
    assert not service.review_needed(**params, proposed="reply", reply=reply, signals=signals)
    assert service.decide(**params, reply=reply, signals=signals).action == "silence"
    replay = params | {"preview":True}
    assert service.decide(**replay, proposed="like", signals=signals | {
        "appreciation":"顺着继续说", "appreciation_quote":"一首诗"}).action == "silence"
    for change in ({"pending":True},{"question":True},{"emotion_changed":True}):
        assert service.decide(**replay, reply=reply, signals=signals | change).action == "reply"
    # A separate, evidenced contribution in the same style receives semantic review.
    review_calls = []

    async def check(data):
        review_calls.append(data)
        assert data["public_context"]["spoken_points"][0]["parent"]
        return {"supported":True,"reason":"有可验证的新读数"}

    correction = signals | {"contribution":"实测三十行","evidence":"00:31 的屏幕显示 30 行"}
    specific = "实际堆栈还保留着 30 行。"
    review = await service.review_public_contribution(check, **replay, proposed="reply",
                                                      reply=specific, signals=correction)
    assert len(review_calls) == 1
    assert service.decide(**replay, reply=specific, signals=correction, review=review).action == "reply"


async def test_public_turn_and_revalidation_for_ab_correction_article_and_dislike_gating(store):
    from types import SimpleNamespace

    import pytest

    from tuber_studio.core.channel_plugins import (
        BUILTIN_VISUAL_CHANNEL_PROFILES,
        VIDEO_COMMENT_CHANNEL,
        ChannelPluginRegistry,
    )
    from tuber_studio.core.models import InteractionSignals
    from tuber_studio.core.plugins import PluginHealth, PluginMeta
    from tuber_studio.operations.channels.comments.interaction import (
        apply_public_turn,
        dislike_permitted,
        revalidate_public_reply,
    )
    from tuber_studio.operations.channels.comments.scanner import low_context_skip_reason
    from tuber_studio.operations.channels.comments.timeline import resource_key
    from tuber_studio.operations.kernel.comment_evidence import (
        material_evidence_segments,
        matches_comment_evidence,
    )
    from tuber_studio.operations.kernel.inputs import ResponseDecisionInput
    from tuber_studio.operations.kernel.models import ResponseDecision

    # 1. Article resource key and attached article evidence matching.
    assert resource_key({"resource_type": "article", "type": 12, "oid": "123456"}) == "article:123456"
    article_materials = [{"kind": "article", "status": "read", "title": "拆机指南", "text": "第三步务必先断开电源再拔排线"}]
    assert matches_comment_evidence(
        "先断开电源再拔排线",
        {"source": {"comment_id": "99", "text": "看专栏第三步"}},
        {"bvid": "BV1DEMO00001", "segments": []},
        material_evidence_segments(article_materials),
    )

    # 2. Dislike capability is strictly disabled for default/Bilibili profiles without verified support.
    class _BiliLikePlugin:
        meta = PluginMeta(id=VIDEO_COMMENT_CHANNEL, domain="channel", name="bilibili")
        def visual_profile(self):
            return BUILTIN_VISUAL_CHANNEL_PROFILES[VIDEO_COMMENT_CHANNEL].model_copy(deep=True)
        def health(self):
            return PluginHealth(status="healthy")

    class _VerifiedDislikePlugin:
        meta = PluginMeta(id=VIDEO_COMMENT_CHANNEL, domain="channel", name="verified-dislike")
        def visual_profile(self):
            return BUILTIN_VISUAL_CHANNEL_PROFILES[VIDEO_COMMENT_CHANNEL].model_copy(update={"supports_dislike": True})
        def health(self):
            return PluginHealth(status="healthy")

    reg_default = ChannelPluginRegistry()
    reg_default.register(_BiliLikePlugin())
    rt_default = SimpleNamespace(
        plugins=SimpleNamespace(get_registry=lambda domain: reg_default if domain == "channel" else None),
        browsing=SimpleNamespace(adapter=SimpleNamespace()),
    )
    assert not dislike_permitted(rt_default, "42")

    # Even if plugin claims supports_dislike, missing adapter.dislike_comment keeps it disabled.
    reg_verified = ChannelPluginRegistry()
    reg_verified.register(_VerifiedDislikePlugin())
    rt_no_adapter = SimpleNamespace(
        plugins=SimpleNamespace(get_registry=lambda domain: reg_verified if domain == "channel" else None),
        browsing=SimpleNamespace(adapter=SimpleNamespace()),
    )
    assert not dislike_permitted(rt_no_adapter, "42")

    # Verified plugin + adapter.dislike_comment enables comment dislike (still disabled for dynamic).
    rt_capable = SimpleNamespace(
        plugins=SimpleNamespace(get_registry=lambda domain: reg_verified if domain == "channel" else None),
        browsing=SimpleNamespace(adapter=SimpleNamespace(dislike_comment=lambda *a, **k: None)),
    )
    assert dislike_permitted(rt_capable, "42")
    assert not dislike_permitted(rt_capable, "42", dynamic=True)

    # 3. Single-like and single-dislike reject any body text in wire validation AND apply_public_turn.
    packet = ResponseDecisionInput({
        "kind": "reply_public",
        "allow_public": True,
        "allow_comment_like": True,
        "allow_comment_dislike": True,
        "allowed_evidence_ids": ["public:501"],
        "thread": {"source": {"comment_id": "501", "author_uid": "7", "text": "把正负极短接就能激活"}},
    })
    with pytest.raises(ValueError, match="点踩"):
        packet.validate_wire(ResponseDecision(action="dislike_comment", reason="specific_detail", text="不要这样"))
    valid_dislike = packet.validate_wire(ResponseDecision(
        action="dislike_comment", reason="specific_detail", text="",
        interaction=InteractionSignals(disapproval="短接电池正负极危险", disapproval_quote="正负极短接"),
    ))
    assert valid_dislike.action == "dislike_comment" and valid_dislike.text == ""

    thread = {
        "source": {"comment_id": "501", "author_uid": "7", "text": "把正负极短接就能激活"},
        "target": {"bvid": "BV1DEMO00001", "root": "501", "parent": "501"},
        "addressing": {"source_root_comment_id": "501", "source_parent_comment_id": None},
    }
    capable_turn = public_turn(
        store, {"account_id": "42", "character_id": "r", "preview": True}, thread,
        allow_public=True, allow_like=True, allow_dislike=True, dynamic=False,
    )
    # Dislike with stray text -> rejected to skip, never sent as text.
    stray_text = ResponseDecision(
        action="dislike_comment", reason="specific_detail", text="附带文字",
        interaction=InteractionSignals(disapproval="短接电池正负极危险", disapproval_quote="正负极短接"),
    )
    rejected = await apply_public_turn(capable_turn, stray_text)
    assert rejected.action == "skip" and "正文" in rejected.explanation
    # Valid dislike without text -> passes with reason and empty text.
    applied = await apply_public_turn(capable_turn, valid_dislike)
    assert applied.action == "dislike_comment" and applied.text == "" and applied.explanation == "短接电池正负极危险"

    # Dislike when channel does NOT allow dislike -> degrades to skip, never falls back to reply_public or like_comment.
    no_dislike_turn = public_turn(
        store, {"account_id": "42", "character_id": "r", "preview": True}, thread,
        allow_public=True, allow_like=True, allow_dislike=False, dynamic=False,
    )
    denied = await apply_public_turn(no_dislike_turn, valid_dislike.model_copy(deep=True))
    assert denied.action == "skip"

    # 4. Pre-publish revalidation agrees with generation for unpunctuated concrete correction.
    character = store.character()
    row = {"account_id": "42", "character_id": character["id"], "character_version": character["version"]}
    corr_text = "第三步写反了，应该先断开电源再拆排线"
    assert low_context_skip_reason(corr_text, is_direct_to_self=True) is None
    corr_thread = {
        "source": {"comment_id": "602", "parent_comment_id": "601", "author_uid": "8", "text": corr_text},
        "parent": {"comment_id": "601", "author_uid": "42", "text": "一般先拆排线再断电。"},
        "target": {"bvid": "BV1DEMO00001", "root": "601", "parent": "602"},
        "addressing": {"is_reply_to_self": True, "source_parent_comment_id": "601", "source_root_comment_id": "601"},
    }
    # Record a closed exchange before the correction arrives.
    t_close = public_turn(store, row, corr_thread | {
        "source": {"comment_id": "601b", "parent_comment_id": "601", "author_uid": "8", "text": "好呀"},
        "target": {"bvid": "BV1DEMO00001", "root": "601", "parent": "601b"},
    }, allow_public=True, allow_like=False, dynamic=False)
    await apply_public_turn(t_close, ResponseDecision(
        action="reply_public", reason="light_interaction", text="嗯嗯",
        interaction=InteractionSignals(acknowledgement=True),
    ))
    t_corr = public_turn(store, row, corr_thread, allow_public=True, allow_like=False, dynamic=False)
    corr_resp = ResponseDecision(
        action="reply_public", reason="specific_detail",
        text="确实写反了，第三步应该先断开电源再拆排线。",
        interaction=InteractionSignals(
            novelty=True, correction=True,
            contribution="纠正第三步顺序应先断开电源再拆排线",
            evidence="先断开电源再拆排线",
        ),
    )
    decided = await apply_public_turn(t_corr, corr_resp)
    assert decided.action == "reply_public" and decided._interaction_id
    rt_reval = SimpleNamespace(
        relationships=SimpleNamespace(prompt_directive_view=lambda *a, **k: {}),
        identity_snapshot=lambda *a, **k: {"account_uid": "42", "character_id": character["id"], "identity_version": "v1"},
        browsing=None,
    )
    # Pre-publish revalidation preserves the grounded correction instead of rejecting it as echo.
    revalidate_public_reply(
        rt_reval, store, row, corr_thread, decision=decided._interaction_id, text=decided.text,
    )
