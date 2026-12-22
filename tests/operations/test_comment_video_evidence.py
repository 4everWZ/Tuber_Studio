"""Source-scoped floor excerpts, read claims and audience copy."""

import pytest

from tests.support.operations_helpers import BV, prepared_row
from tests.support.operations_helpers import browsing as browsing
from tuber_studio.core.text import comment_body_issue
from tuber_studio.operations.kernel.comment_evidence import (
    comment_material,
    comment_video_context,
    contribution_review_materials,
    viewing_issue,
)


def _material():
    return {
        "metadata": {"bvid": BV, "parts": [{"cid": 11}, {"cid": 22}]},
        "coverage": "all_available_cc",
        "parts": [
            {"cid": 11, "segments": [{"id": "a", "start": 64, "end": 66, "text": "无关分P也有海盐"}]},
            {"cid": 22, "asr": True, "segments": [
                {"id": "b", "start": 64, "end": 66, "text": "这次放的是海盐"},
                {"id": "c", "start": 90, "end": 94, "text": "其他时间提到海盐"},
            ]},
            {"cid": 22, "visual": True, "segments": [
                {"id": "d", "start": 65, "end": 65, "text": "镜头里手指捏着蓝色小勺"},
            ]},
        ],
    }


def _thread(text, bvid=BV):
    return {
        "target": {"bvid": bvid, "oid": "42", "root": "501", "parent": "501"},
        "addressing": {"source_mentions": [{"uid": "100", "name": "本账号"}]},
        "source": {"comment_id": "501", "author_uid": "321", "author_name": "观众", "text": text},
    }


def test_small_shared_timeline_keeps_adjacent_dialogue_only_within_read_range():
    segments = [
        {"id": str(i), "start": i, "end": i + 1, "text": f"第{i}条"}
        for i in range(32)
    ]
    material = _material()
    material["parts"] = [{"cid": 11, "segments": segments}]
    thread = _thread("@本账号") | {"work_invitation": True}
    permitted = {s["id"] for s in segments if s["id"] != "9"}
    spans = comment_video_context(material, thread, permitted)["segments"]
    assert [s["id"] for s in spans] == [str(i) for i in range(32) if i != 9]
    assert contribution_review_materials(spans, [])["video_segments"] == spans
    assert not comment_video_context(material, _thread("@本账号"), permitted)["segments"]

    for item in segments:
        item["text"] += "海水" * 140
    spans = comment_video_context(material, thread, permitted)["segments"]
    assert len(spans) == 12 and all(s["id"] in permitted for s in spans)
    assert [s["start"] for s in spans] == sorted(s["start"] for s in spans)
    assert spans[-1]["id"] == "31"


def test_excerpts_preserve_source_kind_part_cid_and_exact_times():
    material = _material()
    thread = _thread("P2 01:05 是海盐吗？")
    video = comment_video_context(material, thread, quote="是海盐吗")
    assert video["scope"] == "excerpts"
    assert video["segments"] == [
        {"id": "b", "start": 64, "end": 66, "cid": "22", "part": 2,
         "text": "这次放的是海盐", "source_label": "P2 音频转写"},
        {"id": "d", "start": 65, "end": 65, "cid": "22", "part": 2,
         "text": "镜头里手指捏着蓝色小勺", "source_label": "P2 画面观察"},
    ]
    filtered = comment_material(material, thread, {"b"})
    assert comment_video_context(filtered, thread)["segments"] == video["segments"][:1]
    assert material == _material()
    assert comment_video_context(material, thread, set())["scope"] == "comment_only"
    assert comment_video_context(material, thread, quote="鸡蛋")["segments"] == []
    assert comment_video_context(material, _thread("P2 01:05 海盐", "other"))["segments"] == []
    assert comment_video_context(material, _thread("P3 01:05 海盐"))["segments"] == []
    assert comment_video_context(material, _thread("P2 05:00 海盐"))["segments"] == []
    assert comment_video_context(material, _thread("猫猫"))["segments"] == []


def test_viewing_claims_are_distinct_from_quoted_words_or_a_question():
    video = comment_video_context(None, _thread("这里拍的是哪儿？"))
    assert viewing_issue("这个视频我看过，海边。", video)
    assert viewing_issue("刚看完这期，是在海边拍的。", video)
    assert not viewing_issue("你说的“我看过这个视频”指的是前一集吗？", video)
    assert not viewing_issue("看评论猜是海边？", video)
    assert not viewing_issue("我看了这条评论。", video)
    assert not viewing_issue("我看过这段。", video, video_tool_read=True)
    assert viewing_issue("我从头到尾看完了。", video, video_tool_read=True)


def test_optional_contribution_anchor_is_limited_to_shown_material_or_a_successful_tool_read():
    from tuber_studio.operations.kernel.comment_evidence import matches_comment_evidence

    thread = _thread("P2 01:05 是海盐吗？")
    video = comment_video_context(_material(), thread)
    for ref in ("", "是海盐吗", "public:501", "这次放的是海盐", "b", "P2 01:04"):
        assert matches_comment_evidence(ref, thread, video)
    for ref in ("a", "P1 01:05", "public:301", "其他时间提到海盐", "提到了食用油"):
        assert not matches_comment_evidence(ref, thread, video)
    assert matches_comment_evidence("c", thread, video, extra=[{"id": "c"}])
    assert matches_comment_evidence("动态中的原句", thread, {"bvid": None})


@pytest.mark.parametrize("anchor,valid", [
    ("d", False), ("评论者想确认加的是什么盐", False), ("是海盐吗", True), ("", True),
])
async def test_structured_floor_keeps_an_unverified_claim_out_of_interaction_history(browsing, anchor, valid):
    from tuber_studio.operations.kernel.generation import GenerationInvalid

    row = await prepared_row(browsing)
    original = {"action": "reply_public", "reason": "specific_detail", "explanation": "说明细节",
                "text": "你是在问加进去的盐是什么种类吧。", "interaction": {"novelty": True, "evidence": anchor}}
    calls = []

    async def generate(messages, schema, *, max_tokens):
        calls.append(messages)
        assert any("没有精确引用就留空" in m["content"] and "概述和观点填 contribution" in m["content"] for m in messages)
        branch = next(b for b in schema["oneOf"] if b["properties"]["action"]["enum"] == ["reply_public"])
        assert "不填概述" in branch["properties"]["interaction"]["properties"]["evidence"]["description"]
        return original

    browsing.runtime.operation_llm.generate_json = generate
    response = browsing.decisions._response(
        row, _material(), _thread("P2 01:05 是海盐吗？"), {"b", "d"}, "reply_public", {"lock_wait_seconds": 0},
    )
    if valid:
        decision = await response
        assert browsing.runtime.continuations.get(decision._generation_id)["state"] == "completed"
    else:
        with pytest.raises(GenerationInvalid, match="依据无法") as failure:
            await response
        audit = browsing.runtime.continuations.get(failure.value.continuation["id"])
        assert audit["state"] == "invalid" and original["text"] in str(audit["original_output"])
    assert len(calls) == 1
    assert not browsing.adapter.sent


@pytest.mark.parametrize("body", [
    "鸡蛋飘起来了。\n操作说明：已完成点赞和收藏。",
    "鸡蛋飘起来了。已提交主评，等待回执。",
    "工作汇报：这条先不发。",
])
def test_comment_body_reports_are_diagnosed_but_literal_quotes_are_allowed(body):
    assert "操作说明" in comment_body_issue(body)
    assert not comment_body_issue(f"他举的例子是“{body}”")
    assert not comment_body_issue("实验讲得很清楚，已点赞收藏！")


@pytest.mark.parametrize("read_more", [False, True])
async def test_structured_floor_binds_only_read_excerpts_and_reviews_unsupported_claims(browsing, read_more):
    row = await prepared_row(browsing)
    requests = []

    async def generate(messages, schema, *, max_tokens):
        requests.append(messages[-1]["content"])
        if read_more and len(requests) == 1:
            return {"action": "read_more", "reason": "insufficient_evidence", "explanation": "核实放了什么",
                    "source_quote": "海盐吗"}
        return {"action": "reply_public", "reason": "specific_detail", "explanation": "接住对方的问题",
                "text": "我看过这段，是海盐。", "evidence_ids": ["a", "unseen"]}

    browsing.runtime.operation_llm.generate_json = generate
    result = await browsing.decisions._response(
        row, _material(), _thread("P2 01:05 是海盐吗？"), {"a", "b", "c"}, "reply_public", {"lock_wait_seconds": 0},
    )
    assert "这次放的是海盐" not in requests[0] and "comment_only" in requests[0]
    assert len(requests) == (2 if read_more else 1)
    audit = browsing.runtime.continuations.get(result._generation_id)
    if read_more:
        assert "P2 音频转写" in requests[-1] and "这次放的是海盐" in requests[-1]
        assert "无关分P" not in requests[-1] and "其他时间" not in requests[-1] and "蓝色小勺" not in requests[-1]
        assert result.evidence_ids == ["public:501", "b"]
        assert audit["state"] == "completed"
    else:
        assert result.evidence_ids == ["public:501"]
        assert audit["state"] == "awaiting_review" and "未读到" in audit["feedback"]["message"]
        assert result.text == "我看过这段，是海盐。"
    assert not browsing.adapter.sent
