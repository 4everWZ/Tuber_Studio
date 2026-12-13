"""Tests for L1 Bilibili extended feeds, write primitives, and AccountStatusService."""

from __future__ import annotations

import time
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from tuber_studio.core.errors import PublishUncertain
from tuber_studio.infra.platforms.bilibili.account_stats import AccountStatusService
from tuber_studio.infra.platforms.bilibili.browsing import BrowsingAdapter


def _nav_payload(uid: int = 10001) -> dict:
    return {
        "code": 0,
        "data": {
            "mid": uid,
            "isLogin": True,
            "wbi_img": {
                "img_url": "https://i0.hdslb.com/bfs/wbi/7cd084941338484aae1ad9425b84077c.png",
                "sub_url": "https://i0.hdslb.com/bfs/wbi/4932caff0ff746eab6f01bf08b70ac45.png",
            },
        },
    }


async def _make_adapter(handler) -> BrowsingAdapter:
    adapter = BrowsingAdapter({"sessdata": "s", "csrf": "c", "uid": "10001"})
    await adapter.client.aclose()
    adapter.client = httpx.AsyncClient(base_url="https://api.bilibili.com", transport=httpx.MockTransport(handler))
    return adapter


async def test_unread_counts_and_notifications_like_system_mention():
    calls: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path))
        path = request.url.path
        if path == "/x/web-interface/nav":
            return httpx.Response(200, json=_nav_payload(10001))
        if path == "/x/msgfeed/unread":
            return httpx.Response(
                200,
                json={"code": 0, "data": {"reply": 2, "at": 1, "like": 3, "sys_msg": 4, "up": 5}},
            )
        if path == "/x/msgfeed/like":
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "latest": {
                            "items": [
                                {
                                    "id": 7001,
                                    "like_time": 1700000100,
                                    "counts": 2,
                                    "users": [
                                        {"mid": 201, "nickname": "观众甲"},
                                        {"mid": 202, "nickname": "观众乙"},
                                    ],
                                    "item": {
                                        "business_id": 1,
                                        "title": "测试视频标题",
                                        "uri": "https://www.bilibili.com/video/BV1xx411c7mD",
                                        "item_id": "item_7001",
                                        "desc": "视频点赞描述",
                                    },
                                }
                            ],
                            "cursor": {"is_end": True, "id": 7001, "time": 1700000100},
                        },
                        "total": {"items": [], "cursor": {"is_end": True}},
                    },
                },
            )
        if path == "/x/msgfeed/like_detail":
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "items": [
                            {"user": {"mid": 201, "nickname": "观众甲"}, "like_time": 1700000100},
                            {"user": {"mid": 202, "nickname": "观众乙"}, "like_time": 1700000090},
                        ],
                        "cursor": {"is_end": True},
                    },
                },
            )
        if path == "/x/msg/notify":
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": [
                        {
                            "id": 9001,
                            "title": "活动通知",
                            "content": "官方活动提醒",
                            "ctime": 1700000200,
                            "jump_uri": "https://www.bilibili.com/blackboard/x",
                            "type": 1,
                        }
                    ],
                },
            )
        if path == "/x/msgfeed/at":
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "items": [
                            {
                                "id": 8001,
                                "at_time": 1700000300,
                                "user": {"mid": 301, "nickname": "路人A"},
                                "item": {
                                    "business_id": 99,
                                    "subject_id": 0,
                                    "title": "专栏提及标题",
                                    "uri": "https://www.bilibili.com/read/cv12345",
                                    "source_content": "看看这篇专栏",
                                },
                            },
                            {
                                "id": 8002,
                                "at_time": 1700000310,
                                "user": {"mid": 302, "nickname": "路人B"},
                                "item": {
                                    "business_id": 1,
                                    "subject_id": 555666,
                                    "root_id": 777,
                                    "source_id": 888,
                                    "title": "视频@通知",
                                    "uri": "https://www.bilibili.com/video/BV1xx411c7mD",
                                    "source_content": "来听这段配音",
                                },
                            },
                        ],
                        "cursor": {"is_end": True, "id": 8002, "time": 1700000310},
                    },
                },
            )
        return httpx.Response(404)

    adapter = await _make_adapter(handler)
    try:
        unread = await adapter.unread_counts()
        assert unread == {"account_id": "10001", "reply": 2, "at": 1, "like": 3, "sys_msg": 4, "up": 5}

        likes = await adapter.notifications("like")
        assert len(likes["items"]) == 1
        assert likes["items"][0]["kind"] == "like"
        assert likes["items"][0]["item_id"] == "item_7001"
        assert likes["items"][0]["counts"] == 2
        assert [u["uid"] for u in likes["items"][0]["users"]] == ["201", "202"]

        detail = await adapter.like_detail("item_7001")
        assert [u["uid"] for u in detail["users"]] == ["201", "202"]

        sys_res = await adapter.notifications("system")
        assert len(sys_res["items"]) == 1
        assert sys_res["items"][0]["kind"] == "system"
        assert sys_res["items"][0]["title"] == "活动通知"
        # Strictly read-only: zero POST requests for notifications/system
        assert all(method == "GET" for method, _ in calls)

        mentions = await adapter.notifications("mention")
        assert len(mentions["items"]) == 2
        unsupported_m, video_m = mentions["items"]
        assert unsupported_m["resource_type"] == "unsupported"
        assert unsupported_m["business_id"] == 99
        assert unsupported_m["reply_supported"] is False
        assert unsupported_m["title"] == "专栏提及标题"
        assert unsupported_m["uri"] == "https://www.bilibili.com/read/cv12345"
        assert unsupported_m["source_text"] == "看看这篇专栏"
        assert video_m["reply_supported"] is True
    finally:
        await adapter.close()


async def test_follow_feed_and_discover_following():
    captured_params: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/x/web-interface/nav":
            return httpx.Response(200, json=_nav_payload(10001))
        if request.url.path == "/x/polymer/web-dynamic/v1/feed/all":
            captured_params.append(dict(request.url.params))
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "offset": "next_off_1",
                        "has_more": True,
                        "items": [
                            {
                                "id_str": "99001122",
                                "type": "DYNAMIC_TYPE_AV",
                                "modules": {
                                    "module_author": {"mid": 8801, "name": "关注UP主", "pub_ts": 1700001000},
                                    "module_dynamic": {
                                        "desc": {"text": "新视频上线"},
                                        "major": {
                                            "archive": {
                                                "bvid": "BV1xx411c7mD",
                                                "aid": "123456",
                                                "title": "关注流测试视频",
                                                "duration_text": "03:20",
                                                "jump_url": "//www.bilibili.com/video/BV1xx411c7mD",
                                                "type": 21,
                                            }
                                        },
                                    },
                                },
                            }
                        ],
                    },
                },
            )
        return httpx.Response(404)

    adapter = await _make_adapter(handler)
    try:
        feed = await adapter.follow_feed()
        assert feed["account_id"] == "10001"
        assert feed["offset"] == "next_off_1"
        assert feed["has_more"] is True
        assert feed["items"][0]["bvid"] == "BV1xx411c7mD"
        assert feed["items"][0]["duration"] == 200

        disc = await adapter.discover("following", limit=10)
        assert captured_params[-1]["type"] == "video"
        assert disc["source"] == "following"
        assert len(disc["items"]) == 1
        assert disc["items"][0]["bvid"] == "BV1xx411c7mD"
        assert disc["items"][0]["owner_uid"] == "8801"
    finally:
        await adapter.close()


async def test_account_stats_412_partial_and_snapshot_deltas_and_cache_only(store):
    upstat_412 = True
    fail_all = False

    def handler(request: httpx.Request) -> httpx.Response:
        if fail_all:
            return httpx.Response(412, text="Precondition Failed")
        path = request.url.path
        if path == "/x/web-interface/nav":
            return httpx.Response(200, json=_nav_payload(10001))
        if path == "/x/relation/stat":
            return httpx.Response(200, json={"code": 0, "data": {"follower": 520, "following": 45}})
        if path == "/x/space/upstat":
            if upstat_412:
                return httpx.Response(412, text="restricted")
            return httpx.Response(200, json={"code": 0, "data": {"archive": {"view": 6500}, "likes": 1200}})
        if path == "/x/msgfeed/unread":
            return httpx.Response(200, json={"code": 0, "data": {"reply": 1, "at": 2, "like": 3, "sys_msg": 0, "up": 4}})
        if path == "/x/space/wbi/arc/search":
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "list": {
                            "vlist": [
                                {"bvid": "BV1xx411c7mD", "aid": 111, "title": "代表作", "play": 1800, "comment": 12}
                            ]
                        }
                    },
                },
            )
        if path == "/x/web-interface/view":
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "bvid": "BV1xx411c7mD",
                        "title": "代表作",
                        "stat": {"view": 1800, "like": 90, "coin": 15, "favorite": 40, "share": 5, "reply": 12},
                    },
                },
            )
        return httpx.Response(404)

    adapter = await _make_adapter(handler)

    class _AccountStub:
        verified_account_id = "10001"
        credentials = {"sessdata": "s", "csrf": "c", "uid": "10001"}

        def __init__(self, adp):
            self.adapter = adp

        def status(self):
            return {"state": "logged_in", "profile": {"uid": "10001"}}

    svc = AccountStatusService(store, _AccountStub(adapter))
    try:
        # 1) Partial fallback on 412 upstat
        partial_stats = await adapter.account_stats("10001")
        assert partial_stats["partial"] is True
        assert partial_stats["follower"] == 520
        assert partial_stats["archive_views"] is None
        assert "upstat:restricted" in partial_stats["partial_reasons"]

        # 2) Seed 7d and 24h baseline snapshots and query live full stats
        now = time.time()
        svc.record_snapshot(
            {
                "account_id": "10001",
                "captured_at": now - 7 * 86400.0 - 10,
                "follower": 300,
                "following": 40,
                "archive_views": 3000,
                "total_likes": 600,
                "recent_uploads": [{"bvid": "BV1xx411c7mD", "title": "代表作", "view": 500, "like": 20}],
            }
        )
        svc.record_snapshot(
            {
                "account_id": "10001",
                "captured_at": now - 86400.0 - 10,
                "follower": 400,
                "following": 42,
                "archive_views": 5000,
                "total_likes": 900,
                "recent_uploads": [{"bvid": "BV1xx411c7mD", "title": "代表作", "view": 1000, "like": 50}],
            }
        )

        upstat_412 = False
        live = await svc.query("10001", force_refresh=True)
        assert live["available"] is True
        assert live["stale"] is False
        assert live["deltas"]["follower_24h"] == 120
        assert live["deltas"]["follower_7d"] == 220
        assert live["deltas"]["views_24h"] == 1500
        assert live["deltas"]["likes_24h"] == 300
        assert live["deltas"]["top_growing_work"]["bvid"] == "BV1xx411c7mD"
        assert live["deltas"]["top_growing_work"]["view_delta"] == 800

        # 3) cache_only must do zero network I/O (<1ms) even when live fails
        fail_all = True
        cached = await svc.query("10001", cache_only=True)
        assert cached["available"] is True
        assert cached["follower"] == 520
        assert cached["source"] == "cache"

        # 4) force_refresh failure falls back to snapshot with stale=True & stale_reason
        stale = await svc.query("10001", force_refresh=True)
        assert stale["available"] is True
        assert stale["stale"] is True
        assert stale["stale_reason"]
        assert stale["captured_at"] is not None
    finally:
        await adapter.close()


async def test_coin_and_follow_write_primitives_single_attempt():
    attempts = {"coin": 0, "follow": 0}
    mode = {"timeout_coin": False, "timeout_follow": False}

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/x/web-interface/view":
            return httpx.Response(200, json={"code": 0, "data": {"bvid": "BV1xx411c7mD", "aid": 12345}})
        if path == "/x/web-interface/archive/coins":
            return httpx.Response(200, json={"code": 0, "data": {"multiply": 1}})
        if path == "/x/web-interface/coin/add":
            attempts["coin"] += 1
            if mode["timeout_coin"]:
                raise httpx.ReadTimeout("timeout", request=request)
            return httpx.Response(200, json={"code": 0, "data": {"like": True}})
        if path == "/x/relation/modify":
            attempts["follow"] += 1
            if mode["timeout_follow"]:
                raise httpx.ReadTimeout("timeout", request=request)
            return httpx.Response(200, json={"code": 0})
        return httpx.Response(404)

    adapter = await _make_adapter(handler)
    try:
        status = await adapter.video_coin_status("BV1xx411c7mD")
        assert status["coined"] is True
        assert status["multiply"] == 1

        coin_res = await adapter.coin_video("BV1xx411c7mD", multiply=1, select_like=1)
        assert coin_res["action"] == "coin"
        assert coin_res["multiply"] == 1
        assert attempts["coin"] == 1

        mode["timeout_coin"] = True
        with pytest.raises(PublishUncertain):
            await adapter.coin_video("BV1xx411c7mD", multiply=1)
        # Single attempt only: zero silent retry
        assert attempts["coin"] == 2

        follow_res = await adapter.follow_user("999001")
        assert follow_res == {"platform": "bilibili", "code": 0, "uid": "999001", "action": "follow"}
        assert attempts["follow"] == 1

        mode["timeout_follow"] = True
        with pytest.raises(PublishUncertain):
            await adapter.follow_user("999002")
        assert attempts["follow"] == 2
    finally:
        await adapter.close()


async def test_account_status_service_skips_closed_or_stale_browsing_adapter_and_closes_temp(store, monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/x/web-interface/nav":
            return httpx.Response(200, json=_nav_payload(10001))
        if path == "/x/relation/stat":
            return httpx.Response(200, json={"code": 0, "data": {"follower": 777, "following": 11}})
        if path == "/x/space/upstat":
            return httpx.Response(200, json={"code": 0, "data": {"archive": {"view": 2000}, "likes": 300}})
        if path == "/x/msgfeed/unread":
            return httpx.Response(200, json={"code": 0, "data": {"reply": 0, "at": 0, "like": 0, "sys_msg": 0, "up": 0}})
        if path == "/x/space/wbi/arc/search":
            return httpx.Response(200, json={"code": 0, "data": {"list": {"vlist": []}}})
        return httpx.Response(404)

    closed_browsing_adapter = await _make_adapter(handler)
    await closed_browsing_adapter.close()
    assert closed_browsing_adapter.client.is_closed is True

    open_account_adapter = await _make_adapter(handler)
    open_account_adapter._sessdata = "new-sess"

    stale_open_browsing_adapter = await _make_adapter(handler)
    stale_open_browsing_adapter._sessdata = "old-sess"

    class _AccountStub:
        verified_account_id = "10001"
        credentials = {"sessdata": "new-sess", "csrf": "c", "uid": "10001"}

        def __init__(self, adp):
            self.adapter = adp

        def status(self):
            return {"state": "logged_in", "profile": {"uid": "10001"}}

    try:
        # 1) Closed browsing.adapter falls back to open account.adapter when ops is off (browsing.account == "")
        browsing_closed = SimpleNamespace(account="", adapter=closed_browsing_adapter)
        acct = _AccountStub(open_account_adapter)
        svc = AccountStatusService(store, acct, browsing_provider=lambda: browsing_closed)
        res1 = await svc.query("10001", force_refresh=True)
        assert res1["source"] == "live"
        assert res1["follower"] == 777

        # 2) Open browsing.adapter with stale _sessdata is skipped in favor of open account.adapter
        browsing_stale = SimpleNamespace(account="", adapter=stale_open_browsing_adapter)
        svc_stale = AccountStatusService(store, acct, browsing_provider=lambda: browsing_stale)
        assert svc_stale._resolve_adapter() is open_account_adapter

        # 3) Mock browsing.adapter without .client attribute is preserved
        class _NoClientAdapter:
            async def account_stats(self, uid=None):
                return {"account_id": "10001", "follower": 901, "following": 2}

        browsing_mock = SimpleNamespace(account="", adapter=_NoClientAdapter())
        svc_mock = AccountStatusService(store, acct, browsing_provider=lambda: browsing_mock)
        res_mock = await svc_mock.query("10001", force_refresh=True)
        assert res_mock["source"] == "live"
        assert res_mock["follower"] == 901

        # 4) Fallback temporary BrowsingAdapter constructed from credentials is closed in finally
        await open_account_adapter.close()
        created_temps: list[Any] = []

        class _TempAdapter:
            def __init__(self, creds):
                self.creds = creds
                self.closed = False
                created_temps.append(self)

            async def account_stats(self, uid=None):
                return {"account_id": "10001", "follower": 902, "following": 3}

            async def close(self):
                self.closed = True

        monkeypatch.setattr("tuber_studio.infra.platforms.bilibili.account_stats.BrowsingAdapter", _TempAdapter)
        svc_temp = AccountStatusService(store, acct, browsing_provider=lambda: browsing_closed)
        res_temp = await svc_temp.query("10001", force_refresh=True)
        assert res_temp["source"] == "live"
        assert res_temp["follower"] == 902
        assert len(created_temps) == 1
        assert created_temps[0].closed is True
    finally:
        await stale_open_browsing_adapter.close()
        await open_account_adapter.close()
