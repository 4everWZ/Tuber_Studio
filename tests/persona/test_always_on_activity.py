"""Tests for Clean Temporal Primitives, Prefix Cache Ordering, AlwaysOnActivityService, and Control Specs."""

from __future__ import annotations

import json
import re
from datetime import datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import httpx
import pytest

from tests.support.operations_helpers import ControlledPlatform
from tuber_studio.app import create_app
from tuber_studio.app.live_frame import build_live_world_state_messages
from tuber_studio.core.control_plane import ControlOp
from tuber_studio.persona.context.message_builder import build_messages
from tuber_studio.persona.context.temporal import (
    MEDIA_ANTI_HALLUCINATION_CUE,
    build_volatile_tail,
    coarse_period_for_hour,
    format_volatile_clock,
)
from tuber_studio.persona.context.tools import LiveAmbientEnvironmentTool
from tuber_studio.persona.context.tree import (
    build_base_node,
    create_context_tree,
    fork_comment_floor_branch,
    fork_top_level_comment_branch,
    render_openai_messages,
)
from tuber_studio.persona.control_specs import (
    PersonaControlProvider,
    always_on_activity_enabled,
    memory_dreaming_enabled,
)
from tuber_studio.persona.memory.activity_state import AlwaysOnActivityService

_MINUTE_CLOCK_RE = re.compile(r"\d{1,2}:\d{2}")


def _custom_character() -> dict:
    return {
        "id": "star_host",
        "version": 1,
        "name": "小星",
        "display_name": "小星",
        "core": {
            "identity": "热爱观察生活与聊天的虚拟主播小星。",
            "background": "三年前曾在海边灯塔工作过半年。",
        },
        "style": {
            "language": "zh",
            "min_chars": 8,
            "max_chars": 50,
            "catchphrases": ["星光闪闪", "收工啦"],
            "instructions": "自然轻松说话。",
        },
        "rules": ["不编造未确认的事实"],
        "speech_boundaries": ["保持第一人称"],
    }


def test_temporal_split_and_clean_volatile_tail():
    tail = build_volatile_tail(
        unreadable_media=True,
        local_clock="[当前时间] 2026年12月14日 10:42 星期一（Asia/Taipei）",
        activity_recency="[近期活跃时间线] 上次刷视频：刚刚",
        anti_template_hint="[表达防模板提示] 本轮禁用颜文字",
    )
    assert "表达防模板提示" not in tail
    assert "动笔前核对系统规则" not in tail
    assert MEDIA_ANTI_HALLUCINATION_CUE in tail
    assert "[当前时间]" in tail
    assert "[近期活跃时间线]" in tail
    assert coarse_period_for_hour(10)[0] == "上午"


def test_live_ambient_tool_no_longer_injects_minute_clock_into_prefix():
    tool = LiveAmbientEnvironmentTool()
    assert tool.can_handle({"text": "hi"}, {"mode": "live"}) is False
    data = tool.execute({"text": "hi"}, {"mode": "live"})
    rendered = tool.render_context(data) or ""
    assert not _MINUTE_CLOCK_RE.search(rendered)
    assert any(period in rendered for period in ("早上", "上午", "中午", "下午", "傍晚", "晚上", "深夜"))


def test_prompt_prefix_cache_ordering_across_context_tree_builder_and_live_frame():
    char = _custom_character()
    activity_text = "[近期真实活动状态（上午）]\n- 最近完整观看：《海边灯塔延时》(BV1prevTest9)（刚刚）"
    local_clock = format_volatile_clock(
        tz_name="Asia/Taipei",
        now=datetime(2026, 12, 14, 10, 42, tzinfo=ZoneInfo("Asia/Taipei")),
    )

    base = build_base_node(
        char,
        channel="video_browsing",
        memories=["[公开记忆] 上周聊过胶片相机"],
        memory_scope="public",
        anecdotes=["昨晚路边遇到一只橘猫"],
        activity_state=activity_text,
        memories_in_user=True,
        video_material={
            "metadata": {"bvid": "BV1cacheTest1", "title": "手工木雕小教程"},
            "parts": [{"cid": "1", "page": 1, "segments": [{"start": 1.0, "end": 4.0, "text": "先打磨木块边缘"}]}],
        },
    )
    assert base.messages[0]["role"] == "system"
    assert not _MINUTE_CLOCK_RE.search(base.messages[0]["content"])
    assert "胶片相机" not in base.messages[0]["content"]
    assert all("近期真实活动状态" not in str(m.get("content") or "") for m in base.messages)

    tree = create_context_tree(base)
    floor_a = fork_comment_floor_branch(
        tree,
        root_id="1001",
        timeline=[{"comment_id": "1001", "author_uid": "201", "author_name": "木友A", "text": "这刀工真稳"}],
        local_clock=local_clock,
    )
    floor_b = fork_top_level_comment_branch(
        tree,
        local_clock=local_clock,
    )
    msgs_a = render_openai_messages(tree, floor_a.node_id)
    msgs_b = render_openai_messages(tree, floor_b.node_id)

    # Immutable Base prefix must remain byte-identical across branches.
    assert msgs_a[: len(base.messages)] == list(base.messages)
    assert msgs_b[: len(base.messages)] == list(base.messages)

    # Check user order: memories & anecdotes -> video_material -> thread -> <runtime_directive> -> final cue
    user_contents = [m["content"] for m in msgs_a if m["role"] == "user"]
    idx_mem = next(i for i, c in enumerate(user_contents) if "胶片相机" in c and "橘猫" in c)
    idx_video = next(i for i, c in enumerate(user_contents) if "手工木雕小教程" in c)
    idx_thread = next(i for i, c in enumerate(user_contents) if "这刀工真稳" in c)
    idx_dir = next(i for i, c in enumerate(user_contents) if "<runtime_directive>" in c)
    assert idx_mem < idx_video < idx_thread < idx_dir
    assert "近期真实活动状态" in user_contents[idx_dir]
    assert "10:42" in user_contents[idx_dir]

    # Verify build_messages + build_live_world_state_messages also isolate system and place directive at tail.
    builder_msgs = build_messages(
        char,
        {"event_id": "ev1", "text": "早上好呀"},
        {},
        "live",
        activity_state=activity_text,
        local_clock=local_clock,
    )
    assert not _MINUTE_CLOCK_RE.search(builder_msgs[0]["content"])
    assert not _MINUTE_CLOCK_RE.search(builder_msgs[1]["content"])
    assert "<runtime_directive>" in builder_msgs[-2]["content"]
    assert "10:42" in builder_msgs[-2]["content"]

    fake_live = SimpleNamespace(
        timezone=lambda: "Asia/Taipei",
        narrative_summary={},
        project_world_state=lambda event, scene=None: {"mood": "relaxed"},
    )
    live_msgs = build_live_world_state_messages(
        fake_live,
        None,
        char,
        {"event_id": "lv1", "text": "刚到直播间"},
        {},
        evidence={},
        organized=[],
        unified_items=[{"content": "喜欢喝热麦茶"}],
        daily_memory_enabled=False,
        scene=None,
        activity_state=activity_text,
        local_clock=local_clock,
    )
    assert live_msgs[0]["role"] == "system"
    assert not _MINUTE_CLOCK_RE.search(live_msgs[0]["content"])
    live_users = [m["content"] for m in live_msgs if m["role"] == "user"]
    assert "喜欢喝热麦茶" in live_users[0]
    assert "近期真实活动状态" in live_users[0]
    assert live_users[1].startswith("直播间状态快照：")
    assert live_users[2].startswith("当前观众消息：")
    assert "10:42" in live_users[-1]


def test_always_on_activity_service_owner_vs_public_isolation(store):
    svc = AlwaysOnActivityService(store)
    fixed_ts = datetime(2026, 12, 14, 15, 25, tzinfo=ZoneInfo("Asia/Taipei")).timestamp()

    # Empty store cleanly produces empty summary without synthetic daily routine filler.
    assert svc.prompt_summary("star_host", scope="public", now=fixed_ts) == ""
    assert svc.prompt_summary("star_host", scope="owner", now=fixed_ts) == ""

    with store.db:
        store.db.execute(
            "CREATE TABLE IF NOT EXISTS browsing_video_progress("
            "account_id TEXT NOT NULL, character_id TEXT NOT NULL, bvid TEXT NOT NULL, "
            "material TEXT NOT NULL, decisions TEXT NOT NULL, read_state TEXT, updated_at REAL NOT NULL, "
            "PRIMARY KEY(account_id, character_id, bvid))"
        )
        store.db.execute(
            "CREATE TABLE IF NOT EXISTS dynamic_posts("
            "id INTEGER PRIMARY KEY, character_id TEXT, account_id TEXT, content TEXT, "
            "status TEXT, receipt TEXT, created_at REAL, updated_at REAL, published_at REAL)"
        )
        store.db.execute(
            "CREATE TABLE IF NOT EXISTS game_milestones("
            "id TEXT PRIMARY KEY, character_id TEXT, account_id TEXT, game_name TEXT, summary TEXT, created_at REAL)"
        )
        store.db.execute(
            "CREATE TABLE IF NOT EXISTS always_on_goals("
            "id TEXT PRIMARY KEY, character_id TEXT, account_id TEXT, title TEXT, domain TEXT, status TEXT, updated_at REAL)"
        )
        # Complete watch vs incomplete reading watch
        store.db.execute(
            "INSERT INTO browsing_video_progress(account_id,character_id,bvid,material,decisions,read_state,updated_at) "
            "VALUES(?,?,?,?,?,?,?)",
            (
                "acc1",
                "star_host",
                "BV1complete01",
                json.dumps({"metadata": {"bvid": "BV1complete01", "title": "海边灯塔实录", "owner": "阿海"}}, ensure_ascii=False),
                "[]",
                "complete",
                fixed_ts - 180,
            ),
        )
        store.db.execute(
            "INSERT INTO browsing_video_progress(account_id,character_id,bvid,material,decisions,read_state,updated_at) "
            "VALUES(?,?,?,?,?,?,?)",
            (
                "acc1",
                "star_host",
                "BV1reading02",
                json.dumps({"metadata": {"bvid": "BV1reading02", "title": "未看完草稿视频"}}, ensure_ascii=False),
                "[]",
                "reading",
                fixed_ts - 30,
            ),
        )
        # Published dynamic with receipt vs unpublished draft
        store.db.execute(
            "INSERT INTO dynamic_posts(id,character_id,account_id,content,status,receipt,created_at,updated_at,published_at) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (
                1,
                "star_host",
                "acc1",
                "今天整理好了工具箱。",
                "published",
                json.dumps({"dynamic_id": "998877"}),
                fixed_ts - 3600,
                fixed_ts - 3600,
                fixed_ts - 3600,
            ),
        )
        store.db.execute(
            "INSERT INTO dynamic_posts(id,character_id,account_id,content,status,receipt,created_at,updated_at,published_at) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (
                2,
                "star_host",
                "acc1",
                "未发布的私密动态草稿",
                "pending_review",
                None,
                fixed_ts - 60,
                fixed_ts - 60,
                None,
            ),
        )
        # Live session + game milestone + owner-only goal
        store.db.execute(
            "INSERT INTO sessions(id,character_id,character_version,started_at,summary) VALUES(?,?,?,?,?)",
            ("sess-1", "star_host", 1, fixed_ts - 7200, "晚间测试开播"),
        )
        store.db.execute(
            "INSERT INTO game_milestones(id,character_id,account_id,game_name,summary,created_at) VALUES(?,?,?,?,?,?)",
            ("gm-1", "star_host", "acc1", "星露谷", "春季第12天攒够防风草种子", fixed_ts - 900),
        )
        store.db.execute(
            "INSERT INTO always_on_goals(id,character_id,account_id,title,domain,status,updated_at) VALUES(?,?,?,?,?,?,?)",
            ("goal-secret-1", "star_host", "acc1", "号主私有目标：筹备下周联动企划", "research", "active", fixed_ts - 120),
        )

    pub_snap = svc.snapshot("star_host", scope="public", account_id="acc1", tz_name="Asia/Taipei", now=fixed_ts)
    assert pub_snap["scope"] == "public"
    assert pub_snap["period"] == "下午"
    assert [w["bvid"] for w in pub_snap["recent_watches"]] == ["BV1complete01"]
    assert [d["dynamic_id"] for d in pub_snap["recent_dynamics"]] == ["998877"]
    assert len(pub_snap["recent_live_sessions"]) == 1
    assert len(pub_snap["game_milestones"]) == 1
    assert pub_snap["active_goals"] == []
    assert "号主私有目标" not in pub_snap["summary"]
    assert "未看完草稿视频" not in pub_snap["summary"]
    assert "未发布的私密动态草稿" not in pub_snap["summary"]
    assert not _MINUTE_CLOCK_RE.search(pub_snap["summary"])

    withhold_watch = svc.snapshot("star_host", scope="public", account_id="acc1", now=fixed_ts,
                                  allowed_watch_ids=set())
    assert not withhold_watch["recent_watches"]
    assert "海边灯塔实录" not in withhold_watch["summary"]
    assert [withhold_watch[key] for key in ("recent_dynamics", "recent_live_sessions", "game_milestones", "period")] == [
        pub_snap[key] for key in ("recent_dynamics", "recent_live_sessions", "game_milestones", "period")
    ]
    assert "星露谷" in withhold_watch["summary"] and "最近直播" in withhold_watch["summary"]
    assert "海边灯塔实录" in svc.prompt_summary("star_host", scope="public", account_id="acc1", now=fixed_ts,
                                                allowed_watch_ids={"BV1complete01"})

    owner_snap = svc.snapshot("star_host", scope="owner", account_id="acc1", tz_name="Asia/Taipei", now=fixed_ts)
    assert owner_snap["scope"] == "owner"
    no_account = svc.snapshot("star_host", scope="owner", account_id="", now=fixed_ts)
    assert not any(no_account[key] for key in ("recent_watches", "recent_dynamics", "active_goals", "game_milestones"))
    earlier = svc.snapshot("star_host", scope="owner", account_id="acc1", now=fixed_ts - 86400)
    assert not any(earlier[key] for key in (
        "recent_watches", "recent_dynamics", "active_goals", "game_milestones", "recent_live_sessions",
    ))
    assert len(owner_snap["active_goals"]) == 1
    assert owner_snap["active_goals"][0]["title"] == "号主私有目标：筹备下周联动企划"
    assert "号主私有目标：筹备下周联动企划" in owner_snap["summary"]
    assert not _MINUTE_CLOCK_RE.search(owner_snap["summary"])

    with pytest.raises(ValueError):
        svc.snapshot("star_host", scope="invalid_scope", now=fixed_ts)


async def test_always_on_activity_control_specs_and_routes(settings, store):
    app = create_app(settings, adapter=ControlledPlatform())
    runtime = app.state.runtime
    char = dict(runtime.store.character())
    char.update({"id": "star_host", "name": "小星"})
    runtime.store.save_character(char)

    with runtime.store.db:
        runtime.store.db.execute(
            "CREATE TABLE IF NOT EXISTS always_on_goals("
            "id TEXT PRIMARY KEY, character_id TEXT, account_id TEXT, title TEXT, domain TEXT, status TEXT, updated_at REAL)"
        )
        runtime.store.db.execute(
            "INSERT INTO always_on_goals(id,character_id,account_id,title,domain,status,updated_at) VALUES(?,?,?,?,?,?,?)",
            ("g1", char["id"], "", "私人内部研究任务", "research", "active", 1000.0),
        )

    assert always_on_activity_enabled(runtime.store) is True
    assert memory_dreaming_enabled(runtime.store) is True
    provider = PersonaControlProvider()
    assert provider.resolve_risk_tier("always_on_activity_enabled") == "T0"
    assert provider.resolve_risk_tier("memory_dreaming_enabled") == "T0"

    await provider.apply_op(
        runtime,
        ControlOp(domain="persona", target="always_on_activity_enabled", value=False),
        scope="persistent",
    )
    await provider.apply_op(
        runtime,
        ControlOp(domain="persona", target="memory_dreaming_enabled", value=False),
        scope="persistent",
    )
    assert always_on_activity_enabled(runtime.store) is False
    assert memory_dreaming_enabled(runtime.store) is False

    headers = {"Authorization": "Bearer " + settings.admin_token}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://127.0.0.1") as client:
        pub_view = (
            (await client.get(f"/api/v1/persona/activity-state?character_id={char['id']}&scope=public", headers=headers))
            .raise_for_status()
            .json()
        )
        assert pub_view["character_id"] == char["id"]
        assert pub_view["scope"] == "public"
        assert pub_view["enabled"] is False
        assert pub_view["memory_dreaming_enabled"] is False
        assert pub_view["active_goals"] == []

        owner_view = (
            (await client.get(f"/api/v1/persona/activity-state?character_id={char['id']}&scope=owner", headers=headers))
            .raise_for_status()
            .json()
        )
        assert owner_view["scope"] == "owner"
        assert len(owner_view["active_goals"]) == 1
        assert owner_view["active_goals"][0]["title"] == "私人内部研究任务"

        retired = await client.get(f"/api/v1/persona/daily-routine?character_id={char['id']}", headers=headers)
        assert retired.status_code == 404

        # PUT /api/v1/persona/activity-state/settings applies T0 toggles via PersonaControlProvider
        updated_settings = (
            (
                await client.put(
                    "/api/v1/persona/activity-state/settings",
                    json={"always_on_activity_enabled": True, "memory_dreaming_enabled": False},
                    headers=headers,
                )
            )
            .raise_for_status()
            .json()
        )
        assert updated_settings == {
            "always_on_activity_enabled": True,
            "memory_dreaming_enabled": False,
            "fictional_life_enabled": False,
        }
        assert always_on_activity_enabled(runtime.store) is True
        assert memory_dreaming_enabled(runtime.store) is False

        partial = (
            (
                await client.put(
                    "/api/v1/persona/activity-state/settings",
                    json={"memory_dreaming_enabled": True},
                    headers=headers,
                )
            )
            .raise_for_status()
            .json()
        )
        assert partial == {
            "always_on_activity_enabled": True,
            "memory_dreaming_enabled": True,
            "fictional_life_enabled": False,
        }
        current_ctrl = provider.read_snapshot(runtime)
        assert current_ctrl["always_on_activity_enabled"] is True
        assert current_ctrl["memory_dreaming_enabled"] is True

        refreshed = (
            (await client.get(f"/api/v1/persona/activity-state?character_id={char['id']}&scope=public", headers=headers))
            .raise_for_status()
            .json()
        )
        assert refreshed["enabled"] is True
        assert refreshed["memory_dreaming_enabled"] is True

        invalid = await client.put(
            "/api/v1/persona/activity-state/settings",
            json={"always_on_activity_enabled": "yes"},
            headers=headers,
        )
        assert invalid.status_code == 422
