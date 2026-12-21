"""Tests for grounded temporal awareness across dynamics, browsing, and ContextTree."""

from __future__ import annotations

import json
import time
from datetime import datetime
from zoneinfo import ZoneInfo

import httpx

from tests.support.fake_providers import responses_wire_actions, responses_wire_call
from tests.support.operations_helpers import browsing as browsing  # noqa: F401
from tuber_studio.infra.inference.responses_provider import ResponsesClient
from tuber_studio.operations.channels.dynamics.turns import (
    _format_dynamic_sources,
    evaluate_native_dynamic,
)
from tuber_studio.persona.context.temporal import (
    build_activity_recency_hint,
    build_volatile_tail,
    format_relative_elapsed,
)
from tuber_studio.persona.context.tree import (
    build_base_node,
    create_context_tree,
    fork_comment_floor_branch,
    fork_dm_session_branch,
    fork_top_level_comment_branch,
    render_openai_messages,
)


def _sample_character() -> dict:
    return {
        "id": "lantern_keeper",
        "version": 1,
        "name": "小星",
        "display_name": "小星",
        "core": {
            "identity": "喜欢看手工作品与分享日常的创作者小星。",
            "background": "在海边小屋整理工具箱与笔记。",
        },
        "style": {
            "language": "zh",
            "min_chars": 10,
            "max_chars": 80,
            "catchphrases": [],
            "instructions": "自然真诚表达。",
        },
        "rules": ["不编造未发生的经历"],
        "speech_boundaries": ["保持第一人称"],
    }


def test_format_relative_elapsed_boundaries():
    tz = "Asia/Taipei"
    now = datetime(2026, 12, 14, 15, 0, tzinfo=ZoneInfo(tz))
    now_ts = now.timestamp()

    assert format_relative_elapsed(None, now=now, tz_name=tz) == ""
    assert format_relative_elapsed(0, now=now, tz_name=tz) == ""
    assert format_relative_elapsed(now_ts + 120, now=now, tz_name=tz) == ""
    assert format_relative_elapsed(now_ts - 30, now=now, tz_name=tz) == "刚刚"
    assert format_relative_elapsed(now_ts - 15 * 60, now=now, tz_name=tz) == "15分钟前"
    assert format_relative_elapsed(now_ts - (2 * 3600 + 18 * 60), now=now, tz_name=tz) == "2小时18分钟前"
    assert format_relative_elapsed(now_ts - 8 * 3600, now=now, tz_name=tz) == "8小时前"
    assert format_relative_elapsed(now_ts - (2 * 86400 + 3 * 3600), now=now, tz_name=tz).startswith("2天3小时前")
    assert format_relative_elapsed(now_ts - 15 * 86400, now=now, tz_name=tz) == "15天前（2026-11-29）"
    assert ":" not in format_relative_elapsed(now_ts - 2 * 86400, now=now, tz_name=tz, include_hm=False)


def test_build_activity_recency_hint_uses_verified_only_and_handles_empty(browsing):
    store = browsing.store
    tz = "Asia/Taipei"
    now = datetime(2026, 12, 14, 15, 0, tzinfo=ZoneInfo(tz)).timestamp()

    # Empty store cleanly returns empty hint without crashing.
    assert build_activity_recency_hint(store, account_id="acc1", character_id="lantern_keeper", now=now) == ""
    assert build_activity_recency_hint(None, account_id="acc1") == ""

    char = _sample_character()
    with store.db:
        store.db.execute(
            "INSERT INTO dynamic_posts(decision_id,character_id,character_version,model,content,reason,"
            "source_ids,sources,status,created_at,updated_at,published_at,account_id,receipt) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                None,
                char["id"],
                char["version"],
                "m",
                "已发动态",
                "reason",
                "[]",
                "[]",
                "published",
                now - 15 * 86400,
                now - 15 * 86400,
                now - 15 * 86400,
                "acc1",
                json.dumps({"dynamic_id": "998877"}),
            ),
        )
        # Unpublished draft 5 minutes ago MUST be ignored.
        store.db.execute(
            "INSERT INTO dynamic_posts(decision_id,character_id,character_version,model,content,reason,"
            "source_ids,sources,status,created_at,updated_at,published_at,account_id,receipt) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                None,
                char["id"],
                char["version"],
                "m",
                "未发草稿",
                "reason",
                "[]",
                "[]",
                "pending_review",
                now - 300,
                now - 300,
                None,
                "acc1",
                None,
            ),
        )
        store.db.execute(
            "INSERT INTO browsing_intents(id,account_id,character_id,character_version,source_key,kind,status,text,target,updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?)",
            ("c1", "acc1", char["id"], 1, "sk1", "top_level", "published", "刚发的评论", "{}", now - 300),
        )
        store.db.execute(
            "INSERT INTO browsing_video_progress(account_id,character_id,bvid,material,decisions,read_state,updated_at) "
            "VALUES(?,?,?,?,?,?,?)",
            ("acc1", char["id"], "BV1test12345", "{}", "[]", "complete", now - 60),
        )

    hint = build_activity_recency_hint(
        store,
        account_id="acc1",
        character_id=char["id"],
        tz_name=tz,
        now=now,
    )
    assert hint.startswith("[近期活跃时间线]")
    assert "上次发动态：15天前（2026-11-29）" in hint
    assert "上次发评论：5分钟前" in hint
    assert "上次刷视频：刚刚" in hint


def test_context_tree_video_pubdate_and_volatile_tail_recency():
    char = _sample_character()
    now_ts = time.time()
    base = build_base_node(
        char,
        channel="video_browsing",
        memories_in_user=True,
        video_material={
            "metadata": {
                "bvid": "BV1timeTest01",
                "title": "木工榫卯基础",
                "pubdate": now_ts - (10 * 86400 + 3600),
            },
            "parts": [{"cid": "1", "page": 1, "segments": [{"start": 0.0, "end": 5.0, "text": "展示燕尾榫"}]}],
        },
    )
    assert "投稿时间：10天前" in base.messages[1]["content"]

    tree = create_context_tree(base)
    recency = "[近期活跃时间线] 上次发动态：15天前（2026-11-29）"
    top = fork_top_level_comment_branch(tree, activity_recency=recency)
    floor = fork_comment_floor_branch(tree, root_id="1", timeline=[], activity_recency=recency)
    dm = fork_dm_session_branch(tree, peer_uid="200", peer_name="路人甲", activity_recency=recency)

    for branch_id in (top.node_id, floor.node_id, dm.node_id):
        msgs = render_openai_messages(tree, branch_id)
        assert recency in msgs[-2]["content"]
        assert recency not in msgs[0]["content"]

    tail = build_volatile_tail(local_clock="[当前时间] X", activity_recency=recency)
    assert tail.index("[当前时间]") < tail.index(recency)


async def test_evaluate_native_dynamic_renders_source_ages_and_clock_without_previous_copy(browsing):
    now = time.time()
    eval_now = datetime.fromisoformat("2026-12-14T15:00:00+08:00").timestamp()
    char = dict(browsing.store.character())
    char.update({
        "id": "lantern_keeper",
        "name": "小星",
        "core": {**dict(char.get("core") or {}), "identity": "喜欢看手工作品与分享日常的创作者小星。"},
    })
    browsing.store.save_character(char)
    char = browsing.store.character()
    with browsing.store.db:
        browsing.store.db.execute(
            "INSERT INTO dynamic_posts(decision_id,character_id,character_version,model,content,reason,"
            "source_ids,sources,status,created_at,updated_at,published_at,account_id,receipt) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                None,
                char["id"],
                char["version"],
                "m",
                "上回发过的动态",
                "r",
                "[]",
                "[]",
                "published",
                eval_now - 15 * 86400,
                eval_now - 15 * 86400,
                eval_now - 15 * 86400,
                "100",
                json.dumps({"dynamic_id": "5566"}),
            ),
        )

    formatted = _format_dynamic_sources(
        [
            {
                "id": "video:BV1fresh1234",
                "type": "watched_video",
                "fictional": False,
                "observed_at": now - 90,
                "video": {"bvid": "BV1fresh1234", "title": "海边灯塔延时摄影", "owner": "拍海人", "owner_uid": "300"},
                "text": "海边灯塔延时摄影 · 已读片段\nCID 1 · 5s · 日落很美",
            }
        ],
        self_uid="100",
    )
    assert "观看素材 BV1fresh1234 · 刚刚" in formatted

    captured = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "GET" and path == "/v1/models":
            return httpx.Response(200, json={"data": [
                {"id": browsing.settings.responses_config["model"], "max_model_len": 131072},
            ]})
        assert request.method == "POST"
        captured.append((path, json.loads(request.content)))
        if path == "/v1/responses/prompt_tokens":
            return httpx.Response(200, json={"count": 64})
        assert path == "/v1/responses"
        body = captured[-1][1]
        if "decide_dynamic_editorial" in responses_wire_actions(body):
            output = [responses_wire_call(body, "decide_dynamic_editorial", decision="draft",
                reason="想聊刚才的灯塔日落", source_ids=["video:BV1fresh1234"], angle="灯塔日落的光线",
                opening_approach="direct_detail", next_evaluation_seconds=1800)]
        else:
            output = [responses_wire_call(body, "submit_dynamic_draft", content="半个月没冒泡了，刚才刷到《海边灯塔延时摄影》的日落瞬间，心情一下敞亮了。",
                disposition="post", sources=[{"source_id": "video:BV1fresh1234", "source_excerpt": "日落很美", "caption_excerpt": "日落瞬间"}])]
        return httpx.Response(
            200,
            json={
                "id": "resp-temporal-1",
                "model": "test-model",
                "status": "completed",
                "output": output,
                "usage": {"input_tokens": 10, "output_tokens": 15, "total_tokens": 25},
            },
        )

    client = ResponsesClient(browsing.settings.responses_config, "test-key")
    await client.client.aclose()
    client.client = httpx.AsyncClient(base_url="http://offline.invalid/v1/", transport=httpx.MockTransport(handler))
    browsing.runtime.operation_responses = client
    try:
        decision, _ = await evaluate_native_dynamic(
            browsing.dynamics,
            char=char,
            evaluation_account="100",
            recent_posts=[{"content": "上回发过的动态", "published_at": eval_now - 15 * 86400}],
            related_posts=[],
            public_sources=[
                {
                    "id": "video:BV1fresh1234",
                    "type": "watched_video",
                    "fictional": False,
                    "observed_at": now - 90,
                    "video": {"bvid": "BV1fresh1234", "title": "海边灯塔延时摄影", "owner": "拍海人", "owner_uid": "300"},
                    "text": "海边灯塔延时摄影 · 已读片段\nCID 1 · 5s · 日落很美",
                }
            ],
            unified_public=[],
            current_time="2026-12-14T15:00:00+08:00",
        )
        assert decision["action"] == "post"
        assert [path for path, _ in captured] == ["/v1/responses/prompt_tokens", "/v1/responses"] * 2
        assert captured[0][1]["input"] == captured[1][1]["input"]
        assert captured[2][1]["input"] == captured[3][1]["input"]
        for request in (captured[1][1], captured[3][1]):
            rendered_input = json.dumps(request, ensure_ascii=False)
            assert "15天前" in rendered_input
            assert "观看素材 BV1fresh1234 · 刚刚" in rendered_input
            assert "[当前时间]" in rendered_input
            assert "[近期活跃时间线]" not in rendered_input
            assert "上回发过的动态" not in rendered_input
    finally:
        await client.client.aclose()
