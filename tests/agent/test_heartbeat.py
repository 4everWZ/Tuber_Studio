"""Tests for M4 Heartbeat Liveness Stall Watchdog & Daily Operations Digest."""

from __future__ import annotations

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import httpx

from tests.support.operations_helpers import ControlledPlatform
from tuber_studio.agent.heartbeat import HeartbeatPolicy, HeartbeatService
from tuber_studio.agent.heartbeat.state import collect_urgent_faults
from tuber_studio.app import create_app


def _ts_taipei(year: int, month: int, day: int, hour: int, minute: int) -> float:
    return datetime(year, month, day, hour, minute, tzinfo=ZoneInfo("Asia/Taipei")).timestamp()


def _snapshot(
    *,
    account_id: str = "900",
    disc_enabled: bool = True,
    disc_state: str = "running",
    inbox_enabled: bool = True,
    inbox_state: str = "running",
    backlog: int = 0,
    last_progress_at: float = 0.0,
) -> dict:
    return {
        "account_id": account_id,
        "control_state": "running",
        "account_error": None,
        "credentials_configured": True,
        "discovery": {
            "state": disc_state,
            "enabled": disc_enabled,
            "error": None,
            "read_cooldown_until": None,
        },
        "inbox": {
            "state": inbox_state,
            "enabled": inbox_enabled,
            "pending_events": backlog,
            "dm_enabled": True,
            "dm_error": None,
            "dm_pending": 0,
            "dm_pending_ids": [],
            "dm_latest_created_at": 0.0,
        },
        "dynamics": {
            "enabled": True,
            "auto_publish": False,
            "pending_review": 0,
            "pending_ids": [],
            "pending_latest_created_at": 0.0,
            "uncertain": 0,
            "error": None,
        },
        "writes": {"uncertain_count": 0, "uncertain_ids": []},
        "liveness": {
            "last_progress_at": last_progress_at,
            "actionable_backlog": backlog,
        },
        "hot_topics": [],
    }


async def test_heartbeat_liveness_stall_watchdog_edge_triggers_and_recovers(settings):
    clock_now = [_ts_taipei(2026, 12, 14, 14, 0)]
    app = create_app(settings, adapter=ControlledPlatform())
    runtime = app.state.runtime
    runtime.store.set("browsing_policy", {"autonomous_window": {"enabled": False}})
    runtime.operations.configure({"enabled": True}, account_id="900", character=runtime.character)
    hb = HeartbeatService(runtime, runtime.store, clock=lambda: clock_now[0])
    hb.configure({
        "pulse_cooldown_seconds": 0.0,
        "max_pulses_per_day": 0,
        "max_unreplied_pulses": 0,
        "quiet_hours_start": "",
        "quiet_hours_end": "",
        "daily_digest_enabled": False,
        "liveness_stall_minutes": 30,
    })

    # Active + backlogged + elapsed > 30 min -> edge-triggers liveness_stall fault.
    stalled = _snapshot(backlog=3, last_progress_at=clock_now[0] - 40 * 60)
    r1 = await hb.tick(snapshot=stalled)
    assert r1["pulse"] is not None
    assert r1["pulse"]["kind"] == "liveness_stall"
    assert r1["pulse"]["severity"] == "urgent"
    char_id = runtime.store.character()["id"]
    assert "fault:liveness:stall" in hb.state_store.load_state(char_id, "900")["active_faults"]

    # Repeated stall tick stays suppressed until recovery.
    clock_now[0] += 60.0
    r2 = await hb.tick(snapshot=stalled)
    assert r2["pulse"] is None

    # Recovery (progress advances) clears fault from active_faults.
    clock_now[0] += 60.0
    recovered = _snapshot(backlog=3, last_progress_at=clock_now[0] - 120.0)
    r3 = await hb.tick(snapshot=recovered)
    assert r3["pulse"] is None
    assert "fault:liveness:stall" not in hb.state_store.load_state(char_id, "900")["active_faults"]

    # 0 disables liveness watchdog cleanly.
    assert collect_urgent_faults(stalled, clock_now[0], liveness_stall_minutes=0) == {}


async def test_heartbeat_daily_digest_aggregates_yesterday_and_stat_deltas_idempotently(settings):
    clock_now = [_ts_taipei(2026, 12, 14, 8, 50)]
    app = create_app(settings, adapter=ControlledPlatform())
    runtime = app.state.runtime
    store = runtime.store
    store.set("browsing_policy", {"autonomous_window": {"enabled": False}})
    runtime.operations.configure({"enabled": True}, account_id="900", character=runtime.character)
    char_id = store.character()["id"]

    # Seed yesterday (2026-12-13) deliveries + 24h account_stat_snapshots.
    y_noon = _ts_taipei(2026, 12, 13, 12, 0)
    y_baseline = y_noon
    today_snap = (datetime(2026, 12, 13, 12, 0, tzinfo=ZoneInfo("Asia/Taipei")) + timedelta(hours=20)).timestamp()
    with store.db:
        for idx, kind in enumerate(("reply_public", "top_level", "comment_like", "video_coin"), start=1):
            store.db.execute(
                "INSERT INTO browsing_intents(id,account_id,character_id,character_version,source_key,kind,"
                "status,text,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (f"bi-{idx}", "900", char_id, 1, f"sk-{idx}", kind, "published", f"body-{idx}", y_noon, y_noon + idx),
            )
        store.db.execute(
            "INSERT INTO dm_drafts(id,platform,platform_user_id,display_name,source_kind,source_id,"
            "character_id,character_version,status,text,created_at,updated_at,account_id) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (501, "bilibili", "u1", "A", "message", 1, char_id, 1, "published", "hi", y_noon, y_noon + 10, "900"),
        )
        store.db.execute(
            "INSERT INTO dynamic_posts(id,decision_id,character_id,character_version,content,status,"
            "created_at,updated_at,published_at,account_id) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (601, 1, char_id, 1, "新动态", "published", y_noon, y_noon + 20, y_noon + 20, "900"),
        )
        store.db.execute(
            "INSERT INTO account_stat_snapshots(account_id,captured_at,follower,following,archive_views,total_likes) "
            "VALUES(?,?,?,?,?,?)",
            ("900", y_baseline - 3600, 1000, 10, 5000, 200),
        )
        store.db.execute(
            "INSERT INTO account_stat_snapshots(account_id,captured_at,follower,following,archive_views,total_likes) "
            "VALUES(?,?,?,?,?,?)",
            ("900", today_snap, 1042, 10, 5400, 235),
        )

    surfaced = []
    hb = HeartbeatService(
        runtime,
        store,
        clock=lambda: clock_now[0],
        on_pulse=lambda pulse: surfaced.append(pulse),
    )
    hb.configure({
        "pulse_cooldown_seconds": 0.0,
        "max_pulses_per_day": 0,
        "max_unreplied_pulses": 0,
        "quiet_hours_start": "",
        "quiet_hours_end": "",
        "daily_digest_enabled": True,
        "daily_digest_time": "09:00",
    })

    # Before daily_digest_time (08:50 < 09:00): no digest emitted.
    r_early = await hb.tick(snapshot=_snapshot())
    assert r_early["pulse"] is None

    # At/after daily_digest_time (09:05 >= 09:00): emits once and surfaces to Chats.
    clock_now[0] = _ts_taipei(2026, 12, 14, 9, 5)
    r_digest = await hb.tick(snapshot=_snapshot())
    assert r_digest["pulse"] is not None
    assert r_digest["pulse"]["kind"] == "daily_digest"
    digest_payload = r_digest["pulse"]["payload"]["daily_digest"]
    assert digest_payload["delivered"] == {
        "replies": 2,
        "dms": 1,
        "dynamics": 1,
        "likes": 1,
        "coins": 1,
    }
    assert digest_payload["stats_delta"] == {
        "follower_delta": 42,
        "total_likes_delta": 35,
        "archive_views_delta": 400,
    }
    assert len(surfaced) == 1
    assert hb.state_store.is_dedup_active(char_id, "900", "daily_digest:900:2026-12-14", now=clock_now[0])

    # Subsequent tick same day must NOT emit a duplicate digest.
    clock_now[0] = _ts_taipei(2026, 12, 14, 12, 0)
    r_repeat = await hb.tick(snapshot=_snapshot())
    assert r_repeat["pulse"] is None
    assert len(surfaced) == 1


async def test_heartbeat_policy_http_routes_accept_m4_fields(settings):
    app = create_app(settings, adapter=ControlledPlatform())
    headers = {"Authorization": "Bearer " + settings.admin_token}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://127.0.0.1") as client:
        assert (await client.put("/api/v1/system/heartbeat", headers=headers, json={"daily_digest_time": "99:99"})).status_code == 422
        updated = (
            (
                await client.put(
                    "/api/v1/system/heartbeat",
                    headers=headers,
                    json={
                        "liveness_stall_minutes": 45,
                        "daily_digest_enabled": True,
                        "daily_digest_time": "08:45",
                    },
                )
            )
            .raise_for_status()
            .json()
        )
        assert updated["policy"]["liveness_stall_minutes"] == 45
        assert updated["policy"]["daily_digest_time"] == "08:45"
        assert HeartbeatPolicy().liveness_stall_minutes == 30
