"""Tests for full OC de-hardcoding, custom OC isolation, slim live tools, and live vs comments identity split."""

from __future__ import annotations

import json

from tuber_studio.agent.skills.remotion_assets import (
    build_aqua_video_planner_intent,
    build_fallback_aqua_scenes,
    load_whale_meme_catalog,
)
from tuber_studio.agent.skills.remotion_planner import (
    build_cinematic_fallback_scenes,
    pitch_video_ideas,
)
from tuber_studio.agent.skills.remotion_recap import OperationsRecapBrief, recap_plan_fields
from tuber_studio.core.config import ROOT
from tuber_studio.core.identity import BILIBILI_OWNER_INSTRUCTION
from tuber_studio.live.games.draw_and_guess import DrawAndGuessService
from tuber_studio.live.games.game_livestream import GameLivestreamService
from tuber_studio.operations.channels.comments.timeline import comment_thread_context
from tuber_studio.operations.kernel.inputs import RESPONSE_ACTOR_INSTRUCTION, bind_response_actors
from tuber_studio.persona.assets.gallery_search import shortlist
from tuber_studio.persona.assets.meme_harvester import passes_comment_coarse_filter
from tuber_studio.persona.context.message_builder import build_messages
from tuber_studio.persona.context.tools import (
    DrawAndGuessContextTool,
    GameStatusTool,
    LiveAmbientEnvironmentTool,
    build_default_tool_registry,
)
from tuber_studio.persona.context.tree import (
    build_base_node,
    create_context_tree,
    fork_comment_floor_branch,
    render_openai_messages,
)
from tuber_studio.persona.control_specs import sanitize_public_memory_text
from tuber_studio.persona.memory.daily import DailyMemoryService
from tuber_studio.persona.memory.relationships import (
    Relationships,
    detect_negative_sentiment,
    detect_positive_sentiment,
)
from tuber_studio.persona.self_model import (
    build_metacognitive_profile,
    build_self_model_system_message,
    render_self_model_prompt,
)

BANNED_LEGACY_STRINGS = (
    "大肥鱼",
    "Aqua",
    "小鲸鱼",
    "胖鱼",
    "白饭",
    "本鲸",
    "本鱼",
    "鱼八股",
    "呆毛",
    "鲸尾",
    "谁家的鱼",
    "小鱼干",
    "讨白饭",
    "哦鲸鲸",
)


def _xingli_card() -> dict:
    return {
        "id": "xingli",
        "name": "星璃",
        "display_name": "星璃",
        "aliases": ["小星"],
        "owner_address": "阿辰",
        "self_description": "我是天文台值班员星璃，喜欢观测流星、泡热乌龙茶，说话温和灵动。",
        "speaking_style": "自然口语短句，平时用「我」，偶尔自称「小星」。",
        "core": {
            "identity": "天文台常驻观察员星璃，陪搭档一起看视频、聊星空与日常。",
            "background": "平时守着天文台望远镜和手账本，记录夜晚的风声与视频灵感。",
            "interaction": "温和灵动地接梗，分清自己和他人，不抢第三方作者的话。",
            "traits": ["好奇心强", "观察细致"],
            "blacklist": ["星际套话", "宇宙真理"],
            "examples": [
                {"viewer": "今晚能看到流星吗？", "reply": "云层刚散开一点，小星已经架好望远镜啦。"},
            ],
        },
        "style": {
            "language": "zh",
            "min_chars": 1,
            "max_chars": 80,
            "catchphrases": ["小星"],
            "instructions": "口语自然灵动，偶尔带一句「小星」，不说脏话。",
        },
        "rules": ["不编造未观测到的天象或后台数据。"],
        "lore": [{"keywords": ["望远镜"], "text": "阳台架着一台老式折射望远镜。"}],
        "bilibili_owner": {"uid": "77001", "name": "阿辰"},
    }


def _assert_no_legacy_leaks(text: str) -> None:
    for banned in BANNED_LEGACY_STRINGS:
        assert banned not in text, f"Found leaked legacy OC string {banned!r} in:\n{text}"


def test_custom_oc_has_zero_hardcoded_leaks_across_self_model_messages_and_relationships(store):
    card = _xingli_card()
    actor = {
        "platform": "bilibili",
        "account_uid": "55001",
        "account_display_name": "星璃Official",
        "character_id": "xingli",
        "character_name": "星璃",
        "aliases": ["小星"],
    }

    assert "谁家的鱼" not in BILIBILI_OWNER_INSTRUCTION

    # 1. Self-model across all channels (Layer 0 static core + Layer 1 scene skill, zero legacy leaks in Layer 0)
    for channel in ("live", "owner_chat", "video_comment", "floor_reply", "direct_message", "dynamic"):
        profile = build_metacognitive_profile(card, channel=channel, self_actor=actor)
        prompt = render_self_model_prompt(profile, character=card)
        sys_msg = build_self_model_system_message(card, channel=channel, self_actor=actor)
        assert profile.character_name == "星璃"
        assert "星璃" in prompt and "小星" in prompt
        assert "55001" not in prompt
        _assert_no_legacy_leaks(prompt)
        if channel == "live":
            assert "直播" in sys_msg["content"]
            assert "叫我" not in prompt and "炸毛纠正" not in prompt

    # 2. Message builder across live (with gift_context + live_outcome), comment_draft, operator_chat
    live_event = {
        "event_id": "evt-gift-1",
        "platform": "bilibili",
        "room_id": "100",
        "platform_user_id": "9001",
        "display_name": "观星客",
        "type": "gift",
        "text": "送出 星光摩天轮 x2",
        "gift_context": {
            "gift_name": "星光摩天轮",
            "count": 2,
            "coins": 1000,
            "meaning": "续播加班能量",
            "effect_status": "applied",
            "effect_summary": "直播延时 +20 分钟",
        },
        "live_outcome": {"kind": "overtime_extended", "minutes": 20, "status": "applied"},
    }
    live_msgs = build_messages(card, live_event, {"tier": "ACQUAINTANCE", "stage": "认识"}, mode="live")
    live_joined = "\n".join(m["content"] for m in live_msgs)
    _assert_no_legacy_leaks(live_msgs[0]["content"])
    _assert_no_legacy_leaks("\n".join(m["content"] for m in live_msgs[2:]))
    assert "affinity" not in live_joined
    assert "gift_context" in live_joined and "星光摩天轮" in live_joined
    assert "续播加班能量" in live_joined and "直播延时 +20 分钟" in live_joined
    assert "live_outcome" in live_joined and "自由表达反应" in live_joined

    comment_msgs = build_messages(card, {"event_id": "c1", "text": "这台望远镜真帅"}, {"tier": "ACQUAINTANCE"}, mode="comment_draft")
    _assert_no_legacy_leaks(comment_msgs[0]["content"])
    _assert_no_legacy_leaks("\n".join(m["content"] for m in comment_msgs[2:]))

    chat_msgs = build_messages(card, {"event_id": "c2", "text": "早安"}, {"tier": "ACQUAINTANCE"}, mode="operator_chat")
    _assert_no_legacy_leaks(chat_msgs[0]["content"])
    _assert_no_legacy_leaks("\n".join(m["content"] for m in chat_msgs[2:]))

    # 3. Relationships: sentiment & all 6 strategy_hint tiers
    assert detect_negative_sentiment("死肥鱼") == 0
    assert detect_positive_sentiment("小鲸鱼") == 5
    for tier in ("HOSTILE", "WARY", "STRANGER", "ACQUAINTANCE", "FAMILIAR", "CLOSE"):
        _assert_no_legacy_leaks(Relationships.strategy_hint(tier))

    # 4. Control specs public memory sanitization protects active OC name/aliases dynamically
    class FakeRuntime:
        character = card

    sanitized = sanitize_public_memory_text(
        "号主真名叫张三，B站UID:12345678，星璃和小星最喜欢晴夜看流星。",
        runtime=FakeRuntime(),
    )
    assert "张三" not in sanitized and "12345678" not in sanitized
    assert "星璃" in sanitized and "小星" in sanitized


def test_remotion_and_assets_are_character_agnostic(tmp_path):
    card = _xingli_card()

    # Remotion planner intent & fallback scenes
    intent = build_aqua_video_planner_intent("self_intro", character=card)
    assert "星璃" in intent
    _assert_no_legacy_leaks(intent)

    neutral_intent = build_aqua_video_planner_intent("commentary")
    _assert_no_legacy_leaks(neutral_intent)

    _, scenes = build_fallback_aqua_scenes(
        topic="秋夜观星指南",
        style_note="轻松实拍",
        sources=[],
        max_scenes=3,
        available_memes=[],
        video_mode="self_intro",
        character=card,
    )
    _assert_no_legacy_leaks(json.dumps(scenes, ensure_ascii=False))
    assert any("星璃" in line["text"] for line in scenes[0]["lines"])

    _, cinematic = build_cinematic_fallback_scenes(
        topic="观星记录",
        style_note="",
        sources=[],
        target_scenes=4,
        duration_preset="short",
        available_memes=[],
        video_mode="self_intro",
        character=card,
    )
    _assert_no_legacy_leaks(json.dumps(cinematic, ensure_ascii=False))

    pitches = pitch_video_ideas(
        candidates=[
            {"bvid": "BV1xx411c7mD", "title": "天文摄影入门"},
            {"bvid": "BV1yy411c7mE", "title": "赤道仪校准"},
        ],
        public_memories=[],
        brief_hint="测试主题",
        character=card,
    )
    _assert_no_legacy_leaks(json.dumps(pitches, ensure_ascii=False))
    assert any("星璃" in p["title"] or "星璃" in p["visual_angle"] for p in pitches)

    # Remotion recap tags dynamic vs neutral
    brief = OperationsRecapBrief.model_validate(
        {
            "title": "本周观片复盘",
            "period_label": "12月1日至12月7日",
            "watched_videos": 3,
            "public_comments": 2,
            "public_dynamics": 1,
        }
    )
    neutral_recap = recap_plan_fields(brief)
    assert neutral_recap["tags"] == ["运营复盘", "视频盘点"]
    _assert_no_legacy_leaks(json.dumps(neutral_recap, default=str, ensure_ascii=False))

    xingli_recap = recap_plan_fields(brief, character=card)
    assert xingli_recap["tags"] == ["星璃", "小星", "运营复盘", "视频盘点"]

    # Custom OC does not implicitly pull bundled whale memes from assets/whale/memes
    assert load_whale_meme_catalog(ROOT, character_id="xingli") == []

    # Gallery search filters active OC name/aliases dynamically
    assets = [
        {"asset_id": "a1", "title": "星璃", "emotions": ["idle"], "tags": ["星璃"], "description": "", "missing": False},
        {"asset_id": "a2", "title": "望远镜开心", "emotions": ["cheerful"], "tags": ["望远镜"], "description": "架好望远镜", "missing": False},
    ]
    ranked = shortlist(assets, "小星架好望远镜了", {"text": "星璃"}, character=card)
    assert ranked[0]["asset_id"] == "a2"

    # Coarse meme filter respects custom OC keywords for long comments
    long_text = "x" * 410 + " 顺手发一张小星"
    assert passes_comment_coarse_filter(long_text, [{"kind": "image", "url": "https://i0.hdslb.com/a.png"}], character=card) is True
    assert passes_comment_coarse_filter("x" * 410 + " 大肥鱼", [{"kind": "image", "url": "https://i0.hdslb.com/a.png"}], character=card) is False


def test_comments_strict_self_channel_vs_other_creator_and_dynamic_aliases():
    card = _xingli_card()
    actor = {
        "platform": "bilibili",
        "account_uid": "55001",
        "account_display_name": "星璃Official",
        "character_id": "xingli",
        "character_name": "星璃",
        "aliases": ["小星"],
    }
    assert "self_channel" in RESPONSE_ACTOR_INSTRUCTION and "other_creator" in RESPONSE_ACTOR_INSTRUCTION

    base_thread = {
        "source": {"comment_id": "10", "author_uid": "88001", "author_name": "路人", "text": "催更啦！"},
        "root": {"comment_id": "10", "author_uid": "88001", "author_name": "路人", "text": "催更啦！"},
        "addressing": {"source_mentions": []},
    }

    # Self channel
    self_bound = bind_response_actors(
        {"video_source": {"bvid": "BV1xx411c7mD", "owner_uid": "55001", "owner": "星璃Official"}, "thread": base_thread},
        actor,
    )
    assert self_bound["channel_ownership"] == "self_channel"
    assert self_bound["actor_roles"]["channel_ownership"] == "self_channel"
    assert self_bound["actor_roles"]["self_account"]["aliases"] == ["小星"]
    assert self_bound["actor_roles"]["video_author"]["is_self"] is True

    # Other creator
    other_bound = bind_response_actors(
        {"video_source": {"bvid": "BV1xx411c7mD", "owner_uid": "99999", "owner": "其他UP"}, "thread": base_thread},
        actor,
    )
    assert other_bound["channel_ownership"] == "other_creator"
    assert other_bound["actor_roles"]["channel_ownership"] == "other_creator"
    assert other_bound["actor_roles"]["video_author"]["is_self"] is False

    # Dynamic source ownership
    dyn_self = bind_response_actors(
        {"dynamic_source": {"dynamic_id": "d1", "owner_uid": "55001"}},
        actor,
    )
    assert dyn_self["channel_ownership"] == "self_channel"
    dyn_unknown = bind_response_actors({"dynamic_source": {"dynamic_id": "d2"}}, actor)
    assert dyn_unknown["channel_ownership"] == "unknown"

    # ContextTree floor branches contrast self_channel vs other_creator without hardcoded OC names
    base = build_base_node(card, channel="video_browsing", self_actor=actor, operating_account=actor)
    tree = create_context_tree(base)

    self_branch = fork_comment_floor_branch(
        tree,
        root_id="10",
        timeline=[base_thread["source"]],
        reply_target=base_thread["source"],
        self_uid="55001",
        uploader_uid="55001",
        addressing={"conversation_nature": "general_public_comment"},
        video_author=self_bound["actor_roles"]["video_author"],
    )
    self_msgs = render_openai_messages(tree, self_branch.node_id)
    self_prompt = "\n".join(m["content"] for m in self_msgs)
    assert "self_channel" in self_prompt and "你是这条视频的 UP 主" in self_prompt
    _assert_no_legacy_leaks("\n".join(m["content"] for m in self_msgs[1:]))

    other_branch = fork_comment_floor_branch(
        tree,
        root_id="11",
        timeline=[base_thread["source"] | {"comment_id": "11"}],
        reply_target=base_thread["source"] | {"comment_id": "11"},
        self_uid="55001",
        uploader_uid="99999",
        addressing={"conversation_nature": "general_public_comment"},
        video_author=other_bound["actor_roles"]["video_author"],
    )
    other_msgs = render_openai_messages(tree, other_branch.node_id)
    other_prompt = "\n".join(m["content"] for m in other_msgs)
    assert "other_creator" in other_prompt and "第三方作者，不是你" in other_prompt and "切勿对号入座" in other_prompt
    _assert_no_legacy_leaks("\n".join(m["content"] for m in other_msgs[1:]))

    # Timeline speaker_role uses character_name (default "当前角色")
    items = [{"comment_id": "1", "thread_id": "1", "platform_user_id": "55001", "display_name": "星璃Official", "content": "你好"}]
    ctx_default = comment_thread_context(items[0], items, {"root": "1", "parent": "1"}, account_id="55001", confirmed_ids={"1"})
    assert ctx_default["timeline"][0]["speaker_role"] == "当前角色"
    ctx_named = comment_thread_context(
        items[0], items, {"root": "1", "parent": "1"}, account_id="55001", confirmed_ids={"1"}, character_name="星璃"
    )
    assert ctx_named["timeline"][0]["speaker_role"] == "星璃"


def test_default_tool_registry_omits_eager_clock_and_game_tools_and_renders_gifts(store):
    class FakeLiveSession:
        def room_context(self, event):
            return {
                "弹幕": [{"display_name": "路人", "text": "晚上好"}],
                "recent_gifts": [{"gift_name": "摩天轮", "count": 1, "coins": 500, "meaning": "加班"}],
                "活动": [],
            }

    daily_memory = DailyMemoryService(store)
    game_livestream = GameLivestreamService()
    draw_and_guess = DrawAndGuessService()
    live_session = FakeLiveSession()

    registry = build_default_tool_registry(
        daily_memory=daily_memory,
        game_livestream=game_livestream,
        draw_and_guess=draw_and_guess,
        live_session=live_session,
    )
    names = {tool.name for tool in registry.list_tools()}
    assert names == {"live_barrage_context", "recent_anecdotes", "historical_recall"}
    assert registry.get("live_ambient_environment") is None
    assert registry.get("game_status") is None
    assert registry.get("draw_guess_context") is None

    # Legacy classes remain importable for compatibility
    assert LiveAmbientEnvironmentTool is not None
    assert GameStatusTool is not None
    assert DrawAndGuessContextTool is not None

    blocks = registry.collect_context_augmentations(
        _xingli_card(),
        {"event_id": "e1", "text": "今晚播多久"},
        mode="live",
    )
    assert len(blocks) == 1
    assert "弹幕、礼物与活动" in blocks[0]["content"]
    assert "摩天轮" in blocks[0]["content"]
    assert "直播时钟" not in blocks[0]["content"]
