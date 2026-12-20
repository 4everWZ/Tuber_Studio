"""Synthetic private traffic only. No platform submission or live credentials."""

import asyncio
import json
import time

import pytest
from fastapi.testclient import TestClient

from tests.support.fake_bilibili import DMDelivery
from tests.support.operations_helpers import messages as messages
from tuber_studio.app import create_app
from tuber_studio.core.inbound import InboundKind
from tuber_studio.infra.platforms.bilibili.messages import (
    BilibiliMessagesAdapter,
    dm_history_kind,
    parse_dm_history_row,
)


def wire(seq, text="几点开播？", **fields):
    return {
        "msg_key": str(1000 + seq), "msg_seqno": seq, "receiver_type": 1, "msg_status": 0,
        "msg_type": 1, "msg_source": 0, "sender_uid": "123", "receiver_id": "900",
        "content": {"content": text}, "timestamp": int(time.time()) + 1, **fields,
    }


@pytest.mark.parametrize(("fields", "expected"), [
    ({"is_system_msg": True}, "system"),
    ({"msg_type": 10}, "system"),
    ({"is_auto_reply": 1}, "service"),
    ({"is_biz_msg": 1}, "service"),
    ({"receiver_type": 2}, "group"),
    ({"sender_uid": "900", "receiver_id": "123"}, "self"),
    ({"sender_uid": "456"}, "unknown"),
    ({"receiver_id": "999"}, "unknown"),
    ({"msg_type": 991}, "unknown"),
    *[({"msg_source": code}, "user") for code in (1, 2, 3, 4, 7)],
    *[({"msg_source": code}, "service") for code in (8, 9, 10, 11, 12, 19)],
    *[({"msg_source": code}, "system") for code in (5, 6, 13, 16, 17, 18)],
    ({"msg_source": 1, "notify_code": "notice"}, "system"),
    ({"msg_source": 7, "is_service_msg": 1}, "service"),
    ({"msg_source": True}, "unknown"),
    ({"msg_source": "7"}, "unknown"),
    ({"msg_source": 99}, "unknown"),
    ({"msg_type": True}, "unknown"),
    ({"official_verify": {"type": 1}}, "user"),
])
def test_wire_kind_never_uses_nickname_or_message_text(fields, expected):
    row = wire(1, "系统通知", nickname="系统通知", **fields)
    assert dm_history_kind(row, "123", "900") == expected
    if expected in {"system", "service", "group", "unknown"} and not fields.keys() & {"receiver_id", "sender_uid"}:
        assert parse_dm_history_row(row) is None


async def test_mobile_history_revalidates_matching_incoming_and_manual_takeover_only(messages):
    receipt = wire(2, "manual", sender_uid="900", receiver_id="123", msg_source=7)
    incoming = wire(1, msg_source=99)
    messages.adapter.rows = [incoming, receipt]
    await messages.sync()
    store = messages.store
    store.execute("UPDATE dm_operator_replies SET origin='excluded'")
    assert not store.one("SELECT id FROM dm_user_inbox")
    for change in ({"content": {"content": "changed"}}, {"timestamp": receipt["timestamp"] - 1},
                   {"msg_seqno": 3}, {"msg_source": 9}):
        messages.adapter.rows = [incoming, receipt | change]
        await messages.sync()
        assert store.one("SELECT origin FROM dm_operator_replies")["origin"] == "excluded"
    messages.adapter.rows = [incoming | {"msg_source": 2}, receipt]
    await messages.sync()
    assert store.one("SELECT COUNT(*) n FROM dm_user_inbox")["n"] == 1
    assert store.one("SELECT origin FROM dm_operator_replies")["origin"] == "operator"
    assert not store.one("SELECT 1 FROM dm_attempts")


async def test_session_flags_and_unknown_card_do_not_hide_a_later_user(messages, monkeypatch):
    messages.poller.cancel()
    await asyncio.gather(messages.poller, return_exceptions=True)
    adapter = BilibiliMessagesAdapter({"sessdata": "fixture"})
    messages.adapter = adapter
    calls = []

    async def read(path, params):
        if path.endswith("/nav"):
            return {"mid": 900}
        if path.endswith("/get_sessions"):
            return {"session_list": [
                {"talker_id": 0, "session_type": 1},
                {"talker_id": 900, "session_type": 1},
                {"talker_id": 222, "session_type": 2},
                {"talker_id": 333, "session_type": 1, "is_system_session": 1},
                {"talker_id": 123, "session_type": 1},
            ]}
        assert path.endswith("/fetch_session_msgs")
        peer = params["talker_id"]
        calls.append(peer)
        if peer == "333":
            return {"messages": [wire(1, sender_uid=peer)]}
        if not params.get("end_seqno"):
            return {"messages": [wire(4, msg_type=998), wire(3, is_service=True, timestamp=1)], "has_more": True}
        return {"messages": [wire(2, "系统通知")]}

    monkeypatch.setattr(adapter, "_get", read)
    account, role = "900", messages.runtime.character["id"]
    messages.operations.configure({"enabled": True}, account_id=account, character=messages.runtime.character)
    messages.store.set(f"message_inbox_cutoff:{account}:{role}", time.time() - 10)
    monkeypatch.setattr(messages, "_schedule", lambda *_: None)
    await messages.configure({"enabled": True, "auto_poll": True})
    await messages.resume_pending()
    assert await messages.sync(automatic=True) == {"imported": 1, "errors": []}
    assert calls == ["333", "123", "123"]
    assert adapter.session_source("901", "333") is None
    assert messages.store.one("SELECT newest FROM dm_sync_cursors WHERE platform_user_id='123'")["newest"] == 4
    assert messages.store.all("SELECT source_kind FROM dm_inbox ORDER BY sequence") == [
        {"source_kind": kind} for kind in ("system", "user", "service", "unknown")
    ]
    draft, = messages.store.all("SELECT * FROM dm_drafts")
    event = messages._event(draft, messages.runtime.character)
    assert [item["text"] for item in event["conversation"]] == ["系统通知"]
    assert not messages.store.one("SELECT 1 FROM dm_attempts")


async def test_reclassification_of_merged_source_stops_submission_and_preserves_receipts(messages):
    db = messages.store
    rows = [wire(1), wire(2), wire(3, sender_uid="900", receiver_id="123", is_auto_reply=True)]
    messages.adapter.rows = rows
    assert (await messages.sync())["imported"] == 2
    assert not db.one("SELECT 1 FROM dm_operator_replies")
    first, last = [row["id"] for row in db.all("SELECT id FROM dm_inbox ORDER BY id")]
    identity = messages.enqueue("message", last, schedule=False)
    await messages._generate(identity, False)
    assert db.one("SELECT id FROM dm_actionable_drafts WHERE id=?", (identity,))
    messages.review(identity, "approve")
    before, = messages.list()["drafts"]
    assert before["reply_eligible"] and set(before["reply_source_ids"]) == {first, last}
    rows[0]["is_system_msg"] = True
    assert (await messages.sync())["imported"] == 0
    with pytest.raises(ValueError, match="来源未核实"):
        await messages.send(identity)
    after, = messages.conversation(inbox_id=last)["drafts"]
    assert after["inbound_kind"] == "user" and not after["reply_eligible"]
    assert after["text"] == before["text"] and after["status"] == "approved"
    assert not db.one("SELECT 1 FROM dm_attempts") and not messages.adapter.sent
    db.execute("UPDATE dm_drafts SET status='pending_review' WHERE id=?", (identity,))
    assert not db.one("SELECT id FROM dm_actionable_drafts WHERE id=?", (identity,))
    db.execute("UPDATE dm_drafts SET status='publish_uncertain' WHERE id=?", (identity,))
    assert db.one("SELECT id FROM dm_actionable_drafts WHERE id=?", (identity,))
    messages._init_storage(db)
    with pytest.raises(ValueError, match="核对"):
        await messages.send(identity)
    assert db.one("SELECT status FROM dm_drafts")["status"] == "publish_uncertain"
    assert not messages.adapter.sent


def test_old_unknown_is_visible_until_same_account_reread_and_history_stays_manual(settings, monkeypatch):
    adapter = DMDelivery()
    app = create_app(settings, message_adapter=adapter)
    svc, db = app.state.messages, app.state.store
    character = svc.runtime.character["id"]
    account = "900"
    monkeypatch.setattr(svc, "display_account_id", lambda: account)
    monkeypatch.setattr(svc, "_schedule", lambda *_: None)
    now = int(time.time())
    with db.db:
        db.db.executescript("""
            DROP VIEW dm_actionable_drafts;
            DROP VIEW dm_reply_sources;
            DROP VIEW dm_user_inbox;
            ALTER TABLE dm_inbox DROP COLUMN source_kind;
        """)
        db.db.executemany(
            "INSERT INTO dm_inbox(id,platform,account_id,character_id,platform_user_id,message_id,content,sent_at,metadata) "
            "VALUES(?,'bilibili','900',?,'123',?,'几点开播？',?,?)",
            [(key, character, str(1000 + key), now - 60, json.dumps(meta)) for key, meta in enumerate(
                ({"msg_type": 1}, {"msg_type": 10}, {"is_service": True}), 1
            )],
        )
    db.set(f"message_inbox_cutoff:900:{character}", now)
    db.execute("INSERT INTO dm_recovered_incoming VALUES(1)")
    svc._init_storage(db)
    svc._init_storage(db)
    path = "/api/v1/operations/messages"
    with TestClient(app) as client:
        client.post("/api/v1/system/auth/login", json={"token": settings.admin_token}).raise_for_status()
        client.put(path + "/policy", json={"enabled": True}).raise_for_status()
        old = client.get(path + "/inbox/1/conversation").raise_for_status().json()["messages"]
        assert [item["source_kind"] for item in old] == ["unknown", "system", "service"]
        assert all(item["historical"] and not item["reply_eligible"] for item in old)
        for identity in (1, 2, 3):
            assert client.post(f"{path}/inbox/{identity}/reply").status_code == 400
        adapter.rows = [wire(1, timestamp=now - 60)]
        client.post(path + "/sync").raise_for_status()
        merged = client.get(path + "/inbox/1/conversation").raise_for_status().json()["messages"]
        assert merged[0]["id"] == 1 and merged[0]["historical"] and merged[0]["reply_eligible"]
        assert db.one("SELECT source_kind FROM dm_inbox WHERE id=1")["source_kind"] == InboundKind.USER
        account = "901"
        assert client.post(path + "/inbox/1/reply").status_code == 400
        account = "900"
        client.post(path + "/inbox/1/reply").raise_for_status()
        data = client.get(path).raise_for_status().json()
        draft, = data["drafts"]
        assert draft["inbound_kind"] == "user" and draft["reply_eligible"] and draft["historical"]
        user, = data["users"]
        assert user["source_kind"] == "user" and user["historical"]
        assert not adapter.sent


def test_workbench_review_counts_follow_source_recheck_and_keep_original(settings, monkeypatch):
    app = create_app(settings, message_adapter=DMDelivery())
    svc, db = app.state.messages, app.state.store
    role = svc.runtime.character["id"]
    monkeypatch.setattr(svc, "display_account_id", lambda: "900")
    db.execute(
        "INSERT INTO dm_drafts(platform,account_id,character_id,character_version,platform_user_id,"
        "source_kind,source_id,status,text,created_at,updated_at) "
        "VALUES('bilibili','900',?,1,'123','message',1,'pending_review','draft',1,1)", (role,),
    )
    assert app.state.browsing.review_counts("900", role)["messages"] == 0
    svc._ingest_history([wire(1, timestamp=100, msg_source=7)], "123", "900", "sample")
    assert app.state.browsing.review_counts("900", role)["messages"] == 1
    svc._ingest_history([wire(1, timestamp=100, msg_source=6)], "123", "900", "sample")
    assert app.state.browsing.review_counts("900", role)["messages"] == 0
    draft, = svc.list()["drafts"]
    assert draft["text"] == "draft" and not draft["reply_eligible"]
