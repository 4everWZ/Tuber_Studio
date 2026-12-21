"""Hold cross-floor points only while a real write is live or has a receipt."""

import pytest

from tuber_studio.operations.kernel.control import OperationsControl
from tuber_studio.operations.kernel.public_expression import public_history, reserve_expression
from tuber_studio.persona.interaction import Interaction


def test_inflight_rejected_uncertain_and_verified_points_across_floors(store):
    operations = OperationsControl(store)
    actor = store.character()
    channel = Interaction(store)
    scope = dict(account="acct", character=actor["id"], resource="BVexample")
    text = "鲜蘑菇下锅后吸满了汤汁。"
    signals = dict(novelty=True, contribution="蘑菇像吸水的海绵", expression_pattern="物品比喻")
    first = channel.decide(
        **scope,
        channel="discussion",
        thread="1",
        actor="42",
        event="v1",
        text="小火炖十分钟",
        reply=text,
        signals=signals,
    )

    def submit(n, body=text):
        def claim(ticket):
            reserve_expression(store, ticket, **scope, text=body, decision=first.id)

        return operations.reserve("acct", actor, "source-" + str(n), "comments", admission_hook=claim)

    assert not public_history(store, **scope)
    token = submit(1)
    with pytest.raises(ValueError, match="正在提交"):
        submit(2)
    assert not public_history(store, **scope)
    operations.finish(token, "rejected")
    retry = submit(2)
    operations.finish(retry, "uncertain")
    with pytest.raises(ValueError, match="待核对"):
        submit(3)
    assert not public_history(store, **scope)
    store.execute("INSERT INTO operation_write_resolutions VALUES(?,?,?)", (retry, '{"rpid":"6"}', 10))
    history = public_history(store, **scope)
    assert len(history) == 1 and history[0]["body"] == text
    assert not public_history(store, **(scope | {"resource": "different"}))
    assert not public_history(store, **(scope | {"account": "other"}))
    assert not public_history(store, **(scope | {"character": "other"}))
    with pytest.raises(ValueError, match="已有相同表达"):
        submit(3)
    other = channel.decide(
        **scope,
        channel="discussion",
        thread="2",
        actor="53",
        event="v2",
        text="我喜欢蘑菇",
        reply="整锅汤最后都泡进这小家伙里啦",
        signals=signals,
        history=history,
    )
    assert other.action == "silence" and "观点" in other.reason
    more = channel.decide(
        **scope,
        channel="discussion",
        thread="3",
        actor="53",
        event="v3",
        text="后面还有什么？",
        reply="第二段用的是烤箱",
        history=history,
        signals=dict(novelty=True, contribution="第二段改用烤箱", evidence="P2 00:10"),
    )
    assert more.action == "reply"


def test_participation_separate_from_permission_and_relationship(store):
    srv = Interaction(store)

    def choose(kind, **changes):
        return srv.decide(
            **(
                dict(
                    channel="test",
                    account="a",
                    character="c",
                    thread="t",
                    actor="x",
                    event=kind,
                    participation=kind,
                    text="作者能给个下载地址吗？",
                    reply="我也想要",
                    preview=True,
                )
                | changes
            )
        )

    for kind in ("unknown", "discussion", "third_party"):
        assert choose(kind).action == "silence"
    assert choose("direct").action == "reply"
    assert choose("own", text="哦").action == "silence"
    correction = dict(novelty=True, relevant=True, contribution="第二段可用离线模式", evidence="P2 00:11")
    assert choose("discussion", signals=correction, reply="后面展示了离线模式。").action == "reply"
    assert choose("third_party", signals=correction).action == "silence"
    assert choose("discussion", signals=correction | {"desire": 0}).action == "silence"
    assert choose("discussion", proposed="like", allowed=["reply"]).action == "silence"
    assert choose("discussion", proposed="like", allowed=["like"]).action == "like"


def test_concurrent_admission_across_connections_and_reopen(settings, store):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from tuber_studio.core.store import Store

    path = settings.runtime / "test.sqlite3"
    character = store.character()
    scope = dict(account="a", character=character["id"], resource="BVshared")
    text = "浸泡之后再称重更容易看出区别"
    other = Store(path, [])
    gate = Barrier(2)
    controls = [OperationsControl(store), OperationsControl(other)]

    def submit(index):
        control = controls[index]
        gate.wait(timeout=10)
        try:
            return control.reserve(
                "a",
                character,
                f"source:{index}",
                ("comments", "browsing")[index],
                admission_hook=lambda token: reserve_expression(control.store, token, **scope, text=text),
            )
        except ValueError as exc:
            assert "正在提交" in str(exc)
            return None

    try:
        with ThreadPoolExecutor(2) as executor:
            results = list(executor.map(submit, [0, 1]))
        assert results.count(None) == 1
        token = next(filter(None, results))
        controls[0].finish(token, "uncertain")
    finally:
        other.close()
    reopened = Store(path, [])
    try:
        control = OperationsControl(reopened)
        assert not public_history(reopened, **scope)
        with pytest.raises(ValueError, match="待核对"):
            control.reserve(
                "a",
                character,
                "after",
                "comments",
                admission_hook=lambda t: reserve_expression(reopened, t, **scope, text=text),
            )
        assert control.get_attempt(token)["status"] == "uncertain"
        reopened.execute(
            "INSERT INTO operation_write_resolutions VALUES(?,?,?)", (token, '{"rpid":"42"}', 20)
        )
        assert [r["body"] for r in public_history(store, **scope)] == [text]
    finally:
        reopened.close()


async def test_chat_reset_and_plugin_disable_preserve_confirmed_history(settings):
    from tuber_studio.agent.chat.service import OperatorChat
    from tuber_studio.app import create_app
    from tuber_studio.core.channel_plugins import VIDEO_COMMENT_CHANNEL

    app = create_app(settings)
    runtime = app.state.runtime
    store = runtime.store
    try:
        role = runtime.character
        scope = dict(account="a", character=role["id"], resource="BVsample")
        turn = dict(channel=VIDEO_COMMENT_CHANNEL, thread="floor", actor="author", event="event")
        body = "这一段就像倒放，下次可以慢放看看？"
        service = Interaction(store)
        outcome = service.decide(**scope, **turn, text="怎么看？", reply=body, defer=True)
        assert outcome.action == "reply"
        control = runtime.operations
        token = control.reserve(
            "a",
            role,
            "first",
            "comments",
            admission_hook=lambda t: reserve_expression(store, t, **scope, text=body, decision=outcome.id),
        )
        control.finish(token, "published", receipt={"rpid": "42"})
        service.confirm(outcome.id, public_body=body)
        private = dict(turn, channel="private", thread="inbox", actor="owner")
        secret = "这周的私人日程"
        response = service.decide(
            **private,
            account="a",
            character=role["id"],
            text=secret,
            reply=body,
            signals={"topic": secret, "expression_pattern": secret},
            defer=True,
        )
        assert response.action == "reply"
        service.confirm(response.id)
        chat = OperatorChat(runtime, store, runtime.browsing, app.state.dynamics)
        assert (await chat.clear())["conversation_id"] != (await chat.clear())["conversation_id"]
        registry = runtime.plugins.get_registry("channel")
        registry.set_enabled(VIDEO_COMMENT_CHANNEL, False)
        assert not registry.is_enabled(VIDEO_COMMENT_CHANNEL)
        history = public_history(store, **scope)
        assert [r["body"] for r in history] == [body]
        params = Interaction(store).context(**scope, **turn, history=history)
        assert params["recent_style_counts"]["sample"] == 1
        assert params["recent_style_counts"]["analogy"] == 1
        assert secret not in str(params) and secret not in str(history)
        assert secret not in str(store.all("SELECT * FROM interaction_proposals"))
        registry.set_enabled(VIDEO_COMMENT_CHANNEL, True)
        assert control.get_attempt(token)["status"] == "published"
        with pytest.raises(ValueError, match="已有相同表达"):
            control.reserve(
                "a",
                role,
                "new",
                "browsing",
                admission_hook=lambda t: reserve_expression(store, t, **scope, text=body),
            )
    finally:
        store.close()


def test_same_source_processed_once_concurrently_and_undelivered_drafts_excluded(settings, store):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from tuber_studio.core.store import Store

    path = settings.runtime / "test.sqlite3"
    character = store.character()
    scope = dict(
        channel="bilibili_comment", account="acct", character=character["id"],
        resource="article:778899", thread="article:778899/900", actor="peer-1",
        participation="direct", defer=True,
    )
    other = Store(path, [])
    gate = Barrier(2)
    services = [Interaction(store), Interaction(other)]

    def decide_once(index):
        svc = services[index]
        gate.wait(timeout=10)
        return svc.decide(
            **scope, event="same-comment-id", text="专栏里的数据单位是毫秒吗？",
            reply="原文写的是毫秒。", signals={"question": True},
        )

    try:
        with ThreadPoolExecutor(2) as executor:
            outcomes = list(executor.map(decide_once, [0, 1]))
        assert sorted(o.duplicate for o in outcomes) == [False, True]
        assert sorted(o.action for o in outcomes) == ["reply", "silence"]
    finally:
        other.close()

    # Reopen across restart: same source still reports duplicate, and undelivered draft never enters history.
    reopened = Store(path, [])
    try:
        again = Interaction(reopened).decide(
            **scope, event="same-comment-id", text="专栏里的数据单位是毫秒吗？",
            reply="原文写的是毫秒。", signals={"question": True},
        )
        assert again.duplicate and again.action == "silence"
        assert Interaction(reopened).context(**scope)["pending"]  # Unconfirmed draft leaves question pending.
        reopened.execute(
            "CREATE TABLE IF NOT EXISTS browsing_intents(account_id,character_id,text,target,status,kind,receipt,updated_at)"
        )
        for status, receipt in (
            ("pending_review", None),
            ("rejected", None),
            ("publish_uncertain", '{"rpid": 11}'),
            ("published", None),
        ):
            reopened.execute(
                "INSERT INTO browsing_intents VALUES(?,?,?,?,?,?,?,10)",
                ("acct", character["id"], "未送达草稿正文", '{"resource_type":"article","type":12,"oid":"778899"}',
                 status, "reply_public", receipt),
            )
        assert not public_history(reopened, "acct", character["id"], "article:778899")
        # Once a real published receipt arrives for the article comment, it enters history.
        reopened.execute(
            "INSERT INTO browsing_intents VALUES(?,?,?,?,?,?,?,20)",
            ("acct", character["id"], "原文写的是毫秒。", '{"resource_type":"article","type":12,"oid":"778899"}',
             "published", "reply_public", '{"rpid": 22}'),
        )
        history = public_history(reopened, "acct", character["id"], "article:778899")
        assert [row["body"] for row in history] == ["原文写的是毫秒。"]
    finally:
        reopened.close()
