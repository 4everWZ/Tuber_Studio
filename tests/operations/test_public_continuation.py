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
