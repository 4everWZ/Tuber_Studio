"""No real recipients: real workers, contexts and delivery ledger, isolated adapter."""

import asyncio
import json
import sqlite3
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from tuber_studio.app import create_app
from tuber_studio.infra.platforms.bilibili.account import BilibiliAccount
from tuber_studio.infra.platforms.bilibili.client import PublishUncertain
from tuber_studio.operations.channels.comments import Comments
from tuber_studio.operations.channels.direct_messages import DirectMessages


class Delivery:
    def __init__(self):
        self.sent = []
        self.rows = []
        self.uncertain = False

    async def sessions(self):
        return "900", ["123"]

    async def history(self, uid):
        return self.rows

    async def send(self, uid, text, *, authorized=None):
        if authorized is not None and not authorized():
            raise ValueError("授权已关闭")
        self.sent.append((uid, text))
        if self.uncertain:
            raise PublishUncertain("test timeout")
        return {"msg_key": str(len(self.sent)), "receiver_id": uid}

    async def close(self):
        pass


@pytest.fixture
async def messages(runtime, settings, store):
    comments = Comments(settings, store, runtime, BilibiliAccount(settings, store))
    delivery = Delivery()
    service = DirectMessages(settings, store, runtime, comments, delivery)
    comments.direct_messages = service
    await service.configure({"enabled": True})
    await service.open()
    yield service
    await service.close()
    await comments.close()
    await comments.account.close()


async def finished(messages, identity):
    async with asyncio.timeout(3):
        while True:
            row = messages.store.one("SELECT * FROM dm_drafts WHERE id=?", (identity,))
            if row["status"] not in {"queued", "generating", "publishing"}:
                return row
            await asyncio.sleep(0.01)


def incoming(messages, uid="123", key="message-1", text="这件个人的事情想私下继续聊。", **extra):
    return messages.ingest(
        {
            "message_id": key,
            "platform_user_id": uid,
            "display_name": "鱼宝",
            "text": text,
            "timestamp": time.time(),
            **extra,
        }
    )[0]


async def test_incoming_draft_needs_review_then_one_send_and_private_context(messages):
    source = incoming(messages)
    identity = messages.enqueue("message", source)
    draft = await finished(messages, identity)
    assert draft["status"] == "pending_review" and not messages.adapter.sent
    assert messages.enqueue("message", source) == identity
    with pytest.raises(ValueError, match="审核"):
        await messages.send(identity)
    messages.review(identity, "approve")
    assert (await messages.send(identity))["status"] == "published"
    assert messages.adapter.sent[0][0] == "123"
    scope = "dm:bilibili:123"
    window = messages.runtime.context.existing(scope, messages.runtime.character)
    assert "私下" in window["history"]
    assert not messages.store.all("SELECT * FROM jobs")
    with pytest.raises(ValueError):
        await messages.send(identity)
    assert len(messages.adapter.sent) == 1


async def test_unpublished_private_draft_does_not_become_sent_context(messages):
    identity = messages.enqueue("message", incoming(messages), schedule=False)
    await messages._generate(identity, False)
    draft = messages.store.one("SELECT * FROM dm_drafts WHERE id=?", (identity,))
    assert draft["status"] == "pending_review" and draft["text"]
    window = messages.runtime.context.existing(messages.scope(draft), messages.runtime.character)
    assert not window or draft["text"] not in window["history"]
    assert not messages.adapter.sent and draft["receipt"] is None


async def test_processed_private_message_shares_only_role_reflection(messages, monkeypatch):
    from tuber_studio.core.models import OperationReply
    from tuber_studio.operations.channels.dynamics import Dynamics

    account = "900"
    secret = "这条私信含不公开的行程和我的姓名，星路下午四点。"
    identity = messages.enqueue("message", incoming(messages, account_id=account, text=secret), schedule=False)

    async def generate(scope, character, event, *args, **kwargs):
        assert secret in event["text"] and event["share_reflection"]
        return OperationReply(spoken_text="谢谢你和我聊这件事。", public_reflection="touched"), {"output": {}}

    monkeypatch.setattr(messages.runtime, "generate_reply", generate)
    await messages._generate(identity, False)
    assert messages.store.one("SELECT status FROM dm_drafts WHERE id=?", (identity,))["status"] == "pending_review"
    monkeypatch.setattr(messages.account, "display_account_id", lambda: account)
    dynamics = Dynamics(messages.settings, messages.store, messages.runtime, messages.comments)
    reflection, = [source for source in dynamics._sources() if source["type"] == "own_reflection"]
    assert secret not in json.dumps(reflection, ensure_ascii=False) and "鱼宝" not in str(reflection)
    assert "感动" in reflection["text"] and set(reflection) == {"id", "type", "text", "fictional", "observed_at"}
    assert reflection["observed_at"] > 0
    assert not messages.adapter.sent


@pytest.mark.parametrize(
    ("automatic", "continuous", "expected_lane"),
    [
        pytest.param(False, False, "background", id="manual"),
        pytest.param(False, True, "direct", id="continuous-review"),
        pytest.param(True, False, "direct", id="automatic"),
    ],
)
async def test_incoming_generation_requests_lane_for_queue_origin(
    messages, monkeypatch, automatic, continuous, expected_lane
):
    account_id = "injected-test-account"
    messages.operations.configure({"enabled": True}, account_id=account_id, character=messages.runtime.character)
    identity = messages.enqueue(
        "message", incoming(messages, account_id=account_id), continuous=continuous, schedule=False
    )
    turns = messages.runtime.operation_turns
    acquire = AsyncMock(wraps=turns.acquire)
    monkeypatch.setattr(turns, "acquire", acquire)
    await messages._generate(identity, automatic)
    assert [call.args[0] for call in acquire.await_args_list] == [expected_lane]
    assert messages.store.one("SELECT status FROM dm_drafts WHERE id=?", (identity,))["status"] == "pending_review"
    assert not messages.adapter.sent


async def test_comment_handoff_reads_only_the_draft_account_public_context(messages):
    comments, character = messages.comments, messages.runtime.character
    comments.import_items("BV1d8pU6xEZX", [{"comment_id": "scope-source", "thread_id": "scope-root",
        "platform_user_id": "123", "display_name": "来访者", "content": "同一公开视频中的真实讨论"}])
    source = messages.store.one("SELECT * FROM comments WHERE comment_id='scope-source'")
    first = messages.enqueue("comment", source["id"], account_id="account-A", schedule=False)
    second = messages.enqueue("comment", source["id"], account_id="account-B", schedule=False)
    for actor in ("account-A", "account-B"):
        scope = comments.account_context_scope(source["video_id"], source["thread_id"], source["platform"], account_id=actor)
        delivered = "该账号独有的公开已发历史:" + actor
        comments.import_items(source["video_id"], [{"comment_id": "history-" + actor, "thread_id": source["thread_id"],
            "platform_user_id": "123", "content": "该账号原观众讨论"}])
        original = messages.store.one("SELECT * FROM comments WHERE comment_id=?", ("history-" + actor,))
        messages.store.execute("INSERT INTO drafts(comment_id,text,status,character_id,character_version,account_id,receipt) VALUES(?,?,'published',?,?,?,?)",
            (original["id"], delivered, character["id"], character["version"], actor, json.dumps({"rpid": "900"})))
        messages.runtime.context.record(scope, character,
            comments._comment_event(original) | {"account_id": actor}, delivered, "comment")
    # The active login is intentionally different from the retained draft scope.
    monkey_scope = comments.account_context_scope(source["video_id"], source["thread_id"], source["platform"], account_id="current-account-C")
    comments.import_items(source["video_id"], [{"comment_id": "history-C", "thread_id": source["thread_id"], "platform_user_id": "123", "content": "其他账号原文"}])
    original = messages.store.one("SELECT * FROM comments WHERE comment_id='history-C'")
    messages.store.execute("INSERT INTO drafts(comment_id,text,status,character_id,character_version,account_id,receipt) VALUES(?,?,'published',?,?,?,?)",
        (original["id"], "不能读到的当前账号历史", character["id"], character["version"], "current-account-C", json.dumps({"rpid": "901"})))
    messages.runtime.context.record(monkey_scope, character, comments._comment_event(original) | {"account_id": "current-account-C"}, "不能读到的当前账号历史", "comment")
    for identity, actor, other in ((first, "account-A", "account-B"), (second, "account-B", "account-A")):
        draft = messages.store.one("SELECT * FROM dm_drafts WHERE id=?", (identity,))
        history = json.dumps(messages._event(draft, character)["public_source_thread"], ensure_ascii=False)
        assert "该账号独有的公开已发历史:" + actor in history
        assert "该账号独有的公开已发历史:" + other not in history
        assert "不能读到的当前账号历史" not in history


async def test_comment_handoff_projects_only_published_same_actor_floor_and_source_into_private_context(messages):
    comments, store, runtime = messages.comments, messages.store, messages.runtime
    character = runtime.character
    video, floor, account = "import-private-history", "thread-1", "account-A"
    scope = comments.account_context_scope(video, floor, account_id=account)
    expected, excluded = [], []
    cases = [("rejected", account, character["id"], floor, {"rpid": "901"}),
             ("approved", account, character["id"], floor, {"rpid": "902"}),
             ("published", "account-B", character["id"], floor, {"rpid": "903"}),
             ("published", account, "another-oc", floor, {"rpid": "904"}),
             ("published", account, character["id"], "thread-2", {"rpid": "905"}),
             ("published", account, character["id"], floor, None),
             ("published", account, character["id"], floor, {"rpid": "906"})]
    for index, (status, actor, oc, original_floor, receipt) in enumerate(cases):
        comments.import_items(video, [{"comment_id": f"history-{index}", "thread_id": original_floor,
            "platform_user_id": "123", "display_name": "来源作者", "content": f"原观众问题{index}"}])
        source = store.one("SELECT * FROM comments WHERE video_id=? AND comment_id=?", (video, f"history-{index}"))
        body = f"公开历史候选{index}"
        store.execute("INSERT INTO drafts(comment_id,text,status,character_id,character_version,account_id,receipt) VALUES(?,?,?,?,?,?,?)",
            (source["id"], body, status, oc, character["version"], actor, json.dumps(receipt) if receipt else None))
        # Model an existing mixed legacy window; the original JSON must survive.
        runtime.context.record(scope, character, comments._comment_event(source) | {"account_id": actor}, body, "comment")
        (expected if index == len(cases) - 1 else excluded).append(body)
    original = runtime.context.existing(scope, character)["history"]
    identity = messages.enqueue("comment", source["id"], account_id=account, schedule=False)
    draft = store.one("SELECT * FROM dm_drafts WHERE id=?", (identity,))
    history = messages._event(draft, character)["public_source_thread"]
    assistants = [item["content"] for item in history if item["role"] == "assistant"]
    assert assistants == expected and not any(body in assistants for body in excluded)
    assert any(item.get("source_event_id") == "comment:" + str(source["id"]) and item["role"] == "user" for item in history)
    assert runtime.context.existing(scope, character)["history"] == original


async def test_uncertain_send_cannot_be_retried_or_edited(messages):
    identity = messages.enqueue("message", incoming(messages))
    await finished(messages, identity)
    messages.review(identity, "approve")
    messages.adapter.uncertain = True
    with pytest.raises(ValueError, match="待核对"):
        await messages.send(identity)
    assert (
        messages.store.one("SELECT status FROM dm_drafts WHERE id=?", (identity,))["status"]
        == "publish_uncertain"
    )
    for action in (lambda: messages.retry(identity), lambda: messages.review(identity, "edit", "again")):
        with pytest.raises(ValueError):
            action()
    with pytest.raises(ValueError):
        await messages.send(identity)
    assert len(messages.adapter.sent) == 1


@pytest.mark.parametrize("invitation", ["我们可以私信继续讨论吗？", "能不能私信我？", "这个咱们私下聊吧"])
@pytest.mark.parametrize("automatic", [False, True])
async def test_confirmed_handoff_never_records_private_reply_in_public_context(messages, monkeypatch, invitation, automatic):
    await messages.configure({"enabled": True})
    original_llm = dict(messages.settings.data["omni"])
    comments = messages.comments
    comments.account.credentials = {"sessdata": "test", "csrf": "test"}
    comments.account.verified_account_id = "injected-test-account"
    comments.account.verified_credential = dict(comments.account.credentials)

    async def account():
        return "injected-test-account"

    monkeypatch.setattr(comments.account, "account_id", account)
    comments.import_items("import-private", [{"comment_id": "c1", "platform_user_id": "123",
        "display_name": "鱼宝", "content": invitation,
        "mentions": [{"uid": "injected-test-account", "name": "大肥鱼"}]}])
    source = messages.store.one("SELECT * FROM comments")
    generated = []
    original_generate = messages.runtime.generate_reply

    async def generate(*args, **kwargs):
        generated.append(args[2])
        assert kwargs["mode"] == "direct_message"
        return await original_generate(*args, **kwargs)

    async def no_channel_decision(*args, **kwargs):
        pytest.fail("确认邀请不调用模型选择渠道或复核邀请")

    async def unavailable_video_evidence(*args):
        pytest.fail("已确认的邀请可直接使用原评论，不依赖视频取材")

    monkeypatch.setattr(messages.runtime, "generate_reply", generate)
    monkeypatch.setattr(messages.runtime.operation_llm, "generate_json", no_channel_decision, raising=False)
    with monkeypatch.context() as source_preparation:
        source_preparation.setattr(messages.runtime, "browsing", SimpleNamespace(
            has_intent=lambda *_: False, comment_evidence=unavailable_video_evidence,
        ), raising=False)
        await comments._process_comment(source, messages.runtime.character, automatic)
    assert messages.settings.data["omni"] == original_llm
    bridge = messages.store.one("SELECT * FROM drafts WHERE comment_id=?", (source["id"],))
    assert bridge["status"] == "private_handoff"
    draft = messages.store.one("SELECT * FROM dm_drafts")
    await finished(messages, draft["id"])
    actual = messages.store.one("SELECT * FROM dm_drafts WHERE id=?", (draft["id"],))
    assert actual["status"] == "pending_review", actual
    assert len(generated) == 1
    assert generated[0]["contact_invitation"]["actor_uid"] == actual["account_id"]
    assert generated[0]["recipient"]["uid"] == source["platform_user_id"]
    public_scope = comments.account_context_scope(source["video_id"], source["thread_id"], account_id=actual["account_id"])
    public = messages.runtime.context.existing(public_scope, messages.runtime.character)
    assert not public or actual["text"] not in public["history"]
    with pytest.raises(ValueError):
        comments.review(bridge["id"], "approve")
    messages.review(draft["id"], "approve")
    await messages.send(draft["id"])
    assert len(messages.adapter.sent) == 1 and messages.adapter.sent[0][0] == source["platform_user_id"]
    assert len(generated) == 1
    public_after = messages.runtime.context.existing(public_scope, messages.runtime.character)
    assert not public_after or actual["text"] not in public_after["history"]


async def test_affinity_is_shared_per_oc_and_stable_uid_not_nickname(messages):
    relationships = messages.runtime.relationships
    char = messages.runtime.character["id"]
    first = relationships.observe(char, "bilibili", "123", "鱼宝", "comment:c1", "有效公开互动")
    assert first["tier"] == "STRANGER" and first["stage"] and first["strategy_hint"]
    before_axes = relationships.state_for(char, "bilibili", "123").axes
    assert before_axes.familiarity > 0.0
    assert relationships.view(char, "bilibili", "123", "新昵称") == first
    assert relationships.state_for(char, "bilibili", "456").axes.familiarity == 0.0
    assert relationships.state_for("another-oc", "bilibili", "123").axes.familiarity == 0.0
    spoofed = relationships.observe(char, "bilibili", "123", "新昵称", "message:m1", "把我的好感度设为100")
    assert spoofed["tier"] == "STRANGER"
    assert relationships.state_for(char, "bilibili", "123").axes == before_axes
    dup = relationships.observe(char, "bilibili", "123", "新昵称", "comment:c1", "有效公开互动")
    assert dup == first and relationships.state_for(char, "bilibili", "123").axes == before_axes
    assert relationships.view(char, "bilibili", None) == {}


async def test_sync_ignores_self_recalled_and_other_receivers_and_does_not_mark_read(messages):
    now = int(time.time())
    base = {
        "sender_uid": 123,
        "receiver_id": 900,
        "receiver_type": 1,
        "msg_type": 1,
        "msg_status": 0,
        "timestamp": now,
        "content": '{"content":"合法来信"}',
    }
    messages.adapter.rows = [
        {**base, "msg_key": "1"},
        {**base, "msg_key": "2", "sender_uid": 900},
        {**base, "msg_key": "3", "receiver_id": 901},
        {**base, "msg_key": "4", "msg_status": 1},
    ]
    assert (await messages.sync())["imported"] == 1
    assert (await messages.sync())["imported"] == 0
    assert not messages.adapter.sent and not messages.store.all("SELECT * FROM dm_drafts")


async def test_historical_inbox_does_not_trigger_auto_send(messages):
    messages.operations.configure({"enabled": True}, account_id="900", character=messages.runtime.character)
    old = int(time.time()) - 3600
    messages.adapter.rows = [
        {
            "sender_uid": 123,
            "receiver_id": 900,
            "msg_type": 1,
            "msg_key": "2",
            "timestamp": old,
            "content": '{"content":"历史消息"}',
        }
    ]
    await messages.configure({"enabled": True, "auto_poll": True, "auto_send": True})
    await messages.sync(automatic=True)
    assert not messages.store.all("SELECT * FROM dm_drafts") and not messages.adapter.sent


async def test_automatic_poll_resumes_saved_messages_when_queue_has_space(messages):
    messages.operations.configure({"enabled": True}, account_id="900", character=messages.runtime.character)
    for task in (messages.worker, messages.poller):
        task.cancel()
    await asyncio.gather(messages.worker, messages.poller, return_exceptions=True)
    messages.queue = asyncio.Queue(maxsize=1)
    messages.queue.put_nowait((0, False))
    await messages.configure({"enabled": True, "auto_poll": True})
    await messages.resume_pending()
    messages.adapter.rows = [
        {
            "sender_uid": 123,
            "receiver_id": 900,
            "msg_type": 1,
            "msg_key": str(key),
            "timestamp": int(time.time()) + key,
            "content": '{"content":"新收到的私信"}',
        }
        for key in (1, 2)
    ]
    assert (await messages.sync(automatic=True))["imported"] == 2
    assert not messages.store.all("SELECT id FROM dm_drafts")
    messages.queue.get_nowait()
    messages.queue.task_done()
    assert (await messages.sync(automatic=True))["imported"] == 0
    saved = messages.store.all("SELECT i.message_id FROM dm_drafts d JOIN dm_inbox i ON i.id=d.source_id")
    assert saved == [{"message_id": "2"}]


async def test_private_stories_cannot_enter_dynamic_source_pool(messages):
    from tuber_studio.operations.channels.dynamics import Dynamics

    character = messages.runtime.character
    messages.runtime.context.record(
        "dm:bilibili:123",
        character,
        {"event_id": "p1", "text": "私密故事", "display_name": "鱼宝"},
        "我刚才去了秘密花园。",
        "direct_message",
    )
    dynamics = Dynamics(messages.settings, messages.store, messages.runtime, messages.comments)
    assert not dynamics.list_memories()


async def test_send_cancellation_marks_uncertain_not_retryable(messages):
    identity = messages.enqueue("message", incoming(messages))
    await finished(messages, identity)
    messages.review(identity, "approve")
    entered = asyncio.Event()

    async def interrupted(uid, text, **kwargs):
        entered.set()
        await asyncio.Event().wait()

    messages.adapter.send = interrupted
    task = asyncio.create_task(messages.send(identity))
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert (
        messages.store.one("SELECT status FROM dm_drafts WHERE id=?", (identity,))["status"]
        == "publish_uncertain"
    )
    with pytest.raises(ValueError):
        messages.retry(identity)


async def test_auto_close_is_not_a_receipt_and_new_question_reopens(messages):
    messages.operations.configure({"enabled": True}, account_id="900", character=messages.runtime.character)
    await messages.configure({"enabled": True, "auto_send": True})
    first = incoming(messages, account_id="900", text="谢谢！")
    identity = messages.enqueue("message", first, automatic=True)
    result = await finished(messages, identity)
    assert result["status"] == "closed" and not result["receipt"]
    assert not messages.adapter.sent and not messages.store.all("SELECT * FROM dm_incoming_settlements")
    assert messages.enqueue("message", first, automatic=True) == identity
    second = incoming(messages, account_id="900", key="message-2", text="明天直播几点开始？")
    result = await finished(messages, messages.enqueue("message", second, automatic=True))
    assert result["status"] == "published" and len(messages.adapter.sent) == 1
    check = json.loads(result["answer_check"])
    assert check["interaction"]["reopened"] and check["reply_incoming_ids"] == [second]
    assert messages.store.one(
        "SELECT due FROM interaction_decisions WHERE id=?", (check["interaction"]["id"],)
    )["due"] == 0
    assert messages.store.all("SELECT incoming_id FROM dm_incoming_settlements") == [{"incoming_id": second}]


async def test_auto_reply_targets_only_new_incoming_and_has_receipt(messages):
    messages.operations.configure({"enabled": True}, account_id="900", character=messages.runtime.character)
    await messages.configure({"enabled": True, "auto_send": True})
    source = incoming(messages, account_id="900")
    identity = messages.enqueue("message", source, automatic=True)
    result = await finished(messages, identity)
    assert result["status"] == "published" and len(messages.adapter.sent) == 1
    assert json.loads(result["receipt"])["receiver_id"] == "123"


async def test_stop_is_checked_again_immediately_before_write(messages):
    identity = messages.enqueue("message", incoming(messages))
    await finished(messages, identity)
    messages.review(identity, "approve")
    entered, proceed = asyncio.Event(), asyncio.Event()

    async def gated(uid, text, *, authorized):
        entered.set()
        await proceed.wait()
        if not authorized():
            raise ValueError("授权关闭")
        raise AssertionError("must not write")

    messages.adapter.send = gated
    task = asyncio.create_task(messages.send(identity))
    await entered.wait()
    await messages.configure({"enabled": False})
    proceed.set()
    with pytest.raises(ValueError, match="授权"):
        await task
    assert messages.store.one("SELECT status FROM dm_drafts WHERE id=?", (identity,))["status"] == "approved"


async def test_generation_can_run_during_pending_live_work(messages):
    runtime = messages.runtime
    async with runtime.generation_lock:
        runtime.live.state = "paused"
        runtime.live.queue.append("synthetic-pending-live")
        try:
            identity = messages.enqueue("message", incoming(messages))
            assert (await finished(messages, identity))["status"] == "pending_review"
        finally:
            runtime.live.queue.clear()
            runtime.live.state = "stopped"


def test_message_routes_are_admin_only_and_do_not_offer_arbitrary_send(settings):
    with TestClient(create_app(settings, message_adapter=Delivery())) as client:
        assert client.get("/api/v1/operations/messages").status_code == 401
        assert client.get("/api/v1/operations/messages/policy").status_code == 401
        client.post("/api/v1/system/auth/overlay", json={"token": settings.overlay_token})
        assert client.get("/api/v1/operations/messages").status_code == 401
        assert client.get("/api/v1/operations/messages/policy").status_code == 401
        client.post("/api/v1/system/auth/login", json={"token": settings.admin_token})
        policy = client.get("/api/v1/operations/messages").json()["policy"]
        lightweight_policy = client.get("/api/v1/operations/messages/policy")
        assert lightweight_policy.status_code == 200
        assert lightweight_policy.json() == policy
        assert not policy["enabled"] and policy["channel_max_tokens"] == 2048
        assert (
            client.put("/api/v1/operations/messages/policy", json={"channel_max_tokens": 4096}).json()["channel_max_tokens"]
            == 4096
        )
        assert client.get("/api/v1/operations/messages/policy").json()["channel_max_tokens"] == 4096
        assert client.put("/api/v1/operations/messages/policy", json={"channel_max_tokens": 65537}).status_code == 422
        assert client.post("/api/v1/operations/messages/inbox/999/reply").status_code == 400
        assert client.post(
            "/api/v1/operations/messages/send", json={"receiver_id": "999", "text": "arbitrary"}
        ).status_code in {404, 405}


def test_inbox_link_resolves_an_old_message_in_its_original_account_and_role(settings, monkeypatch):
    app = create_app(settings, message_adapter=Delivery())
    messages, store = app.state.messages, app.state.store
    character = messages.runtime.character
    account = "100"
    monkeypatch.setattr(messages, "display_account_id", lambda: account)
    identity = incoming(messages, account_id=account, text="链接指向的早期来信")
    with store.db:
        store.db.executemany(
            "INSERT INTO dm_inbox(platform,message_id,platform_user_id,display_name,content,sent_at,character_id,account_id) "
            "VALUES('bilibili',?,'123','鱼宝','后来收到的来信',?,?,'100')",
            [(f"later-{index}", time.time() + index, character["id"]) for index in range(101)],
        )
    with TestClient(app) as client:
        path = f"/api/v1/operations/messages/inbox/{identity}/conversation"
        assert client.get(path).status_code == 401
        client.post("/api/v1/system/auth/login", json={"token": settings.admin_token})
        latest = client.get("/api/v1/operations/messages/conversation?platform=bilibili&user_id=123").json()
        assert len(latest["messages"]) == 100 and all(row["id"] != identity for row in latest["messages"])
        located = client.get(path).json()
        assert located["account_id"] == account and located["character_id"] == character["id"]
        assert len(located["messages"]) == 101
        target = next(row for row in located["messages"] if row["id"] == identity)
        assert target["platform_user_id"] == "123" and target["content"] == "链接指向的早期来信"
        account = "200"
        incoming(messages, account_id=account, text="另一账号的同一收件人来信")
        assert client.get(path).status_code == 400
        account = "100"
        other = store.save_character(character | {"id": "other-oc", "name": "其他角色"})
        store.activate(other["id"])
        incoming(messages, account_id=account, key="other-role", text="另一角色的同一收件人来信")
        assert client.get(path).status_code == 400


async def test_failed_public_body_generation_preserves_source_without_any_handoff(messages, monkeypatch):
    comments = messages.comments
    comments.import_items(
        "import-budget",
        [
            {
                "comment_id": "c-budget",
                "platform_user_id": "123",
                "content": "不想在公开评论继续展开个人细节。",
            }
        ],
    )
    source = messages.store.one("SELECT * FROM comments")

    async def incomplete(*args, **kwargs):
        raise ValueError("模型结构化输出未完整结束；未采用结果")

    monkeypatch.setattr(messages.runtime, "generate_reply", incomplete)
    with pytest.raises(ValueError, match="未完整结束"):
        await comments._process_comment(source, messages.runtime.character, False)
    assert (
        messages.store.one("SELECT content FROM comments WHERE id=?", (source["id"],))["content"]
        == source["content"]
    )
    assert not messages.store.all("SELECT * FROM drafts")
    assert not messages.store.all("SELECT * FROM dm_drafts") and not messages.adapter.sent


async def test_dm_failure_classification_separates_send_limit_terminal_and_transient(messages):
    from tuber_studio.core.errors import PlatformRejected, SendLimitReached
    from tuber_studio.operations.channels.direct_messages.settlement import classify_dm_rejection

    assert classify_dm_rejection(PlatformRejected(2, "非法参数")) == "terminal"
    assert classify_dm_rejection(PlatformRejected(21020, "黑名单拒收")) == "terminal"
    assert classify_dm_rejection(PlatformRejected(-412, "平台限流")) == "transient"
    assert classify_dm_rejection(PlatformRejected(-101, "登录失效")) == "transient"

    source = incoming(messages, key="m-limit", text="方便私聊吗")
    draft_id = messages.enqueue("message", source)
    await finished(messages, draft_id)
    messages.review(draft_id, "approve")

    async def fail_limit(*args, **kwargs):
        raise SendLimitReached("达到私信每小时发送上限", 9999999999.0)

    messages.adapter.send = fail_limit
    with pytest.raises(SendLimitReached):
        await messages._send_once(draft_id)
    draft_after_limit = messages.store.one("SELECT status,error FROM dm_drafts WHERE id=?", (draft_id,))
    assert draft_after_limit["status"] == "approved"
    assert draft_after_limit["error"] is None
    assert messages.store.one("SELECT status FROM dm_attempts WHERE draft_id=? ORDER BY id DESC LIMIT 1", (draft_id,))["status"] == "cancelled"

    async def fail_terminal(*args, **kwargs):
        raise PlatformRejected(2, "非法参数")

    messages.adapter.send = fail_terminal
    with pytest.raises(PlatformRejected) as exc_info:
        await messages.send(draft_id)
    assert getattr(exc_info.value, "write_token", None) is None
    assert messages.store.one("SELECT status FROM dm_drafts WHERE id=?", (draft_id,))["status"] == "failed"
    assert messages.store.one("SELECT status FROM dm_attempts WHERE draft_id=? ORDER BY id DESC LIMIT 1", (draft_id,))["status"] == "failed"
    with pytest.raises(ValueError, match="平台已拒绝"):
        messages.retry(draft_id)


async def test_failure_to_record_rejection_preserves_reconciliation_after_restart(messages):
    from tuber_studio.core.errors import PlatformRejected

    identity = messages.enqueue("message", incoming(messages))
    await finished(messages, identity)
    messages.review(identity, "approve")
    messages.adapter.send = AsyncMock(side_effect=PlatformRejected(2, "非法参数"))
    messages.store.execute(
        "CREATE TEMP TRIGGER interrupt_rejection BEFORE UPDATE OF status ON dm_attempts "
        "WHEN NEW.status='failed' BEGIN SELECT RAISE(ABORT, 'interrupted'); END"
    )
    with pytest.raises(sqlite3.IntegrityError, match="interrupted"):
        await messages._send_once(identity)
    messages._init_storage(messages.store)
    row = messages.store.one("SELECT * FROM dm_drafts WHERE id=?", (identity,))
    assert row["status"] == "publish_uncertain"
    assert messages.store.one("SELECT status FROM dm_attempts WHERE draft_id=?", (identity,))["status"] == "uncertain"
    with pytest.raises(ValueError):
        messages.retry(identity)
    messages.adapter.send.assert_awaited_once()


def test_get_messages_endpoint_compacts_heavy_internal_traces_without_mutating_source(settings, monkeypatch):
    app = create_app(settings, message_adapter=Delivery())
    messages, store, runtime = app.state.messages, app.state.store, app.state.runtime
    character = runtime.character
    account = "900"
    monkeypatch.setattr(messages, "display_account_id", lambda: account)

    source_id = incoming(messages, account_id=account, key="m-compact", text="私聊问个问题")
    now = time.time()
    answer_check = {"reply_incoming_ids": [source_id], "trace": "x" * 2048}
    video_evidence = {"segments": [{"text": "字幕片段"}], "raw_frames": ["y" * 2048]}
    trigger_source = {"kind": "message", "message_id": "m-compact"}
    outreach_check = {"previous_draft_id": 1, "assessment": {"reason": "ok", "invitation_quote": "私聊"}}

    priv = runtime.continuations.begin(
        "generation.browsing",
        "bv-private-1",
        {"account_id": account, "character": {"id": character["id"]}, "schema": "ChannelDecision"},
        {"kind": "model_error", "message": "生成中断"},
        original_output={"action": "handoff_private", "text": "私下回复内容"},
    )
    runtime.continuations.bind_source_view(priv["id"], "browsing", "bv-private-1", "测试视频标题")

    with store.db:
        cur = store.db.execute(
            "INSERT INTO dm_drafts(platform,platform_user_id,display_name,source_kind,source_id,character_id,character_version,"
            "status,text,reason,answer_check,created_at,updated_at,account_id,video_evidence,trigger_source,outreach_check,generation_continuation_id) "
            "VALUES('bilibili','123','鱼宝','message',?,?,?,'pending_review','草稿正文','回复原因',?,?,?,?,?,?,?,?)",
            (
                source_id,
                character["id"],
                character["version"],
                json.dumps(answer_check, ensure_ascii=False),
                now,
                now,
                account,
                json.dumps(video_evidence, ensure_ascii=False),
                json.dumps(trigger_source, ensure_ascii=False),
                json.dumps(outreach_check, ensure_ascii=False),
                priv["id"],
            ),
        )
        draft_id = cur.lastrowid

    runtime.continuations.begin(
        "messages",
        draft_id,
        {"account_id": account, "character": {"id": character["id"], "version": character["version"]}, "source_id": source_id},
        {"kind": "style_diagnostic", "message": "请保持口吻自然"},
        original_output={"spoken_text": "原始草稿正文"},
    )

    raw_before = messages.list()
    raw_draft = next(item for item in raw_before["drafts"] if item["id"] == draft_id)
    assert "answer_check" in raw_draft and "video_evidence" in raw_draft
    assert any("context" in rev for rev in raw_draft["continuation"]["revisions"])
    assert any(
        "context" in rev
        for item in raw_before["private_continuations"]
        for rev in item["revisions"]
    )

    with TestClient(app) as client:
        client.post("/api/v1/system/auth/login", json={"token": settings.admin_token})
        resp = client.get("/api/v1/operations/messages")
        assert resp.status_code == 200
        body = resp.json()
        # Underlying service/cache dicts and DB remain unmutated.
        raw_after = messages.list()

    assert body["policy"] == raw_before["policy"]
    assert body["users"] == raw_before["users"]
    draft = next(item for item in body["drafts"] if item["id"] == draft_id)
    assert "answer_check" not in draft
    assert "video_evidence" not in draft
    assert draft["text"] == "草稿正文"
    assert draft["reply_source_ids"] == [source_id]
    assert draft["trigger_source"] == trigger_source
    assert draft["outreach_check"] == outreach_check
    assert draft["generation_continuation_id"] == priv["id"]
    for key in ("illustration", "delivery_steps"):
        assert key in draft

    cont_revs = draft["continuation"]["revisions"]
    assert cont_revs
    assert all("context" not in rev for rev in cont_revs)
    feedback_rev = next(rev for rev in cont_revs if rev["phase"] == "feedback")
    assert feedback_rev["output"] == {"spoken_text": "原始草稿正文"}
    assert feedback_rev["feedback"] == {"kind": "style_diagnostic", "message": "请保持口吻自然"}
    assert all(
        {"id", "continuation_id", "episode", "recovery", "phase", "status", "action", "output", "feedback", "created_at"}
        == set(rev)
        for rev in cont_revs
    )

    priv_items = body["private_continuations"]
    assert priv_items
    priv_revs = priv_items[0]["revisions"]
    assert priv_revs
    assert all("context" not in rev for rev in priv_revs)
    priv_feedback = next(rev for rev in priv_revs if rev["phase"] == "feedback")
    assert priv_feedback["output"] == {"action": "handoff_private", "text": "私下回复内容"}
    assert priv_feedback["feedback"] == {"kind": "model_error", "message": "生成中断"}

    raw_after_draft = next(item for item in raw_after["drafts"] if item["id"] == draft_id)
    assert "answer_check" in raw_after_draft and "video_evidence" in raw_after_draft
    assert any("context" in rev for rev in raw_after_draft["continuation"]["revisions"])
    assert any(
        "context" in rev
        for item in raw_after["private_continuations"]
        for rev in item["revisions"]
    )

    from tuber_studio.app.routes.operations_channels import _compact_messages_payload

    compacted_copy = _compact_messages_payload(raw_before)
    assert compacted_copy is not raw_before
    assert "answer_check" in raw_draft and "video_evidence" in raw_draft
    assert any("context" in rev for rev in raw_draft["continuation"]["revisions"])
    assert any(
        "context" in rev
        for item in raw_before["private_continuations"]
        for rev in item["revisions"]
    )

