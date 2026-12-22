"""Tests for Messages Center aggregation, 2D routing, video_coin, follow_drafts, and HTTP/Chat boundaries."""

from __future__ import annotations

import json
import time
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from tuber_studio.agent.chat.context import ChatContext
from tuber_studio.agent.chat.dispatcher.registry import CapabilityDispatcher
from tuber_studio.agent.chat.models import ChatIntent
from tuber_studio.app.factory import create_app
from tuber_studio.core.errors import PublishUncertain
from tuber_studio.infra.platforms.bilibili.account_stats import AccountStatusService
from tuber_studio.infra.platforms.bilibili.social_graph import SocialGraphStore
from tuber_studio.operations.control_specs import OperationsControlProvider
from tuber_studio.operations.inbox.activity_feed import (
    ActivityFeedCollector,
    ensure_activity_feed_schema,
    messages_center_view,
    resolve_activity_route,
)
from tuber_studio.operations.kernel.control import OperationsControl
from tuber_studio.operations.kernel.follow_drafts import (
    approve_follow_draft,
    create_follow_draft,
    reject_follow_draft,
)
from tuber_studio.operations.kernel.models import BrowsingPolicy
from tuber_studio.operations.kernel.quotas import BrowsingQuotas
from tuber_studio.operations.kernel.tools import OperationToolSession


def _prepare_owner(store):
    store.save_character(
        store.character()
        | {
            "name": "测试角色",
            "bilibili_owner": {"uid": "9001", "name": "测试号主"},
        }
    )
    return store


def test_resolve_activity_route_2d_matrix():
    assert resolve_activity_route("like_received", "stranger") == "archive_only"
    assert resolve_activity_route("like_received", "familiar_viewer") == "archive_only"
    assert resolve_activity_route("like_received", "mutual_or_following") == "pulse_only"
    assert resolve_activity_route("like_received", "trusted_circle") == "pulse_only"
    assert resolve_activity_route("like_received", "bound_owner") == "pulse_only"

    assert resolve_activity_route("new_follower", "stranger") == "archive_only"
    assert resolve_activity_route("new_follower", "familiar_viewer") == "pulse_only"
    assert resolve_activity_route("new_follower", "mutual_or_following") == "pulse_only"
    assert resolve_activity_route("new_follower", "trusted_circle") == "pulse_only"
    assert resolve_activity_route("new_follower", "bound_owner") == "pulse_only"

    assert resolve_activity_route("system_notice", "system") == "archive_only"
    assert resolve_activity_route("system_notice", "urgent") == "pulse_only"
    assert resolve_activity_route("work_milestone", "bound_owner") == "pulse_only"

    # follow_update requires BOTH follow_feed_enabled=True and activity_routing interact
    policy_disabled = {
        "follow_feed_enabled": False,
        "activity_routing": {"follow_update": {"trusted_circle": "interact"}},
    }
    assert resolve_activity_route("follow_update", "trusted_circle", policy_disabled) == "archive_only"

    policy_enabled = {
        "follow_feed_enabled": True,
        "activity_routing": {"follow_update": {"trusted_circle": "interact"}},
    }
    assert resolve_activity_route("follow_update", "trusted_circle", policy_enabled) == "interact"
    assert resolve_activity_route("follow_update", "stranger", policy_enabled) == "archive_only"


async def test_activity_collector_unread_probe_milestones_and_messages_center(store):
    _prepare_owner(store)
    social = SocialGraphStore(store)
    social.upsert_relations(
        "10001",
        [
            {"uid": "5001", "name": "互关好友", "mutual": True, "following": True},
            {"uid": "6001", "name": "特别关心", "special": True, "following": True},
        ],
    )

    stats_svc = AccountStatusService(store)
    stats_svc.record_snapshot(
        {
            "account_id": "10001",
            "captured_at": time.time(),
            "follower": 200,
            "following": 20,
            "unread": {"reply": 1, "at": 2, "like": 3, "sys_msg": 1, "up": 2},
            "recent_uploads": [{"bvid": "BV1xx411c7mD", "title": "测试作品", "view": 1500, "like": 120}],
        }
    )

    calls = {"like": 0, "system": 0}
    unread_state = {"reply": 0, "at": 0, "like": 1, "sys_msg": 1, "up": 0}

    class _AdapterStub:
        async def unread_counts(self):
            return {"account_id": "10001", **unread_state}

        async def notifications(self, kind, cursor=None):
            if kind == "like":
                calls["like"] += 1
                return {
                    "items": [
                        {
                            "event_id": "like_stranger_1",
                            "kind": "like",
                            "timestamp": 1700000100,
                            "counts": 1,
                            "users": [{"uid": "7777", "name": "路人甲"}],
                            "business_id": 1,
                            "resource_type": "video",
                            "title": "视频被赞",
                            "uri": "https://www.bilibili.com/video/BV1xx411c7mD",
                            "item_id": "i1",
                            "source_text": "点赞视频",
                        },
                        {
                            "event_id": "like_owner_1",
                            "kind": "like",
                            "timestamp": 1700000200,
                            "counts": 1,
                            "users": [{"uid": "9001", "name": "测试号主"}],
                            "business_id": 1,
                            "resource_type": "video",
                            "title": "号主来赞了",
                            "uri": "https://www.bilibili.com/video/BV1xx411c7mD",
                            "item_id": "i2",
                            "source_text": "点赞视频",
                        },
                    ]
                }
            if kind == "system":
                calls["system"] += 1
                return {
                    "items": [
                        {
                            "event_id": "sys_warn_1",
                            "kind": "system",
                            "timestamp": 1700000300,
                            "title": "社区违规限流警告",
                            "source_text": "检测到部分内容触及风控限制，请核查",
                            "uri": "",
                            "notify_type": 2,
                            "urgent": False,
                        }
                    ]
                }
            return {"items": []}

        async def followers(self, account, page=1, limit=20):
            return {
                "items": [
                    {"uid": "8888", "name": "新粉丝路人"},
                    {"uid": "5001", "name": "互关好友"},
                    {"uid": "6001", "name": "特别关心"},
                    {"uid": "4001", "name": "熟客观众"},
                ]
            }

    class _RelationshipsStub:
        @staticmethod
        def view(char_id, platform, uid, *, account_id=""):
            if str(uid) == "4001":
                return {"tier": "FAMILIAR"}
            return {"tier": "STRANGER"}

    pulses: list[dict] = []
    runtime_stub = SimpleNamespace(
        character=store.character(),
        account_stats=stats_svc,
        relationships=_RelationshipsStub(),
        llm=SimpleNamespace(call=lambda *a, **kw: pytest.fail("Activity collector must NOT call LLM")),
    )
    browsing_stub = SimpleNamespace(
        store=store,
        operations=SimpleNamespace(autonomous_window_open=lambda: True),
        adapter=_AdapterStub(),
        account="10001",
        runtime=runtime_stub,
        social_graph=social,
        effective=lambda: {
            "like_feed_enabled": True,
            "system_notice_enabled": True,
            "follower_feed_enabled": True,
            "follow_feed_enabled": False,
            "work_milestone_enabled": True,
            "trusted_uids": [],
        },
        policy=lambda: {
            "like_feed_enabled": True,
            "system_notice_enabled": True,
            "follower_feed_enabled": True,
            "follow_feed_enabled": False,
            "work_milestone_enabled": True,
            "trusted_uids": [],
        },
    )

    collector = ActivityFeedCollector(browsing_stub, on_pulse_event=pulses.append)
    res1 = await collector.sync_once()
    assert res1["synced"] is True
    assert calls == {"like": 1, "system": 1}
    # Owner like + moderation system notice + mutual new follower + view milestone + like milestone = 5 pulses
    assert res1["pulses"] >= 4
    assert any(p["kind"] == "system_notice" and p["urgent"] is True for p in pulses)
    assert any(p["kind"] == "like_received" and p["actor_tier"] == "bound_owner" for p in pulses)
    assert any(p["kind"] == "new_follower" and p["actor_tier"] == "mutual_or_following" for p in pulses)
    assert any(p["kind"] == "new_follower" and p["actor_tier"] == "trusted_circle" for p in pulses)
    assert any(p["kind"] == "new_follower" and p["actor_tier"] == "familiar_viewer" for p in pulses)
    assert any(p["kind"] == "work_milestone" and p["actor_tier"] == "bound_owner" for p in pulses)
    # Stranger like & stranger follower must be archive_only (not pulsed)
    assert not any(p["actor_tier"] == "stranger" for p in pulses)

    # 2nd sync with unread=0 skips redundant like/system endpoint reads AND keeps milestone idempotent
    unread_state["like"] = 0
    unread_state["sys_msg"] = 0
    res2 = await collector.sync_once()
    assert calls == {"like": 1, "system": 1}
    assert res2["pulses"] == 0

    # Insert an unsupported @mention into browsing_events + secret DM into dm_inbox/dm_drafts
    with store.db:
        store.db.execute(
            "CREATE TABLE IF NOT EXISTS browsing_events("
            "id TEXT PRIMARY KEY,account_id TEXT,kind TEXT,source_key TEXT,timestamp REAL,"
            "status TEXT,payload TEXT,error TEXT,created_at REAL)"
        )
        store.db.execute(
            "INSERT INTO browsing_events VALUES(?,?,?,?,?,?,?,?,?)",
            (
                "mention_99",
                "10001",
                "mention",
                "99",
                1700000400.0,
                "unsupported",
                json.dumps(
                    {
                        "event_id": "mention_99",
                        "kind": "mention",
                        "sender_uid": "9001",
                        "sender_name": "测试号主",
                        "resource_type": "unsupported",
                        "business_id": 99,
                        "title": "专栏@通知",
                        "uri": "https://www.bilibili.com/read/cv99",
                        "source_text": "非视频动态的艾特也要显示",
                        "reply_supported": False,
                        "timestamp": 1700000400,
                    },
                    ensure_ascii=False,
                ),
                "unsupported",
                1700000400.0,
            ),
        )
        store.db.execute(
            "CREATE TABLE IF NOT EXISTS dm_inbox("
            "id INTEGER PRIMARY KEY,platform TEXT,account_id TEXT,message_id TEXT,"
            "platform_user_id TEXT,display_name TEXT,content TEXT,sent_at REAL,character_id TEXT,received_at REAL,source_kind TEXT)"
        )
        store.db.execute(
            "INSERT INTO dm_inbox VALUES(1,'bilibili','10001','m1','5001','好友','绝密私信正文不应该泄漏',1700000500,?,1700000500,'user')",
            (runtime_stub.character["id"],),
        )
        store.db.execute(
            "INSERT INTO dm_inbox VALUES(2,'bilibili','10001','m2','5002','好友','另一角色的来信',1700000501,'another',1700000501,'user')"
        )

        store.db.execute(
            "INSERT INTO dm_inbox VALUES(3,'bilibili','10001','notice','5003','','通知正文',1700000501,?,1700000501,'system')",
            (runtime_stub.character["id"],),
        )
        store.db.execute(
            "INSERT INTO dm_inbox VALUES(4,'bilibili','10002','elsewhere','5004','','另一账号',1700000501,?,1700000501,'user')",
            (runtime_stub.character["id"],),
        )

    center = messages_center_view(browsing_stub, kind="all")
    assert center["dm_count"] == 1
    assert {i["source_kind"]: i["messages"] for i in center["inbound_counts"]} == {"user": 1, "system": 1}
    assert "通知正文" not in json.dumps(center, ensure_ascii=False)
    assert center["private_href"] == "#messages"
    serialized = json.dumps(center, ensure_ascii=False)
    assert "绝密私信正文不应该泄漏" not in serialized
    assert any(item["id"] == "event:mention_99" and item["reply_supported"] is False for item in center["items"])

    mentions_only = messages_center_view(browsing_stub, kind="mention")
    assert mentions_only["total"] == 1
    assert mentions_only["items"][0]["uri"] == "https://www.bilibili.com/read/cv99"

    owner_tier = messages_center_view(browsing_stub, kind="all", tier="bound_owner")
    assert len(owner_tier["items"]) >= 2
    assert all(item["actor_tier"] == "bound_owner" for item in owner_tier["items"])


async def test_operation_tool_session_account_coin_and_follow_drafts(store):
    _prepare_owner(store)
    ops = OperationsControl(store)
    ops.configure({"enabled": True}, account_id="10001", character=store.character())
    quotas = BrowsingQuotas(store)
    stats_svc = AccountStatusService(store)
    stats_svc.record_snapshot({"account_id": "10001", "captured_at": time.time(), "follower": 333, "following": 10})

    coin_behavior = {"uncertain": False, "coined_after": False, "calls": 0}
    follow_behavior = {"uncertain": False, "calls": 0}

    class _Adapter:
        async def coin_video(self, target, *, multiply=1, select_like=0, before_send=None):
            if before_send:
                before_send()
            coin_behavior["calls"] += 1
            if coin_behavior["uncertain"]:
                raise PublishUncertain("投币超时待核对")
            return {"platform": "bilibili", "code": 0, "video_id": str(target), "multiply": multiply}

        async def video_coin_status(self, target):
            return {"platform": "bilibili", "video_id": str(target), "multiply": 1, "coined": coin_behavior["coined_after"]}

        async def follow_user(self, uid, *, before_send=None):
            if before_send:
                before_send()
            follow_behavior["calls"] += 1
            if follow_behavior["uncertain"]:
                raise PublishUncertain("关注超时待核对")
            return {"platform": "bilibili", "code": 0, "uid": str(uid), "action": "follow"}

    adapter = _Adapter()

    session_disabled = OperationToolSession(
        channel="video_browsing",
        character=store.character(),
        account_id="10001",
        store=store,
        video_engagement_enabled=True,
        account_stats=stats_svc,
        adapter=adapter,
        operations=ops,
        quotas=quotas,
        video_coin_enabled=False,
        follow_draft_enabled=False,
    )
    acc_res = await session_disabled.execute("get_account_status", {})
    assert acc_res["ok"] is True
    assert acc_res["follower"] == 333

    coin_blocked = await session_disabled.execute("like_video", {"like": True, "favorite": False, "coin": True, "reason": "nice"})
    assert coin_blocked["ok"] is False
    assert coin_blocked["reason"] == "video_coin_disabled"

    follow_blocked = await session_disabled.execute("propose_follow", {"uid": "7001", "name": "作者", "reason": "好作品"})
    assert follow_blocked["ok"] is False
    assert follow_blocked["reason"] == "follow_draft_disabled"

    # Enabled coin with daily_coin_limit=1 & write lock & PublishUncertain reconciliation
    session_coin = OperationToolSession(
        channel="video_browsing",
        character=store.character(),
        account_id="10001",
        store=store,
        material={"metadata": {"bvid": "BV1xx411c7mD"}},
        resource="BV1xx411c7mD",
        video_engagement_enabled=True,
        adapter=adapter,
        operations=ops,
        quotas=quotas,
        video_coin_enabled=True,
        video_coin_auto_publish=True,
        daily_coin_limit=1,
        follow_draft_enabled=True,
    )
    coin_behavior["uncertain"] = True
    coin_behavior["coined_after"] = True
    reconciled_coin = await session_coin.execute(
        "like_video", {"like": True, "favorite": False, "coin": True, "coin_count": 1, "reason": "精品"}
    )
    assert reconciled_coin["ok"] is True
    assert reconciled_coin["coin_receipt"]["coined"] is True
    assert coin_behavior["calls"] == 1

    # Limit of 1 reached -> second coin blocked cleanly
    coin_cap = await session_coin.execute(
        "like_video", {"like": True, "favorite": False, "coin": True, "coin_count": 1, "reason": "再投"}
    )
    assert coin_cap["ok"] is False
    assert coin_cap["reason"] == "daily_coin_limit_reached"

    # Propose follow writes pending_review draft, never triggers follow_user
    draft_res = await session_coin.execute(
        "propose_follow", {"uid": "7001", "name": "优质UP", "reason": "内容契合"}
    )
    assert draft_res["ok"] is True
    assert draft_res["draft"]["status"] == "pending_review"
    assert follow_behavior["calls"] == 0

    # Approve follow draft executes follow_user once
    approved = await approve_follow_draft(
        store, draft_res["draft"]["id"], account_id="10001", adapter=adapter, operations=ops
    )
    assert approved["status"] == "published"
    assert follow_behavior["calls"] == 1

    # Second draft rejected cleanly
    d2 = create_follow_draft(store, account_id="10001", target_uid="7002", target_name="UP2", reason="试看")
    rejected = reject_follow_draft(store, d2["id"], account_id="10001", reason="暂不关注")
    assert rejected["status"] == "rejected"


def test_http_routes_and_chat_account_status_isolation(settings):
    app = create_app(settings)
    with TestClient(app) as client:
        runtime = app.state.runtime
        store = app.state.store
        runtime.account.verified_account_id = "10001"
        runtime.account_stats.record_snapshot(
            {
                "account_id": "10001",
                "captured_at": time.time(),
                "follower": 888,
                "following": 30,
                "archive_views": 12000,
                "total_likes": 4500,
                "unread": {"reply": 1, "at": 0, "like": 2, "sys_msg": 0, "up": 3},
            }
        )
        assert client.post("/api/v1/system/auth/login", json={"token": settings.admin_token}).status_code == 200

        r_stats = client.get("/api/v1/account/stats?refresh=false")
        assert r_stats.status_code == 200
        assert r_stats.json()["follower"] == 888

        r_center = client.get("/api/v1/operations/messages-center")
        assert r_center.status_code == 200
        assert r_center.json()["private_href"] == "#messages"

        d = create_follow_draft(store, account_id="10001", target_uid="9901", target_name="测试UP", reason="推荐关注")
        r_list = client.get("/api/v1/operations/follow-drafts")
        assert r_list.status_code == 200
        assert len(r_list.json()["items"]) == 1

        r_rej = client.post(
            f"/api/v1/operations/follow-drafts/{d['id']}/reject",
            json={"reason": "不需要"},
        )
        assert r_rej.status_code == 200
        assert r_rej.json()["draft"]["status"] == "rejected"

        # Control plane policy validation: 0 means unlimited for daily_coin_limit, no follow_auto_publish exists
        provider = OperationsControlProvider()
        specs = {s.target: s for s in provider.specs()}
        assert "browsing.video_coin_auto_publish" in specs
        assert specs["browsing.video_coin_auto_publish"].risk_tier == "T2"
        assert specs["browsing.video_coin_auto_publish"].settings_href == "#automation"
        assert "browsing.follow_auto_publish" not in specs
        assert "browsing.daily_coin_limit" in specs
        assert BrowsingPolicy(daily_coin_limit=0).daily_coin_limit == 0


async def test_chat_account_status_isolated_from_assistant_history(settings):
    app = create_app(settings)
    with TestClient(app):
        runtime = app.state.runtime
        runtime.account = SimpleNamespace(
            verified_account_id="10001",
            status=lambda: {"state": "logged_in", "profile": {"uid": "10001", "name": "测试号"}},
        )
        runtime.account_stats.record_snapshot(
            {"account_id": "10001", "captured_at": time.time(), "follower": 999, "following": 12}
        )

        ctx = ChatContext(runtime, runtime.store, app.state.browsing, app.state.dynamics)
        dispatcher = CapabilityDispatcher(ctx, generation_slot=lambda: None, model_caller=lambda *a, **kw: None)
        char = runtime.store.character()
        intent = ChatIntent(action="account_status")
        res = await dispatcher.execute(
            intent,
            char,
            "req_acct_1",
            SimpleNamespace(message="看看账号粉丝数据", video_selection=None, continuation=None, attachments=()),
            {},
            {},
            None,
            [],
        )
        assert "999" in res["reply_text"]
        assert res["card"]["type"] == "account_status"
        assert res["card"]["data"]["follower"] == 999
        assert "assistant_read_scope" not in res
        assert "assistant_context" not in res
        assert not res.get("private")

        with runtime.store.db:
            runtime.store.db.execute(
                "INSERT INTO operator_chat_turns VALUES(?,?,?,?,?,?)",
                (
                    "req_acct_1",
                    char["id"],
                    char["version"],
                    "看看账号粉丝数据",
                    json.dumps(res | {"account_id": "10001"}, ensure_ascii=False),
                    time.time(),
                ),
            )
        assert ctx.assistant_history(char, "10001") == []


async def test_messages_center_and_sync_work_when_ops_off_and_browsing_adapter_closed(store):
    _prepare_owner(store)
    social = SocialGraphStore(store)
    stats_svc = AccountStatusService(store)
    stats_svc.record_snapshot(
        {
            "account_id": "10001",
            "captured_at": time.time(),
            "follower": 400,
            "following": 10,
            "unread": {"reply": 1, "at": 1, "like": 1, "sys_msg": 0, "up": 0},
        }
    )

    closed_adapter = SimpleNamespace(client=SimpleNamespace(is_closed=True))

    class _OpenAccountAdapter:
        client = SimpleNamespace(is_closed=False)

        async def unread_counts(self):
            return {"account_id": "10001", "reply": 0, "at": 0, "like": 1, "sys_msg": 0, "up": 0}

        async def notifications(self, kind, cursor=None):
            if kind == "like":
                return {
                    "items": [
                        {
                            "event_id": "like_ops_off_1",
                            "kind": "like",
                            "timestamp": 1700000100,
                            "counts": 1,
                            "users": [{"uid": "9001", "name": "测试号主"}],
                            "business_id": 1,
                            "resource_type": "video",
                            "title": "ops关闭时的赞",
                            "uri": "https://www.bilibili.com/video/BV1xx411c7mD",
                            "item_id": "i_off_1",
                            "source_text": "点赞视频",
                        }
                    ]
                }
            return {"items": []}

    open_adapter = _OpenAccountAdapter()
    bilibili_account = SimpleNamespace(
        adapter=open_adapter,
        verified_account_id="10001",
        credentials={"uid": "10001", "sessdata": "s2", "csrf": "c2"},
        display_account_id=lambda: "10001",
        status=lambda: {"state": "logged_in", "profile": {"uid": "10001"}},
    )

    with store.db:
        store.db.execute(
            "CREATE TABLE IF NOT EXISTS browsing_events("
            "id TEXT PRIMARY KEY,account_id TEXT,kind TEXT,source_key TEXT,timestamp REAL,"
            "status TEXT,payload TEXT,error TEXT,created_at REAL)"
        )
        store.db.execute(
            "INSERT INTO browsing_events VALUES(?,?,?,?,?,?,?,?,?)",
            (
                "mention_off_1",
                "10001",
                "mention",
                "off_1",
                1700000200.0,
                "received",
                json.dumps(
                    {
                        "event_id": "mention_off_1",
                        "kind": "mention",
                        "sender_uid": "9001",
                        "sender_name": "测试号主",
                        "resource_type": "video",
                        "bvid": "BV1xx411c7mD",
                        "title": "ops关闭时的@提醒",
                        "uri": "https://www.bilibili.com/video/BV1xx411c7mD",
                        "source_text": "@一下看看",
                        "timestamp": 1700000200,
                    },
                    ensure_ascii=False,
                ),
                None,
                1700000200.0,
            ),
        )
        store.db.execute(
            "CREATE TABLE IF NOT EXISTS dm_inbox("
            "id INTEGER PRIMARY KEY,platform TEXT,account_id TEXT,message_id TEXT,"
            "platform_user_id TEXT,display_name TEXT,content TEXT,sent_at REAL,character_id TEXT,received_at REAL,source_kind TEXT)"
        )
        store.db.execute(
            "INSERT INTO dm_inbox VALUES(1,'bilibili','10001','dm_off_1','5001','好友','私信内容不外泄',1700000300,?,1700000300,'user')",
            (store.character()["id"],),
        )

    runtime_stub = SimpleNamespace(
        character=store.character(),
        account_stats=stats_svc,
        relationships=None,
        account=bilibili_account,
    )
    browsing_stub = SimpleNamespace(
        store=store,
        operations=SimpleNamespace(autonomous_window_open=lambda: True),
        adapter=closed_adapter,
        account="",
        bilibili_account=bilibili_account,
        runtime=runtime_stub,
        social_graph=social,
        effective=lambda: {
            "like_feed_enabled": True,
            "system_notice_enabled": False,
            "follower_feed_enabled": False,
            "follow_feed_enabled": False,
            "work_milestone_enabled": False,
            "trusted_uids": [],
        },
        policy=lambda: {
            "like_feed_enabled": True,
            "system_notice_enabled": False,
            "follower_feed_enabled": False,
            "follow_feed_enabled": False,
            "work_milestone_enabled": False,
            "trusted_uids": [],
        },
    )

    collector = ActivityFeedCollector(browsing_stub)
    sync_res = await collector.sync_once()
    assert sync_res["synced"] is True
    assert sync_res["inserted"] == 1
    assert browsing_stub.adapter is open_adapter

    center = messages_center_view(browsing_stub, kind="all")
    assert center["account_id"] == "10001"
    assert center["dm_count"] == 1
    assert center["total"] == 2
    ids = {item["id"] for item in center["items"]}
    assert "event:mention_off_1" in ids
    assert any(item["source_table"] == "bilibili_activity_feed" and item["kind"] == "like_received" for item in center["items"])


def test_http_routes_use_open_account_adapter_when_browsing_adapter_closed(settings):
    app = create_app(settings)
    with TestClient(app) as client:
        runtime = app.state.runtime
        store = app.state.store
        browsing = app.state.browsing
        runtime.account.verified_account_id = "10001"
        assert client.post("/api/v1/system/auth/login", json={"token": settings.admin_token}).status_code == 200

        browsing.adapter = SimpleNamespace(
            client=SimpleNamespace(is_closed=True),
            follow_user=lambda *a, **kw: pytest.fail("closed browsing.adapter must not be called"),
        )
        follow_calls: list[str] = []

        async def open_follow_user(uid, *, before_send=None):
            if before_send is not None:
                before_send()
            follow_calls.append(str(uid))
            return {"platform": "bilibili", "code": 0, "uid": str(uid), "action": "follow"}

        runtime.account.adapter = SimpleNamespace(
            client=SimpleNamespace(is_closed=False),
            follow_user=open_follow_user,
        )
        draft = create_follow_draft(store, account_id="10001", target_uid="9902", target_name="测试UP", reason="值得关注")
        r_app = client.post(f"/api/v1/operations/follow-drafts/{draft['id']}/approve")
        assert r_app.status_code == 200
        assert r_app.json()["draft"]["status"] == "published"
        assert follow_calls == ["9902"]


def test_messages_center_kind_follower_and_follow_feed_aliases(store):
    _prepare_owner(store)
    ensure_activity_feed_schema(store)
    now = time.time()
    for kind, source_key, title in (
        ("new_follower", "f-1", "新粉丝关注"),
        ("follow_update", "u-1", "关注动态更新"),
    ):
        store.execute(
            "INSERT INTO bilibili_activity_feed("
            "account_id,kind,source_key,actor_uid,actor_name,actor_tier,route,title,summary,occurred_at,created_at"
            ") VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            ("10001", kind, source_key, "20001", "观众甲", "stranger", "archive_only", title, title, now, now),
        )
    browsing = SimpleNamespace(
        store=store,
        account="10001",
        runtime=SimpleNamespace(character=store.character(), relationships=None),
        social_graph=None,
    )
    follower_res = messages_center_view(browsing, kind="follower")
    assert follower_res["total"] == 1
    assert follower_res["items"][0]["kind"] == "new_follower"

    feed_res = messages_center_view(browsing, kind="follow_feed")
    assert feed_res["total"] == 1
    assert feed_res["items"][0]["kind"] == "follow_update"

