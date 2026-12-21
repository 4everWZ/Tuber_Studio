"""Acceptance tests for Heartbeat v2: SQLite dedup, edge-triggered signals, unread cap, quiet hours, and policy API."""

from __future__ import annotations

import asyncio
from datetime import datetime
from zoneinfo import ZoneInfo

import httpx
import pytest

from tests.support.operations_helpers import BV, ControlledPlatform
from tuber_studio.agent.heartbeat import HeartbeatService, is_in_quiet_hours
from tuber_studio.app import create_app
from tuber_studio.core.store import dump
from tuber_studio.operations.facade import heartbeat_pulse_snapshot


def _active_app(settings):
    """Exercise pulse policy independently from the daily admission tests."""
    app = create_app(settings, adapter=ControlledPlatform())
    runtime = app.state.runtime
    runtime.store.set("browsing_policy", {"autonomous_window": {"enabled": False}})
    runtime.operations.configure({"enabled": True}, account_id="100", character=runtime.character)
    return app


def _ts_taipei(year: int, month: int, day: int, hour: int, minute: int) -> float:
    return datetime(year, month, day, hour, minute, tzinfo=ZoneInfo("Asia/Taipei")).timestamp()


def _make_snapshot(
    *,
    account_id: str = "",
    control_state: str = "running",
    account_error: str | None = None,
    disc_error: str | None = None,
    read_cooldown_until: float | None = None,
    inbox_state: str = "running",
    inbox_pending: int = 0,
    dm_pending: int = 0,
    dm_pending_ids: list[str] | None = None,
    dm_latest_created_at: float = 0.0,
    dyn_pending: int = 0,
    dyn_pending_ids: list[str] | None = None,
    dyn_latest_created_at: float = 0.0,
    dyn_uncertain: int = 0,
    writes_uncertain: int = 0,
    hot_topics: list[dict] | None = None,
) -> dict:
    return {
        "account_id": account_id,
        "control_state": control_state,
        "account_error": account_error,
        "credentials_configured": True,
        "discovery": {
            "state": "running",
            "enabled": True,
            "error": disc_error,
            "read_cooldown_until": read_cooldown_until,
        },
        "inbox": {
            "state": inbox_state,
            "enabled": True,
            "pending_events": inbox_pending,
            "dm_enabled": True,
            "dm_error": None,
            "dm_pending": dm_pending,
            "dm_pending_ids": dm_pending_ids or [],
            "dm_latest_created_at": dm_latest_created_at,
        },
        "dynamics": {
            "enabled": True,
            "auto_publish": False,
            "pending_review": dyn_pending,
            "pending_ids": dyn_pending_ids or [],
            "pending_latest_created_at": dyn_latest_created_at,
            "uncertain": dyn_uncertain,
            "error": None,
        },
        "writes": {
            "uncertain_count": writes_uncertain,
            "uncertain_ids": [],
        },
        "hot_topics": hot_topics or [],
    }


def test_heartbeat_v2_restart_persistent_7d_dedup_and_zero_duplicate_research(settings):
    async def scenario():
        clock_now = [_ts_taipei(2026, 11, 25, 14, 0)]
        app = _active_app(settings)
        runtime = app.state.runtime
        store = runtime.store

        search_calls: list[str] = []

        async def fake_search(query: str):
            search_calls.append(query)
            return ["https://docs.example.com/topic"]

        async def fake_fetch(url: str):
            return {"url": url, "title": "本地 AI 吐槽实测", "excerpt": "关于本地 Jetson 视频吐槽的公开实测资料。"}

        async def choose_share(messages, character):
            return "本地跑模型的实测，竟然有专门的文档。"

        hot = [{"bvid": BV, "title": "本地 Jetson 视频吐槽实测", "tags": ["Jetson"], "popular": True}]
        snap = _make_snapshot(hot_topics=hot)

        hb1 = HeartbeatService(
            runtime,
            store,
            clock=lambda: clock_now[0],
            brief_generator=choose_share,
            web_search_fn=fake_search,
            web_fetch_fn=fake_fetch,
        )
        hb1.configure({"quiet_hours_start": "", "quiet_hours_end": "", "max_unreplied_pulses": 0})
        res1 = await hb1.tick(snapshot=snap)
        assert res1["pulse"] is not None
        assert len(search_calls) == 1
        assert "心跳巡检" not in res1["pulse"]["brief"]
        assert "刚完成一轮巡检" not in res1["pulse"]["brief"]

        # Simulate process restart with a fresh HeartbeatService on the same SQLite store.
        clock_now[0] += 4 * 3600.0
        hb2 = HeartbeatService(
            runtime,
            store,
            clock=lambda: clock_now[0],
            brief_generator=choose_share,
            web_search_fn=fake_search,
            web_fetch_fn=fake_fetch,
        )
        res2 = await hb2.tick(snapshot=snap)
        assert res2["pulse"] is None
        assert res2["emitted"] == 0
        assert len(search_calls) == 1, "persisted 7d dedup must skip web_search_fn across restarts"
        assert any(item["reason"] == "persisted_dedup" for item in res2["suppressed"])
        assert any(s["reason"] == "persisted_dedup" for s in hb2.status()["recent_suppressions"])

        # After 7 days (604800s), the same topic becomes eligible again.
        clock_now[0] += 604800.0 + 10.0
        res3 = await hb2.tick(snapshot=snap)
        assert res3["pulse"] is not None
        assert len(search_calls) == 2

    asyncio.run(scenario())


def test_heartbeat_v2_edge_triggered_drafts_snapshot_metadata_and_fault_recurrence(settings):
    async def scenario():
        clock_now = [_ts_taipei(2026, 11, 25, 14, 0)]
        app = _active_app(settings)
        runtime = app.state.runtime
        store = runtime.store
        browsing = runtime.browsing
        char_id = store.character()["id"]

        # Seed real rows in dm_drafts, dynamic_posts, and account_writes (view operation_write_attempts).
        with store.db:
            store.db.execute(
                "INSERT INTO dm_drafts(id,platform,platform_user_id,display_name,source_kind,source_id,"
                "character_id,character_version,status,text,created_at,updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (101, "bilibili", "u1", "观众A", "dm", 1, char_id, 1, "pending_review", "你好", 1000.0, 1000.0),
            )
            store.db.execute(
                "INSERT INTO dm_drafts(id,platform,platform_user_id,source_kind,source_id,"
                "character_id,character_version,status,text,created_at,updated_at) "
                "VALUES(102,'bilibili','u2','message',900,?,1,'pending_review','',3000,3000)",
                (char_id,),
            )
            store.db.execute(
                "INSERT INTO dynamic_posts(id,decision_id,character_id,character_version,content,status,created_at,updated_at) "
                "VALUES(?,?,?,?,?,?,?,?)",
                (201, 1, char_id, 1, "一条动态草稿", "pending_review", 2000.0, 2000.0),
            )
            store.db.execute(
                "INSERT INTO account_writes(token,account_id,character_id,character_version,intent,channel,"
                "recipient,automatic,epoch,status,started_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                ("tok_uncertain_1", "", char_id, 1, "intent_1", "comments", "BV1xx", 1, 1, "uncertain", 3000.0),
            )

            store.db.execute("UPDATE dm_drafts SET account_id='100' WHERE id IN (101,102)")
            store.db.execute("UPDATE dynamic_posts SET account_id='100' WHERE id=201")
            store.db.execute("UPDATE account_writes SET account_id='100' WHERE token='tok_uncertain_1'")

        real_snap = heartbeat_pulse_snapshot(browsing, store=store)
        assert real_snap["inbox"]["dm_pending_ids"] == ["101"]
        assert real_snap["inbox"]["dm_latest_created_at"] == 1000.0
        assert real_snap["dynamics"]["pending_ids"] == ["201"]
        assert real_snap["dynamics"]["pending_latest_created_at"] == 2000.0
        assert real_snap["writes"]["uncertain_ids"] == ["tok_uncertain_1"]
        assert "account_error" in real_snap and "credentials_configured" in real_snap

        hb = HeartbeatService(runtime, store, clock=lambda: clock_now[0])
        hb.configure({
            "pulse_cooldown_seconds": 0.0,
            "max_pulses_per_day": 0,
            "max_unreplied_pulses": 0,
            "quiet_hours_start": "",
            "quiet_hours_end": "",
        })

        # Tick 1: initial pending draft + uncertain write emit.
        snap1 = _make_snapshot(
            dyn_pending=1,
            dyn_pending_ids=["201"],
            dyn_latest_created_at=2000.0,
            dm_pending=1,
            dm_pending_ids=["101"],
            dm_latest_created_at=1000.0,
        )
        res1 = await hb.tick(snapshot=snap1)
        assert res1["pulse"] is not None
        assert "心跳巡检" not in res1["pulse"]["brief"]
        assert hb.status()["pending_summary"]["dynamics_pending_review"] == 1
        assert hb.status()["pending_summary"]["dm_pending"] == 1

        # Tick 2: unchanged stock suppresses with no_state_delta, never spamming chat.
        clock_now[0] += 600.0
        res2 = await hb.tick(snapshot=snap1)
        assert res2["pulse"] is None
        assert any(s["reason"] == "no_state_delta" for s in res2["suppressed"])

        # Tick 3: new dynamic draft arrives -> edge triggers!
        clock_now[0] += 600.0
        snap3 = _make_snapshot(
            dyn_pending=2,
            dyn_pending_ids=["201", "202"],
            dyn_latest_created_at=2500.0,
            dm_pending=1,
            dm_pending_ids=["101"],
            dm_latest_created_at=1000.0,
        )
        res3 = await hb.tick(snapshot=snap3)
        assert res3["pulse"] is not None

        # Tick 4: drafts cleared -> state saved cleanly with no pulse, badges drop to 0.
        clock_now[0] += 600.0
        snap4 = _make_snapshot()
        res4 = await hb.tick(snapshot=snap4)
        assert res4["pulse"] is None
        assert hb.status()["pending_summary"]["dynamics_pending_review"] == 0

        # Tick 5: urgent fault edge-triggers, stays silent while active, clears on recovery, fires again on recurrence.
        clock_now[0] += 60.0
        fault_snap = _make_snapshot(inbox_state="frozen")
        r_fault1 = await hb.tick(snapshot=fault_snap)
        assert r_fault1["pulse"] is not None and r_fault1["pulse"]["severity"] == "urgent"
        r_fault_repeat = await hb.tick(snapshot=fault_snap)
        assert r_fault_repeat["pulse"] is None
        await hb.tick(snapshot=_make_snapshot())  # recover
        r_fault_recur = await hb.tick(snapshot=fault_snap)
        assert r_fault_recur["pulse"] is not None and r_fault_recur["pulse"]["severity"] == "urgent"

    asyncio.run(scenario())


def test_heartbeat_v2_unread_cap_urgent_bypass_and_owner_reply_reset(settings):
    async def scenario():
        clock_now = [_ts_taipei(2026, 11, 25, 15, 0)]
        app = _active_app(settings)
        runtime = app.state.runtime
        store = runtime.store
        char = store.character()

        # Ensure operator_chat_turns table exists (chat transport creates it on chat setup).
        with store.db:
            store.db.execute(
                "CREATE TABLE IF NOT EXISTS operator_chat_turns ("
                "request_id TEXT PRIMARY KEY, character_id TEXT NOT NULL, character_version INTEGER NOT NULL, "
                "message TEXT NOT NULL, result TEXT NOT NULL, created_at REAL NOT NULL)"
            )

        search_calls: list[str] = []

        async def fake_search(query: str):
            search_calls.append(query)
            return ["https://docs.example.com/ok"]

        async def fake_fetch(url: str):
            return {"url": url, "title": "测试热点资料", "excerpt": "一条公开热点资料摘要。"}

        hb = HeartbeatService(
            runtime,
            store,
            clock=lambda: clock_now[0],
            web_search_fn=fake_search,
            web_fetch_fn=fake_fetch,
        )
        hb.configure({
            "pulse_cooldown_seconds": 60.0,
            "max_pulses_per_day": 10,
            "max_unreplied_pulses": 1,
            "quiet_hours_start": "",
            "quiet_hours_end": "",
        })

        # Pulse 1 (non-urgent) brings unreplied_pulses to 1.
        r1 = await hb.tick(snapshot=_make_snapshot(dyn_pending=1, dyn_pending_ids=["d1"], dyn_latest_created_at=clock_now[0]))
        assert r1["pulse"] is not None
        assert hb.status()["unreplied_pulses"] == 1

        # Past cooldown, a hot_topic is blocked by unread_cap BEFORE research_topic (0 search calls, not deduped).
        clock_now[0] += 120.0
        hot_snap = _make_snapshot(
            dyn_pending=1,
            dyn_pending_ids=["d1"],
            dyn_latest_created_at=1000.0,
            hot_topics=[{"bvid": "BV1deferred", "title": "延期热点视频测试", "tags": ["测试"], "popular": True}],
        )
        r2 = await hb.tick(snapshot=hot_snap)
        assert r2["rate_limited"] == "unread_cap"
        assert r2["pulse"] is None
        assert len(search_calls) == 0

        # Urgent fault (account_error) penetrates unread_cap!
        clock_now[0] += 30.0
        r3 = await hb.tick(snapshot=_make_snapshot(account_error="401 登录过期"))
        assert r3["pulse"] is not None
        assert r3["pulse"]["severity"] == "urgent"

        # An assistant_only turn must NOT reset unreplied_pulses.
        clock_now[0] += 30.0
        with store.db:
            store.db.execute(
                "INSERT INTO operator_chat_turns VALUES(?,?,?,?,?,?)",
                ("assistant-turn-1", char["id"], 1, "", dump({"assistant_only": True}), clock_now[0]),
            )
        assert hb.status()["unreplied_pulses"] == 1

        # An owner reply (non-empty message, assistant_only=0) resets unreplied_pulses and unblocks deferred hot_topic.
        clock_now[0] += 30.0
        with store.db:
            store.db.execute(
                "INSERT INTO operator_chat_turns VALUES(?,?,?,?,?,?)",
                ("owner-turn-1", char["id"], 1, "收到，我看过了", dump({"assistant_only": False}), clock_now[0]),
            )
        assert hb.status()["unreplied_pulses"] == 0

        clock_now[0] += 120.0
        r4 = await hb.tick(snapshot=hot_snap)
        assert r4["pulse"] is not None
        assert len(search_calls) == 1

    asyncio.run(scenario())


def test_heartbeat_v2_quiet_hours_wraparound_urgent_bypass_and_empty_disable(settings):
    assert is_in_quiet_hours(_ts_taipei(2026, 11, 25, 23, 0), "Asia/Taipei", "23:00", "08:30") is True
    assert is_in_quiet_hours(_ts_taipei(2026, 11, 26, 2, 15), "Asia/Taipei", "23:00", "08:30") is True
    assert is_in_quiet_hours(_ts_taipei(2026, 11, 26, 8, 29), "Asia/Taipei", "23:00", "08:30") is True
    assert is_in_quiet_hours(_ts_taipei(2026, 11, 26, 8, 30), "Asia/Taipei", "23:00", "08:30") is False
    assert is_in_quiet_hours(_ts_taipei(2026, 11, 26, 10, 30), "Asia/Taipei", "09:00", "12:00") is True
    assert is_in_quiet_hours(_ts_taipei(2026, 11, 26, 2, 15), "Asia/Taipei", "", "08:30") is False

    async def scenario():
        clock_now = [_ts_taipei(2026, 11, 25, 23, 30)]
        app = _active_app(settings)
        runtime = app.state.runtime
        store = runtime.store

        search_calls: list[str] = []
        brief_calls: list[int] = []

        async def fake_search(query: str):
            search_calls.append(query)
            return ["https://docs.example.com/night"]

        async def fake_brief(messages, _char):
            brief_calls.append(len(messages))
            return "夜深了先简单跟你说个紧急情况。"

        hb = HeartbeatService(
            runtime,
            store,
            clock=lambda: clock_now[0],
            web_search_fn=fake_search,
            brief_generator=fake_brief,
        )
        assert hb.status()["in_quiet_hours"] is True

        # During 23:30 quiet hours, non-urgent hot_topic is blocked with zero search/LLM calls.
        hot_snap = _make_snapshot(
            hot_topics=[{"bvid": "BV1night", "title": "深夜热点视频", "tags": ["深夜"], "popular": True}]
        )
        r_night = await hb.tick(snapshot=hot_snap)
        assert r_night["rate_limited"] == "quiet_hours"
        assert r_night["pulse"] is None
        assert len(search_calls) == 0
        assert len(brief_calls) == 0

        # At 02:00 during quiet hours, urgent fault penetrates!
        clock_now[0] = _ts_taipei(2026, 11, 26, 2, 0)
        r_urgent = await hb.tick(snapshot=_make_snapshot(control_state="emergency"))
        assert r_urgent["pulse"] is not None
        assert r_urgent["pulse"]["severity"] == "urgent"
        assert len(brief_calls) == 1

        # Empty string disables quiet hours even at 02:15.
        hb.configure({"quiet_hours_start": "", "quiet_hours_end": ""})
        clock_now[0] = _ts_taipei(2026, 11, 26, 2, 15)
        assert hb.status()["in_quiet_hours"] is False
        r_open = await hb.tick(snapshot=hot_snap)
        assert r_open["pulse"] is not None
        assert len(search_calls) == 1

    asyncio.run(scenario())


def test_heartbeat_v2_zero_unlimited_and_http_policy_routes(settings):
    async def scenario():
        app = _active_app(settings)
        headers = {"Authorization": "Bearer " + settings.admin_token}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://127.0.0.1") as client:
            initial = (await client.get("/api/v1/system/heartbeat", headers=headers)).raise_for_status().json()
            policy = initial["policy"]
            assert policy["pulse_cooldown_seconds"] == 10800.0
            assert policy["max_pulses_per_day"] == 3
            assert policy["max_unreplied_pulses"] == 1
            assert policy["hot_topic_dedup_seconds"] == 604800.0
            assert policy["quiet_hours_start"] == "23:00"
            assert policy["quiet_hours_end"] == "08:30"
            assert {"in_quiet_hours", "unreplied_pulses", "pending_summary", "recent_suppressions"} <= set(
                initial["status"]
            )

            # Reject unknown field (422), invalid HH:MM (422), and empty patch (400).
            assert (await client.put("/api/v1/system/heartbeat", headers=headers, json={"unknown_key": 1})).status_code == 422
            assert (await client.put("/api/v1/system/heartbeat", headers=headers, json={"quiet_hours_start": "25:99"})).status_code == 422
            assert (await client.put("/api/v1/system/heartbeat", headers=headers, json={})).status_code == 400

            # Configure 0 = unlimited and disable quiet hours via HTTP PUT.
            updated = (
                (
                    await client.put(
                        "/api/v1/system/heartbeat",
                        headers=headers,
                        json={
                            "pulse_cooldown_seconds": 0,
                            "max_pulses_per_day": 0,
                            "max_unreplied_pulses": 0,
                            "quiet_hours_start": "",
                            "quiet_hours_end": "",
                        },
                    )
                )
                .raise_for_status()
                .json()
            )
            assert updated["policy"]["max_pulses_per_day"] == 0
            assert updated["policy"]["max_unreplied_pulses"] == 0
            assert updated["status"]["in_quiet_hours"] is False

            # Verify unlimited non-urgent emissions when both caps are 0.
            hb = app.state.runtime.heartbeat
            for idx in range(4):
                res = await hb.tick(
                    snapshot=_make_snapshot(
                        dyn_pending=idx + 1,
                        dyn_pending_ids=[f"dyn-{j}" for j in range(idx + 1)],
                        dyn_latest_created_at=1000.0 + idx,
                    )
                )
                assert res["pulse"] is not None
                assert res["rate_limited"] is None

    asyncio.run(scenario())


def test_heartbeat_v2_account_auth_fault_resolves_when_logged_in(settings):
    async def scenario():
        from tuber_studio.agent.chat.heartbeat_feed import record_heartbeat_pulse
        from tuber_studio.agent.heartbeat.state import collect_urgent_faults

        clock_now = [_ts_taipei(2026, 11, 25, 16, 0)]
        app = _active_app(settings)
        runtime = app.state.runtime
        store = runtime.store
        char = store.character()

        with store.db:
            store.db.execute(
                "CREATE TABLE IF NOT EXISTS operator_chat_turns ("
                "request_id TEXT PRIMARY KEY, character_id TEXT NOT NULL, character_version INTEGER NOT NULL, "
                "message TEXT NOT NULL, result TEXT NOT NULL, created_at REAL NOT NULL)"
            )

        hb = HeartbeatService(runtime, store, clock=lambda: clock_now[0])
        hb.configure({
            "pulse_cooldown_seconds": 0.0,
            "max_pulses_per_day": 0,
            "max_unreplied_pulses": 0,
            "quiet_hours_start": "",
            "quiet_hours_end": "",
        })

        class _Ctx:
            def __init__(self) -> None:
                self.runtime = runtime

            @staticmethod
            def account() -> str:
                return ""

        # Tick 1: account auth fails -> urgent fault persisted to heartbeat state + chat feed
        r_bad = await hb.tick(snapshot=_make_snapshot(account_error="401 登录过期"))
        assert r_bad["pulse"] is not None
        assert r_bad["pulse"]["dedup_key"] == "health:account:auth"
        pulse_id = r_bad["pulse"]["id"]
        record_heartbeat_pulse(store, _Ctx(), r_bad["pulse"])

        state_bad = hb.state_store.load_state(char["id"], "")
        assert "fault:account:auth" in state_bad["active_faults"]

        # Healthy snapshot with logged_in=True and account_error=None suppresses stale sub-channel 401s
        healthy_snap = _make_snapshot(account_id="123456", account_error=None, disc_error="401 登录过期") | {
            "logged_in": True,
        }
        assert "fault:account:auth" not in collect_urgent_faults(healthy_snap, clock_now[0] + 60.0)

        # Tick 2: healthy account resolves active_faults AND hides the stale auth pulse in operator_chat_turns
        clock_now[0] += 60.0
        r_ok = await hb.tick(snapshot=healthy_snap)
        assert r_ok["pulse"] is None
        state_ok = hb.state_store.load_state(char["id"], "123456")
        assert "fault:account:auth" not in state_ok["active_faults"]

        row = store.one("SELECT result FROM operator_chat_turns WHERE request_id=?", (pulse_id,))
        assert row is not None
        assert '"hidden": true' in row["result"].lower()

    asyncio.run(scenario())


class _FakeContactBridge:
    """Controllable D/F channel bridge for deterministic cross-channel owner contact tests."""

    def __init__(self, targets: dict[str, dict], *, preferred: str = "") -> None:
        self.targets = targets
        self.preferred = preferred
        self.sent: dict[str, list] = {}
        self.rechecks: list[str] = []
        self.next_outcome: dict[str, str] = {}
        self.recheck_outcome: dict[str, str] = {}

    def query_owner_targets(self, *, account_id: str, character_id: str, owner_id: str):
        from tuber_studio.agent.heartbeat.owner_contact import ContactChannelTarget

        del account_id, character_id, owner_id
        return [ContactChannelTarget.model_validate({"channel": ch} | cfg) for ch, cfg in self.targets.items()]

    def preferred_channel(self, *, account_id: str, character_id: str, owner_id: str) -> str | None:
        del account_id, character_id, owner_id
        return self.preferred or None

    async def dispatch_contact(self, request, target):
        from tuber_studio.agent.heartbeat.owner_contact import ContactDeliveryOutcome

        self.sent.setdefault(target.channel, []).append(request)
        status = self.next_outcome.get(target.channel, "delivered")
        return ContactDeliveryOutcome(
            status=status,  # type: ignore[arg-type]
            external_message_id=f"{target.channel}-msg-{len(self.sent[target.channel])}",
            provider_receipt=f"rcpt-{target.channel}-{len(self.sent[target.channel])}" if status in {"delivered", "verified"} else "",
            media_kind=request.required_media[0] if request.required_media else "text",
            reason="timeout" if status == "uncertain" else ("declined" if status == "declined" else ""),
        )

    async def recheck_receipt(self, receipt, target):
        from tuber_studio.agent.heartbeat.owner_contact import ContactDeliveryOutcome

        del target
        self.rechecks.append(receipt.external_message_id)
        status = self.recheck_outcome.get(receipt.channel, "verified")
        return ContactDeliveryOutcome(
            status=status,  # type: ignore[arg-type]
            external_message_id=receipt.external_message_id,
            provider_receipt=f"rechecked-{receipt.external_message_id}" if status in {"verified", "delivered"} else "",
            media_kind=receipt.media_kind,
        )


def test_owner_contact_cross_day_backoff_fresh_news_media_receipts_and_policy_api(settings):
    async def scenario():
        from tuber_studio.agent.control import ControlRegistry
        from tuber_studio.agent.heartbeat.owner_contact import (
            VerifiedOwnerUtterance,
            ingest_verified_owner_utterance,
            record_channel_delivery_receipt,
        )

        clock_now = [_ts_taipei(2026, 11, 25, 10, 0)]
        app = _active_app(settings)
        runtime = app.state.runtime
        store = runtime.store
        headers = {"Authorization": "Bearer " + settings.admin_token}

        # Verify new policy fields are declared in Control Plane and editable via HTTP /api/v1/system/heartbeat.
        registry = ControlRegistry()
        sys_snap = registry.provider("system").read_snapshot(runtime)
        assert sys_snap["system.heartbeat.proactive_contact_enabled"] is True
        assert sys_snap["system.heartbeat.daily_share_fresh_max_attempts"] == 1
        assert sys_snap["system.heartbeat.commitment_max_reminders"] == 3

        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://127.0.0.1") as client:
            upd = (
                await client.put(
                    "/api/v1/system/heartbeat",
                    headers=headers,
                    json={
                        "quiet_hours_start": "",
                        "quiet_hours_end": "",
                        "pulse_cooldown_seconds": 60,
                        "max_pulses_per_day": 0,
                        "max_unreplied_pulses": 1,
                        "daily_share_backoff_base_seconds": 3600,
                        "daily_share_fresh_max_attempts": 1,
                        "commitment_max_reminders": 0,
                    },
                )
            ).raise_for_status().json()
            assert upd["policy"]["daily_share_backoff_base_seconds"] == 3600.0
            assert upd["policy"]["commitment_max_reminders"] == 0

        bridge = _FakeContactBridge({"chat": {"platform": "chat", "owner_binding": "chat_admin", "available": True}})
        hb1 = HeartbeatService(runtime, store, clock=lambda: clock_now[0])
        runtime.heartbeat = hb1
        runtime.owner_contact = hb1.owner_contact
        hb1.owner_contact.register_channel_bridge(bridge)

        # Day 1 10:00: ordinary daily share (experience) succeeds.
        r1 = await hb1.owner_contact.send_daily_share(
            share_source="experience", reason="分享见闻", summary="刚看完一个很有意思的视频", dedup_key="ds-1",
        )
        assert r1["ok"] is True
        req1 = r1["request"]
        assert req1.accepted_at is not None and req1.delivered_at is not None
        assert req1.owner_replied_at is None and req1.completed_at is None

        # Attach separate meme + voice receipts to the SAME contact occasion without duplicating requests.
        rc_meme = record_channel_delivery_receipt(
            runtime, req1.id, channel="chat", media_kind="meme", status="delivered", external_message_id="m-1", now=clock_now[0],
        )
        rc_voice = record_channel_delivery_receipt(
            runtime, req1.id, channel="chat", media_kind="voice", status="accepted", external_message_id="v-1", now=clock_now[0],
        )
        receipts = hb1.owner_contact.contact_store.list_receipts(request_id=req1.id)
        assert [r.media_kind for r in receipts] == ["text", "meme", "voice"]
        assert rc_meme.delivered_at is not None and rc_voice.accepted_at is not None and rc_voice.delivered_at is None
        assert len(hb1.owner_contact.contact_store.list_requests(kind="daily_share")) == 1

        # Cross-day + restart: Day 2 10:00 -> unreplied count MUST NOT reset at midnight!
        clock_now[0] = _ts_taipei(2026, 11, 26, 10, 0)
        hb2 = HeartbeatService(runtime, store, clock=lambda: clock_now[0])
        runtime.heartbeat = hb2
        runtime.owner_contact = hb2.owner_contact
        hb2.owner_contact.register_channel_bridge(bridge)
        st_day2 = hb2.owner_contact.state()
        assert st_day2.unreplied_daily_shares == 1 and st_day2.daily_willingness == 0.5

        # Ordinary emotion/missing_owner share is blocked by unreplied cap across days.
        r2_blocked = await hb2.owner_contact.send_daily_share(
            share_source="missing_owner", reason="想念号主", summary="好久没聊啦", dedup_key="ds-2",
        )
        assert r2_blocked["ok"] is False and r2_blocked["gated"] == "unreplied_cap"

        # Fresh news gets its 1 finite breakthrough attempt after backoff.
        r2_fresh = await hb2.owner_contact.send_daily_share(
            share_source="fresh_news", reason="新鲜事", summary="刚刚出了个大新闻", dedup_key="ds-fresh-1",
        )
        assert r2_fresh["ok"] is True
        assert hb2.owner_contact.state().unreplied_daily_shares == 2
        assert hb2.owner_contact.state().fresh_share_attempts_since_reply == 1

        # Second fresh news (even 2 days later) is exhausted until owner replies!
        clock_now[0] = _ts_taipei(2026, 11, 28, 10, 0)
        r3_fresh = await hb2.owner_contact.send_daily_share(
            share_source="fresh_news", reason="又一个新鲜事", summary="另一个新闻", dedup_key="ds-fresh-2",
        )
        assert r3_fresh["ok"] is False and r3_fresh["gated"] == "fresh_share_exhausted"

        # Ordinary verified reply restores daily willingness & unblocks daily sharing.
        reply_res = ingest_verified_owner_utterance(
            runtime,
            VerifiedOwnerUtterance(
                utterance_id="chat-reply-1", channel="chat", session_id="conv-1",
                text="刚忙完回来啦", at=clock_now[0] + 60, owner_binding="chat_admin",
            ),
        )
        assert reply_res.accepted and reply_res.daily_willingness_restored
        assert hb2.owner_contact.state().unreplied_daily_shares == 0
        assert hb2.owner_contact.state().daily_willingness == 1.0
        reloaded_req1 = hb2.owner_contact.contact_store.get_request(req1.id)
        assert reloaded_req1 is not None and reloaded_req1.owner_replied_at == clock_now[0] + 60
        assert reloaded_req1.completed_at is None

        clock_now[0] += 180
        r4 = await hb2.owner_contact.send_daily_share(
            share_source="emotion", reason="开心分享", summary="看到你回来太好了", dedup_key="ds-4",
        )
        assert r4["ok"] is True

    asyncio.run(scenario())


def test_owner_contact_chat_commitment_qq_reminder_wechat_chat_other_dm_confirm_and_restart(settings):
    async def scenario():
        from tuber_studio.agent.heartbeat.owner_contact import (
            VerifiedOwnerUtterance,
            get_cross_channel_owner_summary,
            ingest_verified_owner_utterance,
        )

        clock_now = [_ts_taipei(2026, 11, 25, 10, 0)]
        app = _active_app(settings)
        runtime = app.state.runtime
        store = runtime.store
        chat = app.state.operator_chat

        bridge = _FakeContactBridge(
            {
                "chat": {"platform": "chat", "session_id": "chat-main", "owner_binding": "chat_admin", "available": True},
                "qq": {"platform": "qq", "session_id": "qq-dm-1", "owner_binding": "qq-bind-1", "authority_epoch": "ep-1", "available": True, "preferred": True},
                "wechat": {"platform": "wechat", "session_id": "wx-dm-1", "owner_binding": "wx-bind-1", "authority_epoch": "ep-wx", "available": True},
                "bili_dm": {"platform": "bilibili", "session_id": "bili-dm-1", "owner_binding": "bili-bind-1", "authority_epoch": "ep-bili", "available": True},
            },
            preferred="qq",
        )

        hb1 = HeartbeatService(runtime, store, clock=lambda: clock_now[0])
        runtime.heartbeat = hb1
        runtime.owner_contact = hb1.owner_contact
        hb1.configure({"quiet_hours_start": "", "quiet_hours_end": "", "commitment_followup_interval_seconds": 3600})
        hb1.owner_contact.register_channel_bridge(bridge)

        # 1. Chat creates commitment (due in 2 hours).
        comm = chat.register_commitment(
            title="提交周报",
            summary="下午整理并提交本周进度周报",
            due_at=clock_now[0] + 7200,
            expires_at=clock_now[0] + 48 * 3600,
            followup_interval_seconds=3600,
            max_reminders=5,
            origin_utterance_id="chat-turn-001",
            now=clock_now[0],
        )
        assert comm.origin_channel == "chat" and comm.status == "active"

        # Preferred proactive channel comes from bridge / social.policy (already set to "qq").

        # 2. Advance clock to due time -> Heartbeat sends reminder #1 ONLY via QQ.
        clock_now[0] += 7200
        tick1 = await hb1.tick(snapshot=_make_snapshot())
        assert len(tick1["owner_contact"]["dispatched"]) == 1
        assert len(bridge.sent.get("qq", [])) == 1
        assert len(bridge.sent.get("chat", [])) == 0
        assert len(bridge.sent.get("wechat", [])) == 0
        assert hb1.owner_contact.get_commitment(comm.id).reminder_count == 1

        # 3. Simulate restart (fresh HeartbeatService + OwnerContactService on same SQLite DB).
        clock_now[0] += 1800
        hb2 = HeartbeatService(runtime, store, clock=lambda: clock_now[0])
        runtime.heartbeat = hb2
        runtime.owner_contact = hb2.owner_contact
        hb2.owner_contact.register_channel_bridge(bridge)

        # Unverified or forwarded message on WeChat is rejected.
        bad = ingest_verified_owner_utterance(
            runtime,
            VerifiedOwnerUtterance(
                utterance_id="wx-fwd-1", channel="wechat", session_id="wx-dm-1",
                text="提交周报完成了", at=clock_now[0], owner_binding="wx-bind-1", forwarded=True,
            ),
        )
        assert not bad.accepted

        # 4. WeChat casual chat restores daily contact willingness, does NOT complete commitment!
        wx_chat = ingest_verified_owner_utterance(
            runtime,
            VerifiedOwnerUtterance(
                utterance_id="wx-casual-1", channel="wechat", session_id="wx-dm-1",
                text="中午吃的拉面挺好吃的", at=clock_now[0], owner_binding="wx-bind-1",
            ),
        )
        assert wx_chat.accepted and wx_chat.daily_willingness_restored
        assert wx_chat.confirmed_commitment_ids == []
        assert hb2.owner_contact.get_commitment(comm.id).status == "reminded"

        # 5. Next follow-up time arrives -> QQ sends reminder #2.
        clock_now[0] += 2400
        await hb2.tick(snapshot=_make_snapshot())
        assert len(bridge.sent.get("qq", [])) == 2
        assert len(bridge.sent.get("wechat", [])) == 0
        assert len(bridge.sent.get("bili_dm", [])) == 0
        assert hb2.owner_contact.get_commitment(comm.id).reminder_count == 2
        assert len(get_cross_channel_owner_summary(runtime)["commitments"]) == 1

        # 6. Confirmation on ANOTHER bound DM (bili_dm) explicitly naming the commitment completes it!
        clock_now[0] += 300
        confirm = ingest_verified_owner_utterance(
            runtime,
            VerifiedOwnerUtterance(
                utterance_id="bili-confirm-1", channel="bili_dm", session_id="bili-dm-1",
                text="提交周报已经完成了，不用提醒啦", at=clock_now[0], owner_binding="bili-bind-1",
            ),
        )
        assert confirm.accepted and confirm.confirmed_commitment_ids == [comm.id]
        done_comm = hb2.owner_contact.get_commitment(comm.id)
        assert done_comm.status == "completed"
        assert done_comm.confirmed_channel == "bili_dm"
        assert done_comm.confirmed_by_utterance_id == "bili-confirm-1"
        assert get_cross_channel_owner_summary(runtime)["commitments"] == []

        # 7. Advance clock past next follow-up -> 0 further sends across all channels.
        clock_now[0] += 7200
        await hb2.tick(snapshot=_make_snapshot())
        assert len(bridge.sent.get("qq", [])) == 2
        assert len(bridge.sent.get("wechat", [])) == 0
        assert len(bridge.sent.get("bili_dm", [])) == 0
        assert len(bridge.sent.get("chat", [])) == 0

    asyncio.run(scenario())


def test_recovery_holds_stale_indefinite_reminders_and_settles_original_receipts_only(settings):
    async def scenario():
        from tuber_studio.agent.heartbeat.owner_contact import VerifiedOwnerUtterance

        current = _ts_taipei(2026, 11, 25, 11, 0)
        app = _active_app(settings)
        runtime = app.state.runtime
        bridge = _FakeContactBridge({
            "qq": {"platform": "qq", "session_id": "qq-dm-1", "owner_binding": "qq-v1", "authority_epoch": "ep-1",
                   "available": True, "preferred": True},
        }, preferred="qq")
        hb = HeartbeatService(runtime, runtime.store, clock=lambda: current)
        runtime.heartbeat = hb
        contact = runtime.owner_contact = hb.owner_contact
        hb.configure({"quiet_hours_start": "", "quiet_hours_end": ""})
        contact.register_channel_bridge(bridge)
        stale = contact.create_commitment({"title": "一起看回放", "summary": "打开原回放", "due_at": current}, now=current)
        finite = contact.create_commitment({"title": "旧会议", "summary": "参加会议", "due_at": current,
                                             "expires_at": current + 3600}, now=current)
        delivered = contact.create_commitment({"title": "确认周报", "summary": "提交周报", "due_at": current}, now=current)
        uncertain = contact.create_commitment({"title": "看体检报告", "summary": "确认体检结果", "due_at": current}, now=current)
        contact.confirm_commitment(delivered.id, VerifiedOwnerUtterance(
            utterance_id="already-done", channel="qq", text="周报已完成", at=current,
        ))
        original = contact.plan_contact_request(
            kind="commitment_followup", reason="之前的提醒", summary="看体检报告", dedup_key="uncertain-old",
            related_commitment_id=uncertain.id, now=current,
        )
        bridge.next_outcome["qq"] = "uncertain"
        assert (await contact.dispatch_request(original.id, now=current)).status == "uncertain"
        current += 2 * 86400
        recovered = await contact.tick_owner_contacts(now=current)
        assert set(recovered["reassessment_needed"]) == {stale.id, uncertain.id}
        assert recovered["expired_commitments"] == [finite.id] and recovered["dispatched"] == []
        assert contact.get_commitment(delivered.id).status == "completed"
        assert contact.get_commitment(stale.id).status == "paused"
        checked = contact.get_commitment(uncertain.id)
        assert checked.status == "paused" and checked.reminder_count == 1
        assert contact.contact_store.get_request(original.id).status == "delivered"
        assert len(bridge.sent["qq"]) == 1 and len(bridge.rechecks) == 1
        old_world = runtime.world_state.owner_context(runtime.character, stale.account_id)
        assert "需要重新确定的旧约定：一起看回放" in old_world.text_context()
        assert "旧约定：旧会议" not in old_world.text_context() and "旧约定：确认周报" not in old_world.text_context()
        runtime.validate_memory_delivery(old_world.audit)

        # Only an explicit verified reschedule reopens the stale commitment.
        snoozed = contact.record_verified_owner_utterance(VerifiedOwnerUtterance(
            utterance_id="reschedule", channel="qq", session_id="qq-dm-1", owner_binding="qq-v1",
            text="重新约一小时后看回放", at=current, confirmation_action="snooze",
            referenced_commitment_ids=[stale.id], snooze_until=current + 3600,
        ))
        assert snoozed.snoozed_commitment_ids == [stale.id]
        assert not contact.get_commitment(stale.id).metadata.get("followup_reassessment")
        with pytest.raises(ValueError, match="约定已重新安排"):
            runtime.validate_memory_delivery(old_world.audit)
        bridge.next_outcome["qq"] = "delivered"
        current += 3600
        assert len((await contact.tick_owner_contacts(now=current))["dispatched"]) == 1
        assert len(bridge.sent["qq"]) == 2
        await runtime.close()
        runtime.store.close()

    asyncio.run(scenario())


def test_owner_contact_parallel_commitments_rebind_declined_uncertain_and_presend_cancel(settings):
    async def scenario():
        from tuber_studio.agent.heartbeat.owner_contact import (
            VerifiedOwnerUtterance,
            ingest_verified_owner_utterance,
            record_channel_declined,
        )

        clock_now = [_ts_taipei(2026, 11, 25, 11, 0)]
        app = _active_app(settings)
        runtime = app.state.runtime
        store = runtime.store

        bridge = _FakeContactBridge(
            {
                "chat": {"platform": "chat", "session_id": "chat-main", "owner_binding": "chat_admin", "available": True},
                "qq": {"platform": "qq", "session_id": "qq-dm-1", "owner_binding": "qq-v1", "authority_epoch": "ep-1", "available": True, "preferred": True},
            },
            preferred="qq",
        )
        hb = HeartbeatService(runtime, store, clock=lambda: clock_now[0])
        runtime.heartbeat = hb
        runtime.owner_contact = hb.owner_contact
        hb.configure({"quiet_hours_start": "", "quiet_hours_end": ""})
        hb.owner_contact.register_channel_bridge(bridge)

        # 1. Two parallel commitments: ambiguous confirmation must NOT guess completion.
        c_a = hb.owner_contact.create_commitment(
            {"title": "交周报", "summary": "提交周报", "due_at": clock_now[0], "followup_interval_seconds": 3600},
            now=clock_now[0],
        )
        c_b = hb.owner_contact.create_commitment(
            {"title": "看体检报告", "summary": "确认体检报告结果", "due_at": clock_now[0], "followup_interval_seconds": 3600},
            now=clock_now[0],
        )
        amb = ingest_verified_owner_utterance(
            runtime,
            VerifiedOwnerUtterance(
                utterance_id="u-amb", channel="qq", session_id="qq-dm-1",
                text="搞定了", at=clock_now[0] + 10, owner_binding="qq-v1",
            ),
        )
        assert amb.confirmed_commitment_ids == []
        assert set(amb.ambiguous_commitment_ids) == {c_a.id, c_b.id}
        assert hb.owner_contact.get_commitment(c_a.id).status == "active"
        assert hb.owner_contact.get_commitment(c_b.id).status == "active"

        # Explicitly confirming c_a closes ONLY c_a; c_b stays active.
        only_a = ingest_verified_owner_utterance(
            runtime,
            VerifiedOwnerUtterance(
                utterance_id="u-only-a", channel="qq", session_id="qq-dm-1",
                text="交周报完成了", at=clock_now[0] + 20, owner_binding="qq-v1",
            ),
        )
        assert only_a.confirmed_commitment_ids == [c_a.id]
        assert hb.owner_contact.get_commitment(c_a.id).status == "completed"
        assert hb.owner_contact.get_commitment(c_b.id).status == "active"

        # 2. Pre-send cancellation: plan request then cancel before dispatch -> 0 sends!
        req_cancel = hb.owner_contact.plan_contact_request(
            kind="commitment_followup", reason="临时取消测试", summary="提醒看体检报告",
            dedup_key="cancel-test-1", related_commitment_id=c_b.id, now=clock_now[0] + 30,
        )
        hb.owner_contact.cancel_request(req_cancel.id, reason="号主临时取消", now=clock_now[0] + 35)
        res_cancel = await hb.owner_contact.dispatch_request(req_cancel.id, now=clock_now[0] + 40)
        assert res_cancel.status == "cancelled"
        assert len(bridge.sent.get("qq", [])) == 0

        # 3. Rebind between plan and dispatch -> pre-send check cancels stale request with 0 sends!
        req_rebind = hb.owner_contact.plan_contact_request(
            kind="commitment_followup", reason="换绑前规划", summary="提醒看体检报告",
            dedup_key="rebind-test-1", related_commitment_id=c_b.id, now=clock_now[0] + 50,
        )
        bridge.targets["qq"]["owner_binding"] = "qq-v2"
        res_rebind = await hb.owner_contact.dispatch_request(req_rebind.id, now=clock_now[0] + 60)
        assert res_rebind.status == "cancelled" and "换绑" in (res_rebind.unavailable_reason or "")
        assert len(bridge.sent.get("qq", [])) == 0

        # 4. Uncertain receipt -> next tick MUST recheck original receipt first, NEVER duplicate-send!
        bridge.next_outcome["qq"] = "uncertain"
        bridge.recheck_outcome["qq"] = "uncertain"
        clock_now[0] += 100
        await hb.tick(snapshot=_make_snapshot())
        assert len(bridge.sent.get("qq", [])) == 1
        assert hb.owner_contact.get_commitment(c_b.id).reminder_count == 0
        assert hb.owner_contact.status_summary()["uncertain_requests"] == 1

        # Next tick while recheck still uncertain: calls recheck, does NOT send a 2nd message!
        clock_now[0] += 60
        await hb.tick(snapshot=_make_snapshot())
        assert len(bridge.rechecks) == 1
        assert len(bridge.sent.get("qq", [])) == 1

        # Next tick when recheck verifies delivery: settles to delivered, advances reminder_count to 1, still 1 send!
        bridge.recheck_outcome["qq"] = "verified"
        clock_now[0] += 60
        tick_rechecked = await hb.tick(snapshot=_make_snapshot())
        assert len(tick_rechecked["owner_contact"]["rechecked"]) == 1
        assert len(bridge.sent.get("qq", [])) == 1
        assert hb.owner_contact.get_commitment(c_b.id).reminder_count == 1
        assert hb.owner_contact.status_summary()["uncertain_requests"] == 0

        # 5. Declined channel -> blocks preferred QQ without leaking to Chat, persists across restart.
        record_channel_declined(runtime, "qq", reason="号主拒接QQ提醒", now=clock_now[0])
        hb_restarted = HeartbeatService(runtime, store, clock=lambda: clock_now[0] + 4000)
        runtime.heartbeat = hb_restarted
        runtime.owner_contact = hb_restarted.owner_contact
        hb_restarted.owner_contact.register_channel_bridge(bridge)
        clock_now[0] += 4000
        bridge.next_outcome["qq"] = "delivered"
        tick_decl = await hb_restarted.tick(snapshot=_make_snapshot())
        assert any(item["status"] == "declined" for item in tick_decl["owner_contact"]["dispatched"])
        assert len(bridge.sent.get("qq", [])) == 1
        assert len(bridge.sent.get("chat", [])) == 0

    asyncio.run(scenario())


def test_production_heartbeat_daily_share_routes_through_owner_contact_no_double_send_and_silence(settings):
    async def scenario():
        from tuber_studio.agent.heartbeat.owner_contact import (
            VerifiedOwnerUtterance,
            ingest_verified_owner_utterance,
        )

        clock_now = [_ts_taipei(2026, 11, 25, 10, 0)]
        app = _active_app(settings)
        runtime = app.state.runtime
        store = runtime.store

        search_calls: list[str] = []
        chat_pulses: list[dict] = []
        brief_reply = ["刚刷到一个挺有意思的视频，顺手跟你说一声。"]

        async def fake_search(query: str):
            search_calls.append(query)
            return ["https://docs.example.com/topic"]

        async def fake_fetch(url: str):
            return {"url": url, "title": "测试视频话题", "excerpt": "关于测试视频话题的公开资料。"}

        async def fake_brief(_messages, _char):
            return brief_reply[0]

        bridge = _FakeContactBridge(
            {
                "chat": {"platform": "chat", "session_id": "chat-main", "owner_binding": "chat_admin", "available": True},
                "qq": {"platform": "qq", "session_id": "qq-dm-1", "owner_binding": "qq-b1", "authority_epoch": "ep-1", "available": True, "preferred": True},
            },
            preferred="qq",
        )
        hb = HeartbeatService(
            runtime,
            store,
            clock=lambda: clock_now[0],
            web_search_fn=fake_search,
            web_fetch_fn=fake_fetch,
            brief_generator=fake_brief,
            on_pulse=lambda p: chat_pulses.append(p),
        )
        runtime.heartbeat = hb
        runtime.owner_contact = hb.owner_contact
        hb.configure({
            "quiet_hours_start": "",
            "quiet_hours_end": "",
            "pulse_cooldown_seconds": 60.0,
            "max_pulses_per_day": 5,
            "max_unreplied_pulses": 1,
            "daily_share_backoff_base_seconds": 3600.0,
            "daily_share_fresh_max_attempts": 1,
            "proactive_contact_enabled": True,
        })
        hb.owner_contact.register_channel_bridge(bridge)
        bridge.preferred = "qq"

        # 1. Production tick with hot_topic routes ONLY to preferred QQ (0 Chat on_pulse -> zero double-send).
        snap1 = _make_snapshot(hot_topics=[{"bvid": "BV1prod1", "title": "测试视频话题一", "tags": ["测试"], "popular": False, "summary": "挺有趣的体验"}])
        r1 = await hb.tick(snapshot=snap1)
        assert len(bridge.sent.get("qq", [])) == 1
        assert len(chat_pulses) == 0 and r1["pulse"] is None
        assert hb.owner_contact.state().unreplied_daily_shares == 1
        assert hb.owner_contact.state().daily_willingness == 0.5

        # 2. Day 2 (+24h): popular hot_topic uses the 1 finite fresh_news slot on QQ.
        clock_now[0] = _ts_taipei(2026, 11, 26, 10, 0)
        snap2 = _make_snapshot(hot_topics=[{"bvid": "BV1prod2", "title": "测试视频话题二", "tags": ["测试"], "popular": True}])
        await hb.tick(snapshot=snap2)
        assert len(bridge.sent.get("qq", [])) == 2
        assert len(chat_pulses) == 0
        assert hb.owner_contact.state().fresh_share_attempts_since_reply == 1

        # 3. Day 3 (+48h): fresh_news quota exhausted -> gated BEFORE web search (0 search, 0 sends).
        clock_now[0] = _ts_taipei(2026, 11, 28, 10, 0)
        searches_before = len(search_calls)
        snap3 = _make_snapshot(hot_topics=[{"bvid": "BV1prod3", "title": "测试视频话题三", "tags": ["测试"], "popular": True}])
        r3 = await hb.tick(snapshot=snap3)
        assert r3["rate_limited"] == "fresh_share_exhausted"
        assert len(search_calls) == searches_before
        assert len(bridge.sent.get("qq", [])) == 2 and len(chat_pulses) == 0

        # 4. Owner replies -> willingness restored, then model explicitly chooses silence ("静默") -> 0 sends!
        ingest_verified_owner_utterance(
            runtime,
            VerifiedOwnerUtterance(
                utterance_id="qq-reply-1", channel="qq", session_id="qq-dm-1",
                text="收到啦", at=clock_now[0] + 60, owner_binding="qq-b1",
            ),
        )
        clock_now[0] += 180
        brief_reply[0] = "静默"
        r_silent = await hb.tick(snapshot=snap3)
        assert r_silent["rate_limited"] == "model_silence"
        assert r_silent["pulse"] is None
        assert len(bridge.sent.get("qq", [])) == 2 and len(chat_pulses) == 0

        # 5. Switch preferred back to Chat (with default adapter) -> single Chat on_pulse, zero double-send.
        hb.owner_contact.register_channel_bridge(None)
        bridge.preferred = "chat"
        brief_reply[0] = "切回工坊聊聊这个新话题。"
        clock_now[0] += 180
        snap4 = _make_snapshot(hot_topics=[{"bvid": "BV1prod4", "title": "测试视频话题四", "tags": ["测试"], "popular": True}])
        r_chat = await hb.tick(snapshot=snap4)
        assert r_chat["pulse"] is not None
        assert len(chat_pulses) == 1

        # 6. Disabled (proactive_contact_enabled=False): preserves legacy direct Chat on_pulse even if preferred=qq.
        hb.owner_contact.register_channel_bridge(bridge)
        bridge.preferred = "qq"
        hb.configure({"proactive_contact_enabled": False, "max_unreplied_pulses": 0})
        clock_now[0] += 180
        snap5 = _make_snapshot(hot_topics=[{"bvid": "BV1prod5", "title": "测试视频话题五", "tags": ["测试"], "popular": True}])
        r_legacy = await hb.tick(snapshot=snap5)
        assert r_legacy["pulse"] is not None
        assert len(chat_pulses) == 2
        assert len(bridge.sent.get("qq", [])) == 2

    asyncio.run(scenario())


def test_real_chat_arrangement_triggers_commitment_bounded_followups_and_default_off(settings, monkeypatch):
    async def scenario():
        from datetime import date as date_cls
        from uuid import uuid4

        from tuber_studio.agent.chat.lookup import operator_facts
        from tuber_studio.agent.chat.lookup.personal_agent import Arrangement
        from tuber_studio.agent.chat.models import ChatIntent, ChatTurn

        now_dt = datetime(2026, 11, 25, 10, 0, tzinfo=ZoneInfo("Asia/Taipei"))
        clock_now = [now_dt.timestamp()]
        app = _active_app(settings)
        runtime = app.state.runtime
        store = runtime.store
        chat = app.state.operator_chat

        monkeypatch.setattr(operator_facts, "now", lambda _browsing: datetime.fromtimestamp(clock_now[0], ZoneInfo("Asia/Taipei")))

        bridge = _FakeContactBridge(
            {
                "chat": {"platform": "chat", "session_id": "chat-main", "owner_binding": "chat_admin", "available": True},
                "qq": {"platform": "qq", "session_id": "qq-dm-1", "owner_binding": "qq-b1", "authority_epoch": "ep-1", "available": True, "preferred": True},
            },
            preferred="qq",
        )
        hb = HeartbeatService(runtime, store, clock=lambda: clock_now[0])
        runtime.heartbeat = hb
        runtime.owner_contact = hb.owner_contact
        hb.owner_contact.register_channel_bridge(bridge)
        bridge.preferred = "qq"

        # 1. With proactive_contact_enabled=False, real Chat arrangement creates task ONLY (0 commitments).
        hb.configure({"proactive_contact_enabled": False, "quiet_hours_start": "", "quiet_hours_end": ""})
        turn_off = ChatTurn(
            request_id=uuid4(),
            message="明天 09:00 提醒我交周报",
            intent=ChatIntent(
                action="agent_task",
                arrangement=Arrangement(
                    kind="once",
                    quote="明天 09:00 提醒我交周报",
                    local_date=date_cls(2026, 11, 26),
                    local_time="09:00",
                ),
            ),
        )
        res_off = await chat.send(turn_off)
        assert "已预约" in res_off["reply_text"]
        assert "commitment_id" not in (res_off.get("card") or {}).get("data", {})
        assert hb.owner_contact.list_commitments() == []

        # 2. With proactive_contact_enabled=True, real Chat arrangement registers a sanitized, bounded commitment.
        hb.configure({
            "proactive_contact_enabled": True,
            "commitment_followup_interval_seconds": 3600.0,
            "commitment_max_reminders": 2,
            "contact_request_ttl_seconds": 24 * 3600.0,
        })
        turn_on = ChatTurn(
            request_id=uuid4(),
            message="明天 09:00 提醒我交周报 https://private.internal/secret?token=abc",
            intent=ChatIntent(
                action="agent_task",
                arrangement=Arrangement(
                    kind="once",
                    quote="明天 09:00 提醒我交周报",
                    local_date=date_cls(2026, 11, 26),
                    local_time="09:00",
                ),
            ),
        )
        res_on = await chat.send(turn_on)
        assert "已预约" in res_on["reply_text"]
        commitments = hb.owner_contact.list_commitments()
        assert len(commitments) == 1
        comm = commitments[0]
        assert comm.task_id == str(turn_on.request_id)
        assert comm.due_at == _ts_taipei(2026, 11, 26, 9, 0)
        assert comm.max_reminders == 2
        assert comm.expires_at == comm.due_at + 24 * 3600.0
        assert "private.internal" not in comm.summary and "token=abc" not in comm.summary

        # 3. Finite followups via Heartbeat on QQ: stops at max_reminders=2.
        clock_now[0] = _ts_taipei(2026, 11, 26, 9, 0)
        await hb.tick(snapshot=_make_snapshot())
        assert len(bridge.sent.get("qq", [])) == 1
        clock_now[0] += 3700.0
        await hb.tick(snapshot=_make_snapshot())
        assert len(bridge.sent.get("qq", [])) == 2
        clock_now[0] += 3700.0
        await hb.tick(snapshot=_make_snapshot())
        assert len(bridge.sent.get("qq", [])) == 2, "must stop after bounded max_reminders"

    asyncio.run(scenario())


async def test_discovery_share_is_public_origin_scoped_and_needs_private_decision(store):
    from tuber_studio.agent.heartbeat.proactive_routing import compose_owner_brief
    from tuber_studio.agent.heartbeat.state import HeartbeatStateStore, evaluate_snapshot

    history = HeartbeatStateStore(store)
    material = {"title": "灯光", "summary": "停顿一拍", "resource_id": "42", "scope": "public"}
    topics = [material | {"channel_id": name} for name in ("gallery", "lecture")]
    topics.append(material | {"scope": "private", "channel_id": "chat"})
    topics.append({"resource_id": "42", "channel_id": "unknown", "popular": True})
    scope = dict(character_id="role", account_id="actor", now=100.0, bypass_cooldown=False)

    def candidates():
        return evaluate_snapshot(history, _make_snapshot(hot_topics=topics), {}, **scope)["hot_events"]

    first, second = candidates()
    assert first.dedup_key != second.dedup_key
    assert first.title == "灯光" and first.summary == "停顿一拍" and not first.payload["url"]
    history.record_dedup("role", "actor", first.dedup_key, kind="hot_topic", ttl_seconds=60, now=100)
    assert [e.payload["channel_id"] for e in candidates()] == ["lecture"]
    seen = []

    async def choose(messages, char):
        seen.append(messages[-1]["content"])
        return "静默"

    assert not await compose_owner_brief(None, store.character(), [first], [], allow_silence=True, brief_generator=choose)
    assert "discovered" in seen[0] and "刚刷到" not in seen[0]
    assert not await compose_owner_brief(None, store.character(), [first], [], allow_silence=True)
