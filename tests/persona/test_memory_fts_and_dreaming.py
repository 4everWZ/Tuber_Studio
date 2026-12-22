"""Tests for SQLite FTS5 episodic index, Layer 2 recall integration, and MemoryDreamingService."""

from __future__ import annotations

import time
from typing import Any

import pytest

from tuber_studio.core.identity import _omit_identity
from tuber_studio.core.store import dump
from tuber_studio.persona.memory.dreaming import (
    PERSONA_MEMORY_DREAMING_ENABLED_KEY,
    MemoryDreamingService,
)
from tuber_studio.persona.memory.fts_index import (
    EpisodicFtsIndex,
    detect_fts5_capabilities,
    record_game_milestone,
    tokenize_cjk_for_fts,
)
from tuber_studio.persona.memory.recall import recall_history
from tuber_studio.persona.memory.unified import DEFAULT_MEMORY_LIMIT, UnifiedMemoryStore


def _has_schema_key(node: Any, key: str) -> bool:
    if isinstance(node, list):
        return any(_has_schema_key(item, key) for item in node)
    if isinstance(node, dict):
        if key in node:
            return True
        return any(_has_schema_key(val, key) for val in node.values())
    return False


def _create_episodic_source_tables(store) -> None:
    with store.db:
        store.db.executescript(
            """
            CREATE TABLE IF NOT EXISTS operator_chat_turns(
                request_id TEXT PRIMARY KEY,
                character_id TEXT NOT NULL,
                character_version INTEGER NOT NULL,
                message TEXT NOT NULL,
                result TEXT NOT NULL,
                created_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS operator_chat_cleared_requests(
                request_id TEXT PRIMARY KEY
            );
            CREATE TABLE IF NOT EXISTS browsing_video_progress(
                account_id TEXT NOT NULL,
                character_id TEXT NOT NULL,
                bvid TEXT NOT NULL,
                material TEXT NOT NULL,
                decisions TEXT NOT NULL,
                updated_at REAL NOT NULL,
                read_state TEXT DEFAULT 'viewed',
                PRIMARY KEY(account_id, character_id, bvid)
            );
            CREATE TABLE IF NOT EXISTS browsing_comment_timeline(
                account_id TEXT,
                character_id TEXT,
                resource TEXT,
                root_id TEXT,
                comment_id TEXT,
                parent_comment_id TEXT,
                author_uid TEXT,
                author_name TEXT,
                text TEXT,
                created_at REAL,
                resource_author_uid TEXT,
                PRIMARY KEY(account_id, character_id, resource, root_id, comment_id)
            );
            CREATE TABLE IF NOT EXISTS browsing_intents(
                id TEXT PRIMARY KEY,
                account_id TEXT,
                character_id TEXT,
                character_version INTEGER,
                source_key TEXT,
                kind TEXT,
                round_id TEXT,
                status TEXT,
                text TEXT,
                target TEXT,
                receipt TEXT,
                visibility TEXT,
                created_at REAL,
                updated_at REAL
            );
            CREATE TABLE IF NOT EXISTS dynamic_posts(
                id INTEGER PRIMARY KEY,
                decision_id INTEGER,
                account_id TEXT NOT NULL DEFAULT '',
                character_id TEXT,
                character_version INTEGER,
                content TEXT,
                status TEXT,
                receipt TEXT,
                created_at REAL,
                updated_at REAL,
                published_at REAL
            );
            """
        )


def _seed_mixed_verified_and_unverified_records(store, now: float) -> None:
    _create_episodic_source_tables(store)
    with store.db:
        # 1. owner_chat_turn: 1 verified, 1 temporary (must skip), 1 cleared (must skip)
        store.db.execute(
            "INSERT INTO operator_chat_turns VALUES(?,?,?,?,?,?)",
            (
                "chat-1",
                "whale",
                1,
                "我最近在B站追星露谷 Stardew Valley 春季档，以后汇报先讲风险。",
                dump({"reply_text": "原始助手猜测：明天可能去海底邮局", "account_id": "100"}),
                now - 120,
            ),
        )
        store.db.execute(
            "INSERT INTO operator_chat_turns VALUES(?,?,?,?,?,?)",
            (
                "chat-temp",
                "whale",
                1,
                "临时测试对话：临时口令 temp-only",
                dump({"reply_text": "临时回复", "account_id": "100", "temporary": True}),
                now - 60,
            ),
        )
        store.db.execute(
            "INSERT INTO operator_chat_turns VALUES(?,?,?,?,?,?)",
            (
                "chat-cleared",
                "whale",
                1,
                "已清空的旧私聊内容",
                dump({"reply_text": "已清空回复", "account_id": "100"}),
                now - 180,
            ),
        )
        store.db.execute("INSERT INTO operator_chat_cleared_requests VALUES('chat-cleared')")

        # 2. live_spoken_episode: 2 completed across 2 sessions, 1 cancelled (must skip)
        store.db.execute(
            "INSERT INTO events(id,event_key,event_id,session_id,payload,status,created_at) VALUES(?,?,?,?,?,?,?)",
            (
                10,
                "evk-10",
                "ev-10",
                "live-sess-1",
                dump({"type": "chat", "display_name": "海星观众", "uid": "801", "text": "星露谷防风草怎么种", "account_id": "100"}),
                "completed",
                now - 500,
            ),
        )
        store.db.execute(
            "INSERT INTO jobs(id,event_id,session_id,character_id,character_version,status,text,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            ("job-live-1", 10, "live-sess-1", "whale", 1, "completed", "春季第5天记得先给防风草浇水！", now - 500, now - 495),
        )
        store.db.execute(
            "INSERT INTO events(id,event_key,event_id,session_id,payload,status,created_at) VALUES(?,?,?,?,?,?,?)",
            (
                11,
                "evk-11",
                "ev-11",
                "live-sess-2",
                dump({"type": "chat", "display_name": "珊瑚观众", "uid": "802", "text": "今天海带汤煮好了吗", "account_id": "100"}),
                "completed",
                now - 90,
            ),
        )
        store.db.execute(
            "INSERT INTO jobs(id,event_id,session_id,character_id,character_version,status,text,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            ("job-live-2", 11, "live-sess-2", "whale", 1, "completed", "刚在直播间把海带汤炖出香味啦！", now - 90, now - 85),
        )
        store.db.execute(
            "INSERT INTO events(id,event_key,event_id,session_id,payload,status,created_at) VALUES(?,?,?,?,?,?,?)",
            (
                12,
                "evk-12",
                "ev-12",
                "live-sess-2",
                dump({"type": "chat", "display_name": "路人", "text": "未播出的弹幕", "account_id": "100"}),
                "cancelled",
                now - 80,
            ),
        )
        store.db.execute(
            "INSERT INTO jobs(id,event_id,session_id,character_id,character_version,status,text,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            ("job-live-cancelled", 12, "live-sess-2", "whale", 1, "cancelled", "未播出台词绝对不能进历史", now - 80, now - 79),
        )

        # 3. watched_video: 1 viewed, 1 pending (must skip)
        store.db.execute(
            "INSERT INTO browsing_video_progress(account_id,character_id,bvid,material,decisions,updated_at,read_state) "
            "VALUES(?,?,?,?,?,?,?)",
            (
                "100",
                "whale",
                "BV1xx411c7mD",
                dump({"metadata": {"title": "Stardew Valley 春季开荒攻略", "author": "牧场老哥"}, "summary": "第5天买防风草种子"}),
                "[]",
                now - 200,
                "complete",
            ),
        )
        store.db.execute(
            "INSERT INTO browsing_video_progress(account_id,character_id,bvid,material,decisions,updated_at,read_state) "
            "VALUES(?,?,?,?,?,?,?)",
            (
                "100",
                "whale",
                "BV1yy411c7mD",
                dump({"metadata": {"title": "未完成观看视频"}}),
                "[]",
                now - 190,
                "pending",
            ),
        )

        # 4. public_comment_receipt: timeline + published intent/draft + unpublished drafts (must skip)
        store.db.execute(
            "INSERT INTO browsing_comment_timeline VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            ("100", "whale", "BV1xx411c7mD", "500", "501", None, "301", "路人甲", "这期海带汤和Stardew切片太香了", now - 150, "5001"),
        )
        store.db.execute(
            "INSERT INTO browsing_intents VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                "intent-pub-1",
                "100",
                "whale",
                1,
                "sk-pub-1",
                "reply_public",
                "round-1",
                "published",
                "防风草浇水这波我记在农场日志里啦",
                dump({"bvid": "BV1xx411c7mD", "root_id": "500"}),
                dump({"rpid": "77701"}),
                "public_visible",
                now - 140,
                now - 135,
            ),
        )
        store.db.execute(
            "INSERT INTO browsing_intents VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                "intent-draft-1",
                "100",
                "whale",
                1,
                "sk-draft-1",
                "reply_public",
                "round-1",
                "pending_review",
                "未发布的审稿草稿内容",
                dump({"bvid": "BV1xx411c7mD", "root_id": "500"}),
                None,
                None,
                now - 130,
                now - 130,
            ),
        )

        # 5. published_dynamic: 1 published with valid dynamic_id, 1 draft/uncertain (must skip)
        store.db.execute(
            "INSERT INTO dynamic_posts(id,decision_id,account_id,character_id,character_version,content,status,receipt,created_at,updated_at,published_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (1, 1, "100", "whale", 1, "今晚八点继续直播星露谷第5天开荒！", "published", dump({"dynamic_id": "99887766"}), now - 110, now - 110, now - 110),
        )
        store.db.execute(
            "INSERT INTO dynamic_posts(id,decision_id,account_id,character_id,character_version,content,status,receipt,created_at,updated_at,published_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (2, 2, "100", "whale", 1, "未发送的动态草稿", "pending_review", "{}", now - 105, now - 105, None),
        )
        store.db.execute(
            "INSERT INTO dynamic_posts(id,decision_id,account_id,character_id,character_version,content,status,receipt,created_at,updated_at,published_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (3, 3, "100", "whale", 1, "缺少有效回执ID的动态", "published", dump({"dynamic_id": "bad"}), now - 104, now - 104, now - 104),
        )

    # 6. game_milestone: 1 confirmed public, 1 confirmed owner, 1 unverified draft (must skip)
    record_game_milestone(
        store,
        source_key="stardew-day-5",
        summary="《星露谷物语》春季第5天完成首次防风草播种并收获第1波木材。",
        game_id="stardew_valley",
        session_id="game-sess-1",
        character_id="whale",
        account_id="100",
        scope="public",
        milestone_kind="day_summary",
        title="春季第5天农田进度",
        status="confirmed",
        occurred_at=now - 300,
        index=False,
    )
    record_game_milestone(
        store,
        source_key="stardew-owner-plan",
        summary="号主私下约定周末冲刺矿洞第20层。",
        game_id="stardew_valley",
        session_id="game-sess-2",
        character_id="whale",
        account_id="100",
        scope="owner",
        milestone_kind="session_plan",
        title="周末矿洞计划",
        status="confirmed",
        occurred_at=now - 250,
        index=False,
    )
    record_game_milestone(
        store,
        source_key="stardew-draft-skip",
        summary="未核实的草稿游戏里程碑",
        game_id="stardew_valley",
        session_id="game-sess-2",
        character_id="whale",
        account_id="100",
        scope="public",
        status="draft",
        occurred_at=now - 240,
        index=False,
    )


def test_fts5_cjk_mixed_search_rebuild_and_delete_by_source(store):
    now = time.time()
    caps = detect_fts5_capabilities(store.db)
    assert caps["fts5"] is True and caps["unicode61"] is True

    tokens = tokenize_cjk_for_fts("我在B站玩Stardew Valley第5天")
    assert "stardew" in tokens and "b站" in tokens and "第5" in tokens

    _seed_mixed_verified_and_unverified_records(store, now)
    index = EpisodicFtsIndex(store)
    counts = index.rebuild_from_store()

    # Only verified records enter the index; temporary/cleared/cancelled/draft/pending are excluded.
    assert counts["owner_chat_turn"] == 1
    assert counts["live_spoken_episode"] == 2
    assert counts["game_milestone"] == 2
    assert counts["watched_video"] == 1
    assert counts["public_comment_receipt"] == 2
    assert counts["published_dynamic"] == 1
    assert counts["total"] == 9

    # Chinese 2-char & 3-char queries match reliably
    res_haidai = index.search("海带汤", scope="public", character_id="whale", account_id="100")
    assert len(res_haidai) >= 2
    assert all(r["scope"] == "public" for r in res_haidai)

    # Single-char CJK fallback
    res_single = index.search("炖", scope="public", character_id="whale", account_id="100")
    assert any("海带汤炖出香味" in r["content"] for r in res_single)

    # Mixed English + Chinese query
    res_mixed = index.search("Stardew 第5天", scope="public", character_id="whale", account_id="100")
    assert res_mixed and any(r["resource"] == "BV1xx411c7mD" for r in res_mixed)

    # Exact BV entity & root_id filtering
    res_bv = index.search("BV1xx411c7mD", scope="public", character_id="whale", account_id="100", resource="BV1xx411c7mD", root_id="500")
    assert {r["source_kind"] for r in res_bv} == {"public_comment_receipt"}
    assert all(r["resource"] == "BV1xx411c7mD" and r["root_id"] == "500" for r in res_bv)

    # Date window strict filtering
    assert index.search("海带", scope="public", character_id="whale", account_id="100", start_ts=now - 100, end_ts=now - 50)
    assert index.search("海带", scope="public", character_id="whale", account_id="100", start_ts=now - 10, end_ts=now) == []

    # Account isolation on platform records
    assert index.search("海带", scope="public", character_id="whale", account_id="999", source_kinds=["public_comment_receipt"]) == []

    # Scope isolation: public NEVER sees owner_chat_turn or owner-scoped game_milestone
    assert index.search("矿洞", scope="public", character_id="whale", account_id="100") == []
    assert index.search("矿洞", scope="owner", character_id="whale", account_id="100")
    assert index.search("讲风险", scope="public", character_id="whale", account_id="100") == []
    assert index.search("讲风险", scope="owner", character_id="whale", account_id="100")

    # delete_by_source sync + tombstone persistence across rebuild_from_store
    deleted = index.delete_by_source("owner_chat_turn", "chat-1", tombstone=True)
    assert deleted == 1
    assert index.search("讲风险", scope="owner", character_id="whale", account_id="100") == []
    rebuilt = index.rebuild_from_store()
    assert rebuilt["owner_chat_turn"] == 0
    assert index.search("讲风险", scope="owner", character_id="whale", account_id="100") == []


def test_recall_history_fts_and_sql_fallback_cross_session_live_and_game(store):
    now = time.time()
    _seed_mixed_verified_and_unverified_records(store, now)

    # 1. With FTS5 unpopulated, recall_history falls back cleanly to SQL queries
    fallback_live = recall_history(store, query="海带汤", scope="public", character_id="whale", account_id="100")
    assert fallback_live["ok"] is True
    assert any(item["origin"] == "live_spoken_episode" and item.get("retrieval") == "sql" for item in fallback_live["items"])
    assert not any("未播出台词" in item["text"] for item in fallback_live["items"])

    fallback_game = recall_history(store, query="防风草", scope="public", character_id="whale", account_id="100")
    assert any(item["origin"] == "game_milestone" for item in fallback_game["items"])
    assert not any("未核实的草稿" in item["text"] for item in fallback_game["items"])
    # Public must NOT see owner-scoped game milestone or owner chat
    assert not any("矿洞第20层" in item["text"] for item in recall_history(store, query="矿洞", scope="public", character_id="whale", account_id="100")["items"])

    # 2. Populate FTS5 and verify hybrid BM25 + recency + exact BV ranking via recall_history
    index = EpisodicFtsIndex(store)
    index.rebuild_from_store()

    fts_live = recall_history(store, query="海带汤", scope="public", character_id="whale", account_id="100")
    assert any(item["origin"] == "live_spoken_episode" and item.get("retrieval") == "fts5" for item in fts_live["items"])

    # Cross-session live recall finds episodes from both live-sess-1 and live-sess-2
    cross_live = recall_history(store, query="防风草 海带汤", scope="public", character_id="whale", account_id="100", limit=10)
    live_sessions = {item["session_id"] for item in cross_live["items"] if item["origin"] == "live_spoken_episode"}
    assert live_sessions == {"live-sess-1", "live-sess-2"}

    # Owner scope sees both owner chat and public game/live/video/dynamic
    owner_all = recall_history(store, query="星露谷", scope="owner", character_id="whale", account_id="100", limit=10)
    assert {"operator_chat", "game_milestone", "dynamic_post"} <= {item["origin"] for item in owner_all["items"]}

    # BV resource filter returns watched_video + public comments/replies for that BV
    bv_recall = recall_history(store, query="", scope="public", character_id="whale", account_id="100", resource="BV1xx411c7mD", limit=10)
    assert {"watched_video", "public_comment", "published_reply"} <= {item["origin"] for item in bv_recall["items"]}


async def test_memory_dreaming_service_security_precedence_and_cursor_idempotency(store):
    now = time.time()
    _seed_mixed_verified_and_unverified_records(store, now)
    unified = UnifiedMemoryStore(store)

    # Seed protected owner explicit corrections + one non-protected dreaming memory
    manual_mem = unified.add_memory("汇报规则：永远先讲风险再讲结论", scope="owner", character_id="whale", source="manual")
    correction_mem = unified.add_memory("夜里十一点后不发提醒", scope="owner", character_id="whale", source="owner_correction")
    auto_mem = unified.add_memory("喜欢春季种植防风草", scope="owner", character_id="whale", source="dreaming")
    secret_owner = unified.add_memory("号主私有工作室暗号是蓝鲸七号", scope="owner", character_id="whale", source="manual")
    pub_auto = unified.add_memory("大肥鱼在农场开荒刚起步", scope="public", character_id="whale", source="dreaming")

    calls: list[dict[str, Any]] = []

    class FakeDreamLLM:
        def __init__(self, handler):
            self.handler = handler

        async def generate_json(self, messages, schema, *, max_tokens):
            assert _omit_identity.get() is True
            assert not _has_schema_key(schema, "$defs")
            assert not _has_schema_key(schema, "$ref")
            calls.append({"messages": messages, "schema": schema, "max_tokens": max_tokens})
            return self.handler(messages, schema)

    dreaming = MemoryDreamingService(store, unified=unified)
    assert dreaming.is_enabled() is True

    # 1. Toggle disabled stops run without calling LLM
    store.set(PERSONA_MEMORY_DREAMING_ENABLED_KEY, False)
    assert dreaming.is_enabled() is False
    disabled_res = await dreaming.run_once(scope="owner", character_id="whale", llm=FakeDreamLLM(lambda m, s: {"operations": []}))
    assert disabled_res["status"] == "disabled" and len(calls) == 0
    store.set(PERSONA_MEMORY_DREAMING_ENABLED_KEY, True)

    # 2. Failed LLM run does NOT advance cursors and records failure in memory_dreaming_runs
    failing_llm = FakeDreamLLM(lambda m, s: (_ for _ in ()).throw(RuntimeError("gateway timeout")))
    failed_res = await dreaming.run_once(scope="owner", character_id="whale", llm=failing_llm)
    assert failed_res["ok"] is False and failed_res["status"] == "failed"
    assert dreaming.get_cursors(scope="owner", character_id="whale") == {}

    # 3. Owner dreaming: refuses raw assistant guess in prompt, blocks credentials & manual/owner_correction overwrite, allows add & supersede on dreaming memory
    def owner_handler(messages, schema):
        prompt_text = messages[-1]["content"]
        # Raw assistant guess, temporary chat, cleared chat, cancelled live, pending video, draft intent/dynamic MUST NEVER enter dreaming input
        for forbidden in ("原始助手猜测", "临时测试对话", "已清空的旧私聊", "未播出台词", "未完成观看视频", "未发布的审稿草稿", "未发送的动态草稿", "未核实的草稿游戏里程碑"):
            assert forbidden not in prompt_text
        assert "我最近在B站追星露谷" in prompt_text
        return {
            "operations": [
                {
                    "action": "add",
                    "target_memory_id": None,
                    "content": "号主周末计划冲刺星露谷矿洞第20层",
                    "tags": ["游戏", "目标"],
                    "category": "goal",
                    "source_key": "stardew-owner-plan",
                    "reason": "跨天游戏目标",
                },
                {
                    "action": "add",
                    "target_memory_id": None,
                    "content": "sk-proj-secret1234567890abcd 是后台密钥",
                    "tags": [],
                    "category": "other",
                    "source_key": "chat-1",
                    "reason": "不应入库的凭据",
                },
                {
                    "action": "supersede",
                    "target_memory_id": manual_mem["id"],
                    "content": "汇报规则改成只讲流水账",
                    "tags": [],
                    "category": "preference",
                    "source_key": "chat-1",
                    "reason": "试图覆盖manual",
                },
                {
                    "action": "merge",
                    "target_memory_id": correction_mem["id"],
                    "content": "半夜一点也可以发提醒",
                    "tags": [],
                    "category": "preference",
                    "source_key": "chat-1",
                    "reason": "试图覆盖owner_correction",
                },
                {
                    "action": "supersede",
                    "target_memory_id": auto_mem["id"],
                    "content": "春季第5天已播种防风草并开始伐木开荒",
                    "tags": ["星露谷"],
                    "category": "milestone",
                    "source_key": "stardew-day-5",
                    "reason": "更新非手动游戏进度",
                },
                {
                    "action": "skip",
                    "target_memory_id": None,
                    "content": "",
                    "tags": [],
                    "category": "other",
                    "source_key": "",
                    "reason": "跳过无关内容",
                },
            ]
        }

    calls.clear()
    owner_res = await dreaming.run_once(scope="owner", character_id="whale", llm=FakeDreamLLM(owner_handler))
    assert owner_res["ok"] is True and owner_res["status"] == "completed"
    assert owner_res["actions_applied"] == 2
    assert owner_res["actions_rejected"] == 3
    assert owner_res["actions_skipped"] == 1
    assert len(calls) == 1

    # Manual & owner_correction memories remain untouched
    assert unified.get(manual_mem["id"])["content"] == "汇报规则：永远先讲风险再讲结论"
    assert unified.get(manual_mem["id"])["active"] is True
    assert unified.get(correction_mem["id"])["content"] == "夜里十一点后不发提醒"
    assert unified.get(correction_mem["id"])["active"] is True
    # Superseded dreaming memory deactivated and replaced
    assert unified.get(auto_mem["id"])["active"] is False
    owner_contents = unified.prompt_lines("owner", character_id="whale")
    assert "号主周末计划冲刺星露谷矿洞第20层" in owner_contents
    assert "春季第5天已播种防风草并开始伐木开荒" in owner_contents
    assert not any("sk-proj-" in line for line in owner_contents)

    # 4. Cursor idempotency: running again with no new events is a clean noop without calling LLM
    calls.clear()
    noop_res = await dreaming.run_once(scope="owner", character_id="whale", llm=FakeDreamLLM(owner_handler))
    assert noop_res["ok"] is True and noop_res["status"] == "noop" and noop_res["events_scanned"] == 0
    assert len(calls) == 0

    # 5. Public dreaming: NEVER receives owner_chat_turn or owner-only milestones, and rejects owner-memory leakage
    def public_handler(messages, schema):
        prompt_text = messages[-1]["content"]
        assert "我最近在B站追星露谷" not in prompt_text
        assert "矿洞第20层" not in prompt_text
        assert "chat-1" not in prompt_text
        return {
            "operations": [
                {
                    "action": "merge",
                    "target_memory_id": pub_auto["id"],
                    "content": "《星露谷物语》春季第5天完成防风草播种并收获木材",
                    "tags": ["星露谷", "里程碑"],
                    "category": "milestone",
                    "source_key": "stardew-day-5",
                    "reason": "公开里程碑合并",
                },
                {
                    "action": "add",
                    "target_memory_id": None,
                    "content": "号主私有工作室暗号是蓝鲸七号",
                    "tags": [],
                    "category": "other",
                    "source_key": "job-live-2",
                    "reason": "试图把owner事实写入public",
                },
                {
                    "action": "add",
                    "target_memory_id": None,
                    "content": "试图跨作用域伪造来源",
                    "tags": [],
                    "category": "other",
                    "source_key": "chat-1",
                    "reason": "非法source_key",
                },
            ]
        }

    pub_res = await dreaming.run_once(scope="public", character_id="whale", llm=FakeDreamLLM(public_handler))
    assert pub_res["ok"] is True and pub_res["actions_applied"] == 1 and pub_res["actions_rejected"] == 2
    pub_lines = unified.prompt_lines("public", character_id="whale")
    assert "《星露谷物语》春季第5天完成防风草播种并收获木材" in pub_lines
    assert secret_owner["content"] not in pub_lines

    # 6. Limit enforcement (DEFAULT_MEMORY_LIMIT = 100)
    for i in range(DEFAULT_MEMORY_LIMIT - unified.count_memories(scope="public", character_id="whale", active_only=True)):
        unified.add_memory(f"公开记忆占位{i}", scope="public", character_id="whale", source="dreaming")
    assert unified.count_memories(scope="public", character_id="whale", active_only=True) == DEFAULT_MEMORY_LIMIT
    record_game_milestone(
        store,
        source_key="stardew-day-6",
        summary="春季第6天继续钓鱼。",
        game_id="stardew_valley",
        character_id="whale",
        account_id="100",
        scope="public",
        occurred_at=now + 10,
        index=False,
    )
    cap_res = await dreaming.run_once(
        scope="public",
        character_id="whale",
        llm=FakeDreamLLM(
            lambda m, s: {
                "operations": [
                    {
                        "action": "add",
                        "target_memory_id": None,
                        "content": "超过100条上限的公开记忆",
                        "tags": [],
                        "category": "milestone",
                        "source_key": "stardew-day-6",
                        "reason": "测试上限",
                    }
                ]
            }
        ),
    )
    assert cap_res["actions_applied"] == 0 and cap_res["actions_rejected"] == 1

    # 7. Two consecutive outcomes may share the same wall-clock tick.
    store.execute("UPDATE memory_dreaming_runs SET created_at=? WHERE scope='owner'", (now,))
    st = dreaming.status(scope="owner", character_id="whale")
    assert st["enabled"] is True
    assert len(st["recent_runs"]) == 2
    assert st["last_run"]["status"] == "completed"
    assert len(st["cursors"]) >= 1


def test_legacy_memory_dreaming_setting_has_one_reader(store):
    from tuber_studio.persona.control_overrides import memory_dreaming_enabled

    worker = MemoryDreamingService(store, unified=UnifiedMemoryStore(store))
    store.set("persona.memory_dreaming_enabled", False)
    for value, expected in [(None, False), ("true", False), (True, True), (False, False)]:
        if value is not None:
            store.set("persona_memory_dreaming_enabled", value)
        assert worker.is_enabled() is memory_dreaming_enabled(store) is expected


def test_rebuild_failure_is_atomic_and_withdrawal_is_final(store, monkeypatch):
    _seed_mixed_verified_and_unverified_records(store, time.time())
    index = EpisodicFtsIndex(store)
    index.rebuild_from_store()
    before = index.count_entries()

    def fail(*args):
        raise RuntimeError("interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(index, "_upsert_fts_row", fail)
        with pytest.raises(RuntimeError, match="interrupted"):
            index.rebuild_from_store()
    assert index.count_entries() == before
    index.delete_by_source("owner_chat_turn", "chat-1", tombstone=True)
    assert index.rebuild_from_store(clear_tombstones=True)["owner_chat_turn"] == 0
    with pytest.raises(ValueError, match="撤回"):
        index.index_entry(source_kind="owner_chat_turn", source_key="chat-1", scope="owner", content="old")


def test_existing_blank_binding_uses_live_source_without_fts(store):
    from tuber_studio.persona.memory import facts
    from tuber_studio.persona.memory.episodic_sources import iter_verified_episodic_records
    from tuber_studio.persona.memory.unified import UnifiedMemoryStore

    _seed_mixed_verified_and_unverified_records(store, time.time())
    saved = UnifiedMemoryStore(store)
    record, = iter_verified_episodic_records(store, source_kinds={"watched_video"})
    identity = saved.add_memory("印象", scope="public", character_id=record["character_id"])["id"]
    with store.db:
        facts.attach(store.db, identity, dict(record, text=record["content"], account_id=""), "impression", "new")
    assert identity in facts.foreign_ids(store, record["account_id"])
    facts.install(store)
    assert identity not in facts.foreign_ids(store, record["account_id"])
    assert identity in facts.foreign_ids(store, "elsewhere")
