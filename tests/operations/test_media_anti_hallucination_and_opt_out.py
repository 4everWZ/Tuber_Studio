"""Tests for M4 Unreadable Media / Share-Card Anti-Hallucination & Audience Self-Service Opt-Out."""

from __future__ import annotations

import time
from types import SimpleNamespace

from tuber_studio.infra.platforms.bilibili.account import BilibiliAccount
from tuber_studio.infra.platforms.bilibili.messages import parse_dm_history_row
from tuber_studio.operations.channels.comments import Comments
from tuber_studio.operations.channels.comments.materials import (
    has_unavailable_comment_materials,
    model_comment_materials,
    prepare_comment_materials,
)
from tuber_studio.operations.channels.direct_messages import DirectMessages
from tuber_studio.operations.inbox.opt_out import apply_direct_comment_opt_out
from tuber_studio.operations.kernel.browsing_turns import _build_browsing_tree
from tuber_studio.operations.kernel.models import BrowsingPolicy
from tuber_studio.persona.context.temporal import MEDIA_ANTI_HALLUCINATION_CUE
from tuber_studio.persona.context.tree import (
    build_base_node,
    create_context_tree,
    fork_dm_session_branch,
    render_openai_messages,
)
from tuber_studio.persona.memory.relationships import detect_memory_opt_out_command


class _FakeDMAdapter:
    def __init__(self, rows):
        self.rows = rows

    async def sessions(self):
        return "900", ["123"]

    async def history(self, uid):
        return self.rows

    async def close(self):
        pass


class _UnavailableCommentAdapter:
    async def read_comment_article(self, article_id):
        raise ValueError("文章不可读")


def test_parse_dm_history_row_handles_image_share_card_and_filters_ignored():
    img = parse_dm_history_row(
        {"receiver_type": 1, "msg_status": 0, "msg_type": 2, "content": '{"url":"https://img/a.jpg"}'}
    )
    assert img is not None
    assert img["text"] == "[图片消息·当前无法查看画面]"
    assert img["media_unreadable"] is True

    card = parse_dm_history_row(
        {"receiver_type": 1, "msg_status": 0, "msg_type": 6, "content": '{"title":"一个分享视频"}'}
    )
    assert card is not None
    assert card["text"] == "[分享卡片·当前无法读取正文]"
    assert card["media_unreadable"] is True

    assert parse_dm_history_row({"receiver_type": 2, "msg_status": 0, "msg_type": 2, "content": "{}"}) is None
    assert parse_dm_history_row({"receiver_type": 1, "msg_status": 1, "msg_type": 2, "content": "{}"}) is None
    assert parse_dm_history_row({"receiver_type": 1, "msg_status": 0, "msg_type": 10, "content": "{}"}) is None


async def test_dm_sync_persists_image_and_share_card_placeholders_and_injects_anti_hallucination(runtime, settings, store):
    now = int(time.time())
    adapter = _FakeDMAdapter(
        [
            {
                "sender_uid": 123,
                "receiver_id": 900,
                "receiver_type": 1,
                "msg_type": 2,
                "msg_status": 0,
                "msg_key": "101",
                "msg_seqno": 101,
                "timestamp": now,
                "content": '{"url":"https://example.com/pic.png"}',
            },
            {
                "sender_uid": 123,
                "receiver_id": 900,
                "receiver_type": 1,
                "msg_type": 6,
                "msg_status": 0,
                "msg_key": "102",
                "msg_seqno": 102,
                "timestamp": now + 1,
                "content": '{"title":"某分享卡片"}',
            },
            # Group / recalled / system messages must still be ignored
            {
                "sender_uid": 123,
                "receiver_id": 900,
                "receiver_type": 2,
                "msg_type": 2,
                "msg_status": 0,
                "msg_key": "103",
                "msg_seqno": 103,
                "timestamp": now + 2,
                "content": "{}",
            },
            {
                "sender_uid": 123,
                "receiver_id": 900,
                "receiver_type": 1,
                "msg_type": 2,
                "msg_status": 1,
                "msg_key": "104",
                "msg_seqno": 104,
                "timestamp": now + 3,
                "content": "{}",
            },
            {
                "sender_uid": 900,
                "receiver_id": 123,
                "receiver_type": 1,
                "msg_type": 1,
                "msg_status": 0,
                "msg_key": "105",
                "msg_seqno": 105,
                "timestamp": now + 4,
                "content": '{"content":"self"}',
            },
        ]
    )
    comments = Comments(settings, store, runtime, BilibiliAccount(settings, store))
    dm = DirectMessages(settings, store, runtime, comments, adapter)
    await dm.configure({"enabled": True})
    try:
        res = await dm.sync()
        assert res["imported"] == 2
        rows = store.all("SELECT id, message_id, content, metadata FROM dm_inbox ORDER BY id ASC")
        assert [r["content"] for r in rows] == [
            "[图片消息·当前无法查看画面]",
            "[分享卡片·当前无法读取正文]",
        ]
        assert '"media_unreadable": true' in rows[0]["metadata"].lower()
        assert '"media_unreadable": true' in rows[1]["metadata"].lower()

        draft_id = dm.enqueue("message", rows[1]["id"], schedule=False)
        draft = store.one("SELECT * FROM dm_drafts WHERE id=?", (draft_id,))
        event = dm._event(draft, runtime.character)
        assert event["media_unreadable"] is True
        assert any(item.get("media_unreadable") for item in event["conversation"])

        base = build_base_node(runtime.character, channel="direct_message", memories_in_user=True)
        tree = create_context_tree(base)
        branch = fork_dm_session_branch(
            tree,
            peer_uid="123",
            peer_name="来信观众",
            conversation=event["conversation"],
            unreadable_media=bool(event.get("media_unreadable")),
        )
        msgs = render_openai_messages(tree, branch.node_id)
        assert any("媒体不可读：仅依字幕/文本回应，勿臆测画面。" in m["content"] for m in msgs)
        assert MEDIA_ANTI_HALLUCINATION_CUE  # temporal constant remains exported for compatibility
    finally:
        await dm.close()


async def test_unavailable_comment_materials_and_empty_forwarded_dynamic_inject_anti_hallucination(runtime, store):
    browsing = SimpleNamespace(
        adapter=_UnavailableCommentAdapter(),
        visual_provider=None,
        store=store,
        runtime=runtime,
        policy=lambda: {"business_timezone": "Asia/Taipei"},
        _read=lambda fn, *a: fn(*a),
    )
    materials = await prepare_comment_materials(
        browsing,
        {"parent": "c1", "bvid": "BV1test"},
        {"comment_id": "c1", "attachments": [{"kind": "article", "article_id": "123456"}]},
    )
    assert has_unavailable_comment_materials(materials) is True
    # Existing model_comment_materials schema remains unchanged.
    assert model_comment_materials(materials) == [{"kind": "article", "status": "unavailable"}]

    fake_engine = SimpleNamespace(
        browsing=browsing,
        _channel=lambda name: {
            "resource_key": lambda t: "BV1test",
            "confirmed_bot_comment_ids": lambda *a: set(),
            "model_comment_materials": model_comment_materials,
        }[name],
    )
    tree, branch_id = _build_browsing_tree(
        fake_engine,
        {"account_id": "900", "character_id": runtime.character["id"]},
        character=runtime.character,
        bound={"self_actor": {"account_uid": "900"}},
        material=None,
        context={
            "target": {"bvid": "BV1test", "root": "c1"},
            "source": {"comment_id": "c1", "author_uid": "200", "author_name": "观众", "text": "你看这篇文章了吗"},
            "timeline": [],
        },
        kind="reply_public",
        recent=[],
        comment_materials=materials,
        allow_public=True,
        allow_comment_like=False,
        dynamic_source=None,
        video_actions=False,
    )
    msgs = render_openai_messages(tree, branch_id)
    assert any("媒体不可读：仅依字幕/文本回应，勿臆测画面。" in m["content"] for m in msgs)

    # Forwarded dynamic card lacking body text must also inject the anti-hallucination cue.
    dyn_tree, dyn_branch = _build_browsing_tree(
        fake_engine,
        {"account_id": "900", "character_id": runtime.character["id"]},
        character=runtime.character,
        bound={"self_actor": {"account_uid": "900"}},
        material=None,
        context={"target": {}},
        kind="reply_public",
        recent=[],
        comment_materials=[],
        allow_public=True,
        allow_comment_like=False,
        dynamic_source={"dynamic_id": "d99", "text": "转发动态", "forwarded_card": {"id": "orig1", "text": ""}},
        video_actions=False,
    )
    dyn_msgs = render_openai_messages(dyn_tree, dyn_branch)
    assert any(MEDIA_ANTI_HALLUCINATION_CUE in m["content"] for m in dyn_msgs)


def test_detect_memory_opt_out_command_and_apply_opt_out_with_receipts_intact(runtime, store):
    assert detect_memory_opt_out_command("忘了我吧") == "forget"
    assert detect_memory_opt_out_command("@星宝 清除对我的记忆！") == "forget"
    assert detect_memory_opt_out_command("请别记住我") == "forget"
    assert detect_memory_opt_out_command("重新记住我吧") == "remember"
    assert detect_memory_opt_out_command("恢复记住我") == "remember"

    # Quoted or indirect third-party talk must be ignored.
    assert detect_memory_opt_out_command("「忘了我吧」") is None
    assert detect_memory_opt_out_command("他说忘了我吧") is None
    assert detect_memory_opt_out_command("如果有人说清除对我的记忆怎么办") is None
    assert detect_memory_opt_out_command("今天吃午饭了吗") is None

    assert BrowsingPolicy().audience_self_forget_enabled is True
    char_id = runtime.character["id"]
    rels = runtime.relationships
    rels.observe(char_id, "bilibili", "555", "阿呆", "src:1", "超喜欢你的节目！", account_id="900", delta=40)
    assert rels.state_for(char_id, "bilibili", "555", account_id="900").axes.trust > 0.0

    # Create a receipt row to ensure opt-out never deletes receipts/audit tables.
    with store.db:
        store.db.execute(
            "INSERT INTO account_writes(token,account_id,character_id,character_version,intent,channel,"
            "recipient,automatic,epoch,status,started_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            ("tok-keep-1", "900", char_id, 1, "intent:keep", "comments", "BV1xx", 1, 1, "published", 100.0),
        )

    # Third-party comment must NOT trigger opt-out via apply_direct_comment_opt_out.
    browsing_stub = SimpleNamespace(runtime=runtime)
    third_party_res = apply_direct_comment_opt_out(
        browsing_stub,
        {"account_id": "900", "character_id": char_id},
        {
            "target": {"bvid": "BV1xx", "root": "c1", "parent": "c0"},
            "source": {"comment_id": "c2", "author_uid": "555", "text": "@路人甲 忘了我吧"},
            "addressing": {"source_mentions": [{"uid": "888", "name": "路人甲"}]},
            "parent": {"comment_id": "c0", "author_uid": "888", "text": "嗨"},
            "resource_type": "video",
            "resource_author_uid": "777",
        },
        {"comment_id": "c2", "author_uid": "555", "text": "@路人甲 忘了我吧"},
        canonical="intent:tp",
        character=runtime.character,
        config={"audience_self_forget_enabled": True},
        social_lookup=None,
        trusted_uids=(),
    )
    assert third_party_res is None
    assert rels.state_for(char_id, "bilibili", "555", account_id="900").axes.trust > 0.0

    # Direct interaction with self MUST apply opt-out, clear affinity, and preserve receipts & audit metadata.
    direct_res = apply_direct_comment_opt_out(
        browsing_stub,
        {"account_id": "900", "character_id": char_id},
        {
            "target": {"bvid": "BV1xx", "root": "c1", "parent": "c1"},
            "source": {"comment_id": "c3", "author_uid": "555", "text": "@Bot 忘了我吧"},
            "addressing": {"source_mentions": [{"uid": "900", "name": "Bot"}]},
            "parent": {"comment_id": "c1", "author_uid": "900", "text": "你好呀"},
            "resource_type": "video",
            "resource_author_uid": "900",
        },
        {"comment_id": "c3", "author_uid": "555", "text": "@Bot 忘了我吧"},
        canonical="intent:forget",
        character=runtime.character,
        config={"audience_self_forget_enabled": True},
        social_lookup=None,
        trusted_uids=(),
    )
    assert direct_res == "forget"
    assert rels.view(char_id, "bilibili", "555", account_id="900") == {}
    prof = rels.profile("900", char_id, "bilibili", "555")
    assert prof["personalization_enabled"] is False
    assert prof["tier"] == "STRANGER" and prof["verified_sessions"] == 0
    assert rels.state_for(char_id, "bilibili", "555", account_id="900").axes.trust == 0.0
    assert prof["opt_out_source_id"] == "intent:forget"
    assert prof["opt_out_quote"] == "@Bot 忘了我吧"
    assert store.one("SELECT status FROM account_writes WHERE token='tok-keep-1'")["status"] == "published"

    # Subsequent observe while opted-out is a no-op until "remember" restores personalization.
    assert rels.observe(char_id, "bilibili", "555", "阿呆", "src:2", "又来逛啦", account_id="900", delta=15) == {}
    rels.apply_audience_opt_out("900", char_id, "bilibili", "555", enabled=True, source_id="intent:remember", quote="重新记住我")
    restored = rels.observe(char_id, "bilibili", "555", "阿呆", "src:3", "回来啦", account_id="900", delta=12)
    assert restored["tier"] == "STRANGER"
    assert rels.state_for(char_id, "bilibili", "555", account_id="900").axes.trust > 0.0
