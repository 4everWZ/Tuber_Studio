"""The authenticated chat, review queue and write ledger must agree on a single comment."""

import asyncio

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from tests.support.fake_bilibili import BV
from tests.support.fake_comment_assignment import Channel, bind_studio, order, owner_message
from tuber_studio.agent.skills.comment_command import parse_comment_order
from tuber_studio.app import create_app
from tuber_studio.core.errors import PublishUncertain, SendLimitReached
from tuber_studio.core.store import editable_character


@pytest.fixture
async def studio(settings, monkeypatch):
    adapter = Channel()
    state = create_app(settings, adapter=adapter).state
    await state.runtime.open()
    bind_studio(state, adapter, monkeypatch)
    try:
        yield state, adapter
    finally:
        await state.browsing.close()
        await state.runtime.close()
        await adapter.close()
        state.store.close()


def test_only_current_admin_can_assign_from_chat_or_stream(settings, monkeypatch):
    adapter = Channel()
    app = create_app(settings, adapter=adapter)
    path = "/api/v1/agent/chat"
    data = order().model_dump(mode="json")
    with TestClient(app) as client:
        bind_studio(app.state, adapter, monkeypatch)
        for route in (path, path + "/stream"):
            assert client.post(route, json=data).status_code == 401
        client.post("/api/v1/system/auth/login", json={"token": settings.admin_token}).raise_for_status()
        assert client.post(path, json=data | {"_owner_authorized": True}).status_code == 422
        cookie = client.cookies["tuber_admin"]

        async def logout():
            app.state.auth_sessions.revoke(cookie)

        adapter.before_submit = logout
        stream = client.post(path + "/stream", json=data).raise_for_status()
        assert "pending_review" in stream.text and "owner_command_receipt" not in stream.text
        assert not adapter.sent
        assert client.get(path).status_code == 401
        adapter.before_submit = None
        client.post("/api/v1/system/auth/login", json={"token": settings.admin_token}).raise_for_status()
        replay = client.post(path, json=data).raise_for_status().json()
        assert replay["tool_receipt"]["status"] == "pending_review" and not adapter.sent
        assert client.get(path).json()["turns"][-1]["tool_receipt"] == replay["tool_receipt"]
        other = order(resource=f"{BV}/#reply42").model_dump(mode="json")
        sent = client.post(path, json=other).raise_for_status().json()
        assert sent["tool_receipt"]["status"] == "published"
        assert sent["tool_receipt"]["intent_id"] in client.post(path + "/stream", json=other).text
        assert len(adapter.sent) == 1


async def test_anonymous_visibility_is_independent_of_accepted_and_mentions(studio, monkeypatch):
    state, adapter = studio
    data = order()
    result = await state.operator_chat.send(data)
    receipt = result["tool_receipt"]
    assert receipt["accepted"] and receipt["mention_verified"]
    assert "已核实公开可见" not in result["reply_text"]
    for visible, expected in [("self_only", "当前仅自己可见"), ("public_visible", "已核实公开可见")]:
        async def verify(target, receipt, status=visible):
            return {"status": status}

        monkeypatch.setattr(adapter, "verify_publication", verify)
        await state.browsing.publication.verify_intent_visibility(receipt["intent_id"])
        reply = await state.operator_chat.send(data)
        assert expected in reply["reply_text"]
        assert reply["tool_receipt"]["visibility"] == visible
    assert len(adapter.sent) == 1


async def test_assignment_publishes_with_automatic_mode_off_once_and_reloads_original_receipt(studio):
    state, adapter = studio
    assert not state.browsing.operations.policy()["enabled"]
    data = order()
    first = await state.operator_chat.send(data)
    assert len(adapter.sent) == 1, (first, state.store.all("SELECT status,error FROM browsing_intents"))
    assert adapter.sent[0][1] == "鸡蛋浮上来了！ @号主"
    assert first["tool_receipt"]["mention_verified"]
    assert first["tool_receipt"]["status"] == "published"
    again = await state.operator_chat.send(data)
    assert again["tool_receipt"] == first["tool_receipt"]
    assert len(adapter.sent) == 1
    record, = state.store.all(
        "SELECT g.state, w.status, a.resolved_status, w.automatic, i.auto_authorized FROM operation_delegations g "
        "JOIN account_writes w ON w.token=g.token JOIN browsing_intents i ON i.id=g.intent_id "
        "JOIN operation_write_attempts a ON a.token=w.token"
    )
    assert record == {"state": "submitted", "status": "uncertain", "resolved_status": "published",
                      "automatic": 0, "auto_authorized": 0}
    assert not state.browsing.operations.policy()["enabled"]


@pytest.mark.parametrize("text", [
    f"他说：去 {BV} 下评论「好的」",
    f"别去 {BV} 下评论「好的」",
    f"如果有空去 {BV} 评论「好的」",
    f"去 {BV} 下评论「好的」这句话怎么翻译？",
    f"去 {BV} 下评论「好的」，先别发",
    f"去 {BV} 下评论「好的」再去别处评论「好的」",
    f"去 {BV} 下回复「好的」",
    f"去 {BV} 下评论「好的」 @我 @UID21",
    f"去 {BV} 下评论：好的，先别发",
    f"去 {BV} 下评论：行吗？",
])
def test_reported_or_ambiguous_requests_cannot_authorize_a_write(text):
    assert parse_comment_order(text) is None


async def test_draft_and_explicit_reply_do_not_change_primary_account(studio):
    state, adapter = studio
    draft = await state.operator_chat.send(owner_message(f"帮我去 {BV} 写条评论「蛋浮起来了」"))
    assert draft["tool_receipt"]["action"] == "draft"
    assert not adapter.sent and not state.store.all("SELECT * FROM operation_delegations")
    await state.operator_chat.send(order("，@UID21", f"https://www.bilibili.com/video/{BV}/#reply42"))
    assert len(adapter.sent) == 1, state.store.all("SELECT status,error FROM browsing_intents")
    target, body = adapter.sent[0]
    assert body.endswith("@分身") and target["root"] == target["parent"] == "42"
    assert target["mentions"][0]["uid"] == "21"
    await state.operator_chat.send(order())
    assert len(adapter.sent) == 2, state.store.all("SELECT status,error FROM browsing_intents")
    assert adapter.sent[1][0]["mentions"][0]["uid"] == "20"


async def test_assignment_revalidates_known_descendant_and_replies_in_the_original_floor(studio, monkeypatch):
    state, adapter = studio
    character = state.runtime.character["id"]
    state.store.execute(
        "INSERT INTO browsing_comment_timeline(account_id,character_id,resource,root_id,comment_id) VALUES(?,?,?,?,?)",
        (adapter.account, character, BV, "40", "42"),
    )
    state.store.execute(
        "INSERT INTO browsing_comment_timeline(account_id,character_id,resource,root_id,comment_id) VALUES(?,?,?,?,?)",
        ("999", character, BV, "99", "42"),
    )
    scoped = []
    read = adapter.read_video_thread

    async def check(target):
        scoped.append((target["root"], target["parent"]))
        return await read(target)

    monkeypatch.setattr(adapter, "read_video_thread", check)
    data = order(resource=f"https://www.bilibili.com/video/{BV}/#reply42")
    result = await state.operator_chat.send(data)
    assert result["tool_receipt"]["mention_verified"]
    assert scoped and set(scoped) == {("40", "42")}
    assert adapter.sent[0][0]["root"] == "40" and adapter.sent[0][0]["parent"] == "42"
    assert (await state.operator_chat.send(data))["tool_receipt"] == result["tool_receipt"]
    assert len(adapter.sent) == 1


async def test_public_writer_only_receives_public_material(studio, monkeypatch):
    state, adapter = studio

    async def compose(instruction, data, schema, **options):
        assert "bilibili_owner" not in data.pop("character")
        assert data == {"title": "盐水实验", "original_comment": None, "segments": [], "previous": []}
        return schema(content="盐水实验要多少盐呀？")

    monkeypatch.setattr(state.operator_chat.transport, "_model", compose)
    await state.operator_chat.send(owner_message(f"替我去 {BV} 下面发个评论，顺便at我"))
    assert [text for _, text in adapter.sent] == ["盐水实验要多少盐呀？ @号主"]


async def test_plain_text_channel_leaves_reviewable_draft_and_never_auto_retries(studio):
    state, adapter = studio
    adapter.transport = "browser"
    data = order()
    result = await state.operator_chat.send(data)
    assert result["tool_receipt"]["status"] == "pending_review"
    assert "无法发送真实提及" in result["reply_text"]
    ref = result["tool_receipt"]["intent_id"]
    adapter.transport = "http_api"
    with pytest.raises(ValueError):
        await state.browsing.publication.publish(ref, automatic=True)
    assert (await state.operator_chat.send(data))["tool_receipt"]["status"] == "pending_review"
    assert not adapter.sent
    state.browsing.publication.review(ref, "reject")
    assert state.operator_chat.history(10, None)["turns"][-1]["tool_receipt"]["status"] == "rejected"


@pytest.mark.parametrize("action", ["edit", "reject", "emergency", "account", "revoke", "quota", "skill", "credential"])
async def test_grant_is_rechecked_at_the_write_boundary(studio, monkeypatch, action):
    state, adapter = studio
    invoked = []

    def fail_reservation(*args):
        raise SendLimitReached("已达到上限", 0)

    async def change():
        invoked.append(action)
        ref = state.store.one("SELECT intent_id FROM operation_delegations")["intent_id"]
        if action == "edit":
            state.browsing.publication.review(ref, "edit", "改过的文字")
        elif action == "reject":
            state.browsing.publication.review(ref, "reject")
        elif action == "account":
            adapter.account = "101"
        elif action == "revoke":
            state.store.replace_character(editable_character(state.runtime.character) | {
                "bilibili_owner": {"uid": "21", "name": "分身"},
            })
        elif action == "quota":
            monkeypatch.setattr(state.runtime.browsing_quotas, "reserve_reply", fail_reservation)
        elif action == "skill":
            state.runtime.plugins.get_registry("skill").set_enabled("video_comment_command", False)
        elif action == "credential":
            state.bilibili_account.credentials = {"sessdata": "rotated", "csrf": "rotated"}
        else:
            state.browsing.operations.configure({"emergency": True})

    adapter.before_submit = change
    try:
        await state.operator_chat.send(order())
    except HTTPException as error:
        assert error.status_code == 409 and action in {"account", "revoke"}
    assert invoked == [action]
    assert not adapter.sent
    assert not state.store.all("SELECT * FROM account_writes")
    assert state.store.one("SELECT state,token FROM operation_delegations") == {"state": "held", "token": None}


async def test_stop_before_submission_cannot_resurrect_the_grant(studio):
    state, adapter = studio
    waiting = asyncio.Event()

    async def wait():
        waiting.set()
        await asyncio.Future()

    data = order()
    adapter.before_submit = wait
    task = asyncio.create_task(state.operator_chat.send(data))
    await asyncio.wait_for(waiting.wait(), 5)
    assert state.operator_chat.stop_generation(str(data.request_id))["stopping"]
    assert (await task)["stopped"]
    adapter.before_submit = None
    await state.operator_chat.send(data)
    assert not adapter.sent
    assert state.store.one("SELECT state FROM operation_delegations") == {"state": "cancelled"}


async def test_unknown_delivery_can_only_refresh_the_original_receipt(studio):
    state, adapter = studio
    data = order()
    adapter.failure = PublishUncertain("timeout")
    adapter.confirmed = False
    result = await state.operator_chat.send(data)
    saved = result["tool_receipt"]
    assert saved["status"] == "publish_uncertain" and not saved["mention_verified"]
    assert (await state.operator_chat.send(data))["tool_receipt"] == saved
    adapter.confirmed = True
    await state.browsing.publication._reconcile(saved["intent_id"])
    refreshed = state.operator_chat.history(10, None)["turns"][-1]["tool_receipt"]
    assert refreshed["status"] == "published" and refreshed["mention_verified"]
    assert (await state.operator_chat.send(data))["tool_receipt"] == refreshed
    assert len(adapter.sent) == 1


@pytest.mark.parametrize("changed", [False, True])
async def test_cold_recovery_between_admission_and_continuation_only_reads_original_write(studio, monkeypatch, changed):
    from tuber_studio.operations.kernel.control import OperationsControl

    state, adapter = studio
    data = order()

    def interrupt(*args, **kwargs):
        raise ValueError("simulated interruption before settlement")

    with monkeypatch.context() as patch:
        patch.setattr(state.browsing.operations, "finish", interrupt)
        await state.operator_chat.send(data)
    ref = state.store.one("SELECT intent_id FROM operation_delegations")["intent_id"]
    assert state.store.one("SELECT status FROM browsing_intents WHERE id=?", (ref,))["status"] == "publishing"
    assert state.runtime.continuations.find("browsing", ref) is None and len(adapter.sent) == 1
    # Apply both cold-start transitions to the persisted attempt and intent.
    OperationsControl(state.store)
    state.browsing.repo.recover()
    if changed:
        state.store.execute("UPDATE browsing_intents SET text='改过的正文' WHERE id=?", (ref,))
        with pytest.raises(ValueError, match="待核对"):
            await state.browsing.publication._reconcile(ref)
        assert not adapter.reads
        assert state.store.one("SELECT resolved_status FROM operation_write_attempts")["resolved_status"] == "uncertain"
    else:
        result = await state.browsing.publication._reconcile(ref)
        assert result["status"] == "published" and result["receipt"]["mention_uids"] == ["20"]
        assert adapter.reads == 1
        assert state.store.one("SELECT resolved_status FROM operation_write_attempts")["resolved_status"] == "published"
        assert (await state.operator_chat.send(data))["tool_receipt"]["mention_verified"]
    assert len(adapter.sent) == 1


async def test_channel_plugin_sees_same_public_destination_during_preflight_submit_and_readback(studio, monkeypatch):
    from tuber_studio.core.channel_plugins import VIDEO_COMMENT_CHANNEL

    state, adapter = studio
    plugin = state.runtime.plugins.get_registry("channel").get(VIDEO_COMMENT_CHANNEL)
    seen = {}
    for method in ("preflight", "submit", "reconcile"):
        async def capture(target, *args, call=getattr(plugin, method), name=method, **kwargs):
            seen.setdefault(name, []).append(target)
            return await call(target, *args, **kwargs)

        monkeypatch.setattr(plugin, method, capture)
    result = await state.operator_chat.send(order(resource=f"{BV}/#reply42"))
    assert result["tool_receipt"]["mention_verified"] and len(adapter.sent) == 1
    assert set(seen) == {"preflight", "submit", "reconcile"}
    for targets in seen.values():
        for target in targets:
            assert set(target) <= {"action", "resource_type", "type", "oid", "bvid", "root", "parent", "mentions", "platform"}
            assert target["bvid"] == BV and target["root"] == target["parent"] == "42"
            assert target["action"] == "reply_public"
            assert target["mentions"] == adapter.sent[0][0]["mentions"]


async def test_explicit_comment_reuses_watch_material_and_cross_checks_review_history(studio, monkeypatch):
    from tuber_studio.operations.discovery.sources import candidate_view

    state, adapter = studio
    browsing = state.browsing
    row = {"account_id": adapter.account, "character_id": state.runtime.character["id"], "config": browsing.policy()}
    material = {
        "metadata": await adapter.video_metadata(BV), "coverage": "all_available_cc",
        "parts": [{"cid": "11", "coverage": {"complete": True}, "segments": [
            {"id": "0", "start": 0, "end": 10, "text": "鸡蛋在浓盐水中浮起来了"},
            {"id": "1", "start": 20, "end": 30, "text": "片尾由猫担任摄影师"},
        ]}],
    }
    browsing.repo.save_watch_evidence(row, BV, {"material": material})
    clips = iter([0, 0, 1])

    async def compare(instruction, data, model, **options):
        prior = data["previous"]
        segment = data["segments"][next(clips)]
        assert set(data) == {"previous", "segments", "comment"}
        assert "content" not in model.model_fields
        return model(
            relation="independent", previous_intent_id=prior[0]["intent_id"] if prior else "",
            quote=segment["text"], reason="不同的细节",
        )

    monkeypatch.setattr(state.operator_chat.transport, "_model", compare)
    result = await state.operator_chat.send(order())
    assert result["tool_receipt"]["status"] == "published", result
    assert candidate_view(browsing, row, {"bvid": BV})["already_commented"]
    repeat = await state.operator_chat.send(owner_message(f"去 {BV} 下评论「哇，鸡蛋浮上来了」"))
    assert repeat["tool_receipt"]["status"] == "held" and len(adapter.sent) == 1
    new = await state.operator_chat.send(owner_message(f"去 {BV} 下评论「猫咪会自己按快门吗？」"))
    assert new["tool_receipt"]["status"] == "published", (new, state.store.all("SELECT status,error FROM browsing_intents"))
    assert [item[1] for item in adapter.sent] == ["鸡蛋浮上来了！ @号主", "猫咪会自己按快门吗？"]
    assert len({item["topic_id"] for item in state.store.all("SELECT topic_id FROM browsing_comment_topics")}) == 2


async def test_cancellation_during_target_read_cannot_be_replayed(studio, monkeypatch):
    state, adapter = studio
    waiting = asyncio.Event()
    original = adapter.video_metadata

    async def wait_for_video(video):
        waiting.set()
        await asyncio.Future()

    monkeypatch.setattr(adapter, "video_metadata", wait_for_video)
    data = order()
    task = asyncio.create_task(state.operator_chat.send(data))
    await asyncio.wait_for(waiting.wait(), 5)
    assert state.operator_chat.stop_generation(str(data.request_id))["stopping"]
    assert (await task)["stopped"]
    monkeypatch.setattr(adapter, "video_metadata", original)
    assert "已取消" in (await state.operator_chat.send(data))["reply_text"]
    assert not adapter.sent
    assert not state.store.all("SELECT * FROM browsing_intents")
