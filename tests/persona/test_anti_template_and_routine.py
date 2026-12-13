"""Tests for M4 Prompt Prefix Cache Ordering, Anti-Template Guardrails, and Cross-Channel Daily Routine."""

from __future__ import annotations

import re
from datetime import datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import httpx

from tests.support.operations_helpers import ControlledPlatform
from tuber_studio.app import create_app
from tuber_studio.app.live_frame import build_live_world_state_messages
from tuber_studio.core.control_plane import ControlOp
from tuber_studio.persona.context.anti_template import (
    VOLATILE_RULE_ANCHOR,
    build_anti_template_hint,
    expression_budget_hint,
    format_volatile_clock,
    recent_openings,
)
from tuber_studio.persona.context.message_builder import build_messages
from tuber_studio.persona.context.tools import LiveAmbientEnvironmentTool
from tuber_studio.persona.context.tree import (
    build_base_node,
    create_context_tree,
    fork_comment_floor_branch,
    fork_top_level_comment_branch,
    render_openai_messages,
)
from tuber_studio.persona.control_specs import PersonaControlProvider, daily_routine_enabled
from tuber_studio.persona.memory.daily import DailyRoutineService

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
            "instructions": "自然轻松说话，不重复口头禅。",
        },
        "rules": ["不编造未确认的事实"],
        "speech_boundaries": ["保持第一人称"],
    }


def test_live_ambient_tool_no_longer_injects_minute_clock_into_prefix():
    tool = LiveAmbientEnvironmentTool()
    assert tool.can_handle({"text": "hi"}, {"mode": "live"}) is False
    data = tool.execute({"text": "hi"}, {"mode": "live"})
    rendered = tool.render_context(data) or ""
    assert not _MINUTE_CLOCK_RE.search(rendered)
    assert any(period in rendered for period in ("早上", "上午", "中午", "下午", "傍晚", "晚上", "深夜"))


def test_prompt_prefix_cache_ordering_and_rule_anchor_across_context_tree_and_live_frame():
    char = _custom_character()
    routine_text = "当前时段：上午｜今日作息参考：泡杯麦茶顺手翻翻收藏夹。"
    local_clock = format_volatile_clock(
        tz_name="Asia/Taipei",
        now=datetime(2026, 12, 14, 10, 42, tzinfo=ZoneInfo("Asia/Taipei")),
    )
    anti_hint = expression_budget_hint(["哎呀这波太帅了～"], character=char)

    base = build_base_node(
        char,
        channel="video_browsing",
        memories=["[公开记忆] 上周聊过胶片相机"],
        memory_scope="public",
        anecdotes=["昨晚路边遇到一只橘猫"],
        daily_routine=routine_text,
        memories_in_user=True,
        video_material={
            "metadata": {"bvid": "BV1cacheTest1", "title": "手工木雕小教程"},
            "parts": [{"cid": "1", "page": 1, "segments": [{"start": 1.0, "end": 4.0, "text": "先打磨木块边缘"}]}],
        },
    )
    assert base.messages[0]["role"] == "system"
    assert not _MINUTE_CLOCK_RE.search(base.messages[0]["content"])
    assert "胶片相机" not in base.messages[0]["content"]
    assert "今日作息参考" not in base.messages[0]["content"]

    tree = create_context_tree(base)
    floor_a = fork_comment_floor_branch(
        tree,
        root_id="1001",
        timeline=[{"comment_id": "1001", "author_uid": "201", "author_name": "木友A", "text": "这刀工真稳"}],
        anti_template_hint=anti_hint,
        local_clock=local_clock,
    )
    floor_b = fork_top_level_comment_branch(
        tree,
        anti_template_hint=anti_hint,
        local_clock=local_clock,
    )
    msgs_a = render_openai_messages(tree, floor_a.node_id)
    msgs_b = render_openai_messages(tree, floor_b.node_id)

    # Immutable Base prefix must remain byte-identical across branches.
    assert msgs_a[: len(base.messages)] == list(base.messages)
    assert msgs_b[: len(base.messages)] == list(base.messages)

    # Check user order: memories & anecdotes -> daily_routine -> video_material -> thread -> volatile tail
    user_contents = [m["content"] for m in msgs_a if m["role"] == "user"]
    idx_mem = next(i for i, c in enumerate(user_contents) if "胶片相机" in c and "橘猫" in c)
    idx_routine = next(i for i, c in enumerate(user_contents) if "今日作息参考" in c)
    idx_video = next(i for i, c in enumerate(user_contents) if "手工木雕小教程" in c)
    idx_thread = next(i for i, c in enumerate(user_contents) if "这刀工真稳" in c)
    idx_tail = next(i for i, c in enumerate(user_contents) if VOLATILE_RULE_ANCHOR in c)
    assert idx_mem < idx_routine < idx_video < idx_thread < idx_tail
    assert "10:42" not in user_contents[idx_routine]
    assert "10:42" in user_contents[idx_tail]
    assert anti_hint in user_contents[idx_tail]

    # Verify build_messages + build_live_world_state_messages also isolate system and place tail at end.
    builder_msgs = build_messages(
        char,
        {"event_id": "ev1", "text": "早上好呀"},
        {},
        "live",
        daily_routine=routine_text,
        anti_template_hint=anti_hint,
        local_clock=local_clock,
    )
    assert not _MINUTE_CLOCK_RE.search(builder_msgs[0]["content"])
    assert not _MINUTE_CLOCK_RE.search(builder_msgs[1]["content"])
    assert VOLATILE_RULE_ANCHOR in builder_msgs[-2]["content"]
    assert "10:42" in builder_msgs[-2]["content"]

    fake_live = SimpleNamespace(
        recent_spoken=["哎呀这波真厉害(≧▽≦)"],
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
        daily_routine=routine_text,
        local_clock=local_clock,
    )
    assert live_msgs[0]["role"] == "system"
    assert not _MINUTE_CLOCK_RE.search(live_msgs[0]["content"])
    live_users = [m["content"] for m in live_msgs if m["role"] == "user"]
    assert "喜欢喝热麦茶" in live_users[0]
    assert "今日作息参考" in live_users[0]
    assert live_users[1].startswith("直播间状态快照：")
    assert live_users[2].startswith("当前观众消息：")
    assert VOLATILE_RULE_ANCHOR in live_users[-1] and "10:42" in live_users[-1]


def test_anti_template_openings_and_character_agnostic_expression_budget(store):
    char = _custom_character()
    with store.db:
        store.db.execute(
            "CREATE TABLE IF NOT EXISTS browsing_intents("
            "id TEXT PRIMARY KEY, account_id TEXT, character_id TEXT, character_version INTEGER, "
            "source_key TEXT, kind TEXT, round_id TEXT, epoch INTEGER, auto_authorized INTEGER, "
            "status TEXT, text TEXT, reason TEXT, target TEXT, evidence TEXT, material_keys TEXT, "
            "input_version TEXT, receipt TEXT, visibility TEXT, visibility_checked_at REAL, "
            "visibility_detail TEXT, error TEXT, created_at REAL, updated_at REAL, source_pipeline TEXT)"
        )
        for idx, body in enumerate(
            [
                "哈哈这也太巧了吧，星光闪闪！",
                "哇塞真的假的，快说说细节～",
                "太可爱了叭(≧▽≦) 星光闪闪！",
            ],
            start=1,
        ):
            store.db.execute(
                "INSERT INTO browsing_intents(id,account_id,character_id,kind,status,text,updated_at) "
                "VALUES(?,?,?,?,?,?,?)",
                (f"i{idx}", "acc1", "star_host", "reply_public", "published", body, 1000.0 + idx),
            )

    openings = recent_openings(store, account_id="acc1", character_id="star_host", channel="comment")
    assert len(openings) == 3
    assert all(len(item) <= 12 for item in openings)
    assert openings[0].startswith("太可爱了叭")

    hint = build_anti_template_hint(
        store,
        account_id="acc1",
        character_id="star_host",
        channel="comment",
        character=char,
    )
    assert "禁用颜文字" in hint
    assert "禁用「～」「~」" in hint
    assert "「星光闪闪」" in hint
    assert "收工啦" not in hint

    calm_hint = expression_budget_hint(["今天天气还不错。", "刚把视频片段理了一遍。"], character=char)
    assert "禁用颜文字" not in calm_hint
    assert "禁用「～」「~」" not in calm_hint
    assert "禁用「星光闪闪」" not in calm_hint


async def test_daily_routine_generation_persistence_control_spec_and_routes(settings, store):
    app = create_app(settings, adapter=ControlledPlatform())
    runtime = app.state.runtime
    char = dict(runtime.store.character())
    char.update({
        "id": "star_host",
        "name": "小星",
        "style": dict(char.get("style") or {}, catchphrases=["星光闪闪", "收工啦"]),
    })
    runtime.store.save_character(char)

    svc = DailyRoutineService(runtime.store)
    fixed_ts = datetime(2026, 12, 14, 15, 25, tzinfo=ZoneInfo("Asia/Taipei")).timestamp()

    # Seed previous 3 days to verify anti-repeat context is passed into LLM generation.
    for d in ("2026-12-11", "2026-12-12", "2026-12-13"):
        svc._save_routine(
            char["id"],
            d,
            "Asia/Taipei",
            {"morning": f"{d}上午", "afternoon": f"{d}下午", "evening": f"{d}晚上", "night": f"{d}深夜"},
            created_at=fixed_ts - 86400,
        )

    llm_calls = []

    class FakeRoutineLLM:
        async def generate_json(self, messages, schema, *, max_tokens=512):
            llm_calls.append((messages, schema))
            return {
                "morning": "晨间把工作台清理干净，顺手热了一杯豆浆。",
                "afternoon": "下午边听纯音乐边刷几条手工短视频，09:30 的旧事不提。",
                "evening": "傍晚出门买了个热乎乎的烤红薯带回小屋。",
                "night": "夜里关掉大灯只留桌面小台灯，翻两页闲书准备睡啦。",
            }

    saved = await svc.ensure_today(char["id"], tz_name="Asia/Taipei", character=char, llm=FakeRoutineLLM(), now=fixed_ts)
    assert len(llm_calls) == 1
    assert "previous_3_days_routines_avoid_repeating" in llm_calls[0][0][-1]["content"]
    assert "past_backstory_do_not_copy_as_today" in llm_calls[0][0][-1]["content"]
    assert "09:30" not in saved["routine"]["afternoon"]

    # Second ensure_today on same day hits SQLite cache without calling LLM again.
    cached = await svc.ensure_today(char["id"], tz_name="Asia/Taipei", character=char, llm=FakeRoutineLLM(), now=fixed_ts)
    assert len(llm_calls) == 1
    assert cached["routine"] == saved["routine"]

    summary = svc.current_period_summary(char["id"], tz_name="Asia/Taipei", character=char, now=fixed_ts)
    assert "当前时段：下午" in summary
    assert not _MINUTE_CLOCK_RE.search(summary)

    # Control spec toggles daily_routine_enabled persistently.
    assert daily_routine_enabled(runtime.store) is True
    await PersonaControlProvider().apply_op(
        runtime,
        ControlOp(domain="persona", target="daily_routine_enabled", value=False),
        scope="persistent",
    )
    assert daily_routine_enabled(runtime.store) is False

    headers = {"Authorization": "Bearer " + settings.admin_token}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://127.0.0.1") as client:
        view = (await client.get(f"/api/v1/persona/daily-routine?character_id={char['id']}", headers=headers)).raise_for_status().json()
        assert view["character_id"] == char["id"]
        assert view["enabled"] is False
        assert view["period"]

        regen = (await client.post(f"/api/v1/persona/daily-routine/regenerate?character_id={char['id']}", headers=headers)).raise_for_status().json()
        assert regen["character_id"] == char["id"]
        assert {"morning", "afternoon", "evening", "night"} <= set(regen["routine"])
