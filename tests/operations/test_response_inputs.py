"""One-to-one response aliases preserve original evidence and recovery boundaries."""

import copy
import json
from pathlib import Path

import pytest

from tests.support.operations_helpers import browsing as browsing
from tuber_studio.operations.kernel.inputs import (
    ResponseDecisionInput,
    bind_response_actors,
    compact_actor_context,
)
from tuber_studio.operations.kernel.models import RESPONSE_INSTRUCTION, ResponseDecision


def packet(count=2):
    return {
        "kind": "reply",
        "evidence": [
            {
                "id": f"canonical-track:segment:{i}",
                "cid": "real-cid",
                "start": i + 0.123456789,
                "end": i + 0.987654321,
                "text": f"第{i}段原文\n  空白也保留。",
            }
            for i in range(count)
        ],
        "thread": {
            "source": {"author_uid": "200", "text": "对方完整的公开问题。"},
            "items": [{"id": "source-comment", "text": "完整的楼内文字，带数字12345。"}],
        },
        "recent_public_responses": [{"text": "完整的近期回应。"}],
        "coverage": "all_available_cc",
    }


def reply(refs=()):
    return ResponseDecision(
        action="reply_public",
        reason="specific_detail",
        text="鱼鱼接住这个话题，顺着往下聊。" * 50,
        evidence_ids=list(refs),
    )


@pytest.mark.parametrize(
    ("mentioned_uid", "parent_uid", "expected"),
    [("3706944382568764", "200", ["self", "other"]), ("300", "300", ["other"]), (None, None, ["other"])],
)
def test_response_actors_keep_real_addressees_distinct_from_oc_and_source(
    mentioned_uid, parent_uid, expected
):
    source = {"comment_id": "32", "author_uid": "200", "author_name": "观众", "text": "@汐 你今天也在吗？"}
    data = packet(1)
    data["thread"] = {
        "source": source,
        "root": {"comment_id": "30", "author_uid": "300", "author_name": "汐", "text": "别人的OC"},
        "parent": {"comment_id": "31", "author_uid": parent_uid, "author_name": "汐", "text": "父评论"},
        "timeline": [{"comment_id": "31", "author_uid": parent_uid, "text": "父评论"}],
        "items": [{"comment_id": "32", "platform_user_id": "200", "content": source["text"]}],
        "addressing": {"source_mentions": [{"uid": mentioned_uid, "name": "汐"}] if mentioned_uid else []},
    }
    original = copy.deepcopy(data)
    actor = {
        "platform": "bilibili", "account_uid": "3706944382568764", "account_display_name": "我方账号",
        "character_id": "whale", "character_name": "大肥鱼",
    }
    bound = bind_response_actors(data, actor)
    assert data == original and bound["thread"]["source"] == source
    assert bound["self_actor"] == actor
    addressing = bound["thread"]["addressing"]
    assert addressing["source_relation_to_self"] == "other"
    assert [item["relation_to_self"] for item in addressing["addressed_to"]] == expected
    if mentioned_uid is None:
        assert addressing["addressed_to"] == [
            {"uid": None, "name": "汐", "relation_to_self": "other", "basis": ["plain_mention"]}
        ]
        assert addressing["is_explicitly_mentioned"] is False
    if mentioned_uid == parent_uid and mentioned_uid:
        assert addressing["addressed_to"][0]["basis"] == ["mention", "reply_parent"]
    assert bound["thread"]["root"]["relation_to_self"] == "other"
    assert bound["thread"]["items"][0]["relation_to_self"] == "other"
    assert bound["reply_target"]["text"] == source["text"]
    header, body = ResponseDecisionInput(bound).format().split("\n\n", 1)
    assert list(json.loads(header))[:2] == ["self_actor", "reply_target"]
    assert source["text"] in header and original["evidence"][0]["text"] in body
    assert "[ref:" not in body
    assert ResponseDecisionInput(bound).resolve(reply()).evidence_ids == [original["evidence"][0]["id"]]


def test_missing_account_or_parent_identity_stays_unknown_despite_matching_names():
    data = {"thread": {"source": {"author_uid": "200", "author_name": "大肥鱼", "text": "@大肥鱼"}}}
    value = bind_response_actors(data, {"account_uid": None, "character_name": "大肥鱼"})
    addressing = value["thread"]["addressing"]
    assert addressing["source_relation_to_self"] == "unknown"
    assert addressing["is_explicitly_mentioned"] is False
    assert addressing["addressed_to"][0]["uid"] is None
    assert addressing["addressed_to"][0]["basis"] == ["plain_mention"]
    assert data == {"thread": {"source": {"author_uid": "200", "author_name": "大肥鱼", "text": "@大肥鱼"}}}


@pytest.mark.parametrize("uploader,expected", [("100", "self"), ("200", "other"), (None, "unknown")])
def test_video_uploader_relation_uses_verified_uid_not_the_oc_name(uploader, expected):
    bound = bind_response_actors({"video_source": {"owner_uid": uploader, "owner": "大肥鱼"}}, {"account_uid": "100"})
    assert bound["video_source"]["uploader_relation_to_self"] == expected


async def test_video_main_reply_uses_video_material_without_unrelated_comment_floors(browsing):
    from tests.support.operations_helpers import model_packet

    row = await prepared_row(browsing)
    source_id = "11:track:0"
    material = {"metadata": {"bvid": "BV1d8pU6xEZX", "aid": 42, "title": "盐水实验", "owner_uid": "200", "owner": "盐水实验室", "parts": [{"cid": "11"}]},
                "coverage": "all_available_cc", "parts": [{"cid": "11", "segments": [{"id": source_id, "text": "加盐后鸡蛋浮起来了。", "start": 0, "end": 3}]}]}
    context = {"source": {"comment_id": "99", "author_uid": "300", "text": "另一楼的私聊口号与未发送台词"},
               "target": {"bvid": "BV1d8pU6xEZX", "oid": "42"}, "items": [{"content": "另一楼的私聊口号与未发送台词"}]}
    captured = []

    async def generate(messages, schema, *, max_tokens):
        captured.append(model_packet(messages[-1]["content"]))
        return ResponseDecision(action="reply_public", reason="specific_detail", explanation="想聊鸡蛋浮起来的细节", text="盐水还能托住鸡蛋，鱼鱼想试试。", video_preference="like", preference_reason="这个实验挺有意思").model_dump()

    browsing.runtime.operation_llm.generate_json = generate
    result = await browsing.decisions._response(row, material, context, {source_id}, "top_level", {"lock_wait_seconds": 0}, video_actions=True)
    assert "另一楼的私聊口号" not in json.dumps(captured, ensure_ascii=False)
    assert captured[0]["video_source"]["title"] == "盐水实验"
    assert captured[0]["video_source"]["uploader_relation_to_self"] == "other"
    assert "reply_target" not in captured[0] and "source" not in captured[0]["thread"]
    assert result.evidence_ids == [source_id] and not browsing.adapter.sent


async def test_live_response_packet_binds_current_account_before_reference_formatting(browsing):
    from tuber_studio.infra.platforms.bilibili.account import PROFILE_CACHE_KEY, signature

    row = await prepared_row(browsing)
    browsing.store.set(PROFILE_CACHE_KEY, {
        "format": 1, "credential_signature": signature(browsing.bilibili_account.credentials),
        "profile": {"uid": "100", "name": "已核验账号名"}, "checked_at": 1,
    })
    data = packet(1)
    data["thread"]["source"]["comment_id"] = "30"
    data["thread"]["addressing"] = {"source_mentions": [{"uid": "300", "name": "汐"}]}
    calls = []

    async def generate(messages, schema, *, max_tokens):
        calls.append(copy.deepcopy(messages))
        return reply().model_dump()

    browsing.runtime.operation_llm.generate_json = generate
    result = await browsing.decisions._model(
        row, ResponseDecision, data, RESPONSE_INSTRUCTION, {"lock_wait_seconds": 0}
    )
    header = json.loads(calls[0][-1]["content"].removeprefix("公开来源材料：").split("\n\n")[0])
    assert {key: header["self_actor"][key] for key in (
        "platform", "account_uid", "account_display_name", "character_id", "character_name",
    )} == {
        "platform": "bilibili", "account_uid": "100", "account_display_name": "已核验账号名",
        "character_id": row["character_id"], "character_name": browsing.runtime.character["name"],
    }
    from tuber_studio.core.identity import captured_identity

    assert captured_identity(calls[0]) == header["self_actor"] == result._generation_identity
    generation = browsing.runtime.continuations.get(result._generation_id)
    assert generation["binding"]["self_identity"] == result._generation_identity
    assert "_generation_id" not in result.model_dump() and "_generation_identity" not in result.model_dump()
    assert header["self_actor"]["character_version"] == row["character_version"]
    assert header["self_actor"]["account_bio"] is None
    assert header["reply_target"]["addressed_to"][0]["relation_to_self"] == "other"
    assert [message["role"] for message in calls[0]] == ["system", "system", "user"]
    instruction = calls[0][1]["content"]
    assert "reply_target 是当前发言人" in instruction
    assert all(term not in instruction for term in ("提及鉴权", "严禁", "冒认"))
    assert result.evidence_ids == [data["evidence"][0]["id"]]
    assert not browsing.adapter.sent


@pytest.mark.parametrize("case", json.loads(
    (Path(__file__).resolve().parents[1] / "fixtures/browsing_reply_participants_20261107.json").read_text(encoding="utf-8")
)["cases"], ids=lambda case: case["case_id"])
def test_real_public_thread_mentions_remain_third_party_in_response_input(case):
    from tuber_studio.core.models import content_hash
    from tuber_studio.infra.platforms.bilibili.client import BilibiliAdapter
    from tuber_studio.operations.channels.comments.timeline import comment_thread_context

    raw = case["platform_response"]
    items = [BilibiliAdapter._comment(raw["root"])] + [
        BilibiliAdapter._comment(item) for item in raw["replies"]
    ]
    source = next(item for item in items if item["comment_id"] == case["expected_source"]["comment_id"])
    context = comment_thread_context(source, items, case["target"])
    data = {"thread": context, "evidence": [], "allowed_evidence_ids": ["public:" + source["comment_id"]]}
    bound = bind_response_actors(data, {
        "platform": "bilibili", "account_uid": case["actor"]["uid"],
        "account_display_name": case["actor"]["name"], "character_id": "whale", "character_name": "大肥鱼",
    })
    assert context["source"] == case["expected_source"]
    assert content_hash(bound["thread"]["source"]) == case["source_hash"]
    mentioned = [entry for entry in bound["reply_target"]["addressed_to"] if "mention" in entry["basis"]]
    assert [entry["uid"] for entry in mentioned] == [entry["uid"] for entry in case["expected_mentions"]]
    assert all(entry["relation_to_self"] == "other" for entry in mentioned)
    wire = ResponseDecisionInput(bound).format()
    header = json.loads(wire.split("\n\n")[0])
    assert "items" not in header["thread"]
    for ref_key in ("text_ref", "quote_ref", "public_text_ref", "evidence_ref"):
        assert ref_key not in wire
    assert header["reply_target"]["text"] == source["content"]
    assert source["content"] in header["reply_target"]["text"]
    assert bound["thread"] == bind_response_actors(data, bound["self_actor"])["thread"]


def test_compact_thread_preserves_each_other_comment_once_without_synthetic_ref_keys():
    source = {"comment_id": "2", "author_uid": "200", "text": "当前评论的原文"}
    root = {"comment_id": "1", "author_uid": "300", "text": "根楼的完整原文"}
    rows = [root, source] + [
        {"comment_id": str(index), "platform_user_id": "400", "content": f"后续原文第{index}条"}
        for index in range(3, 14)
    ]
    bound = bind_response_actors({
        "thread": {"source": source, "root": root, "parent": root,
                   "timeline": rows[:8], "items": rows, "public_text": source["text"]},
    }, {"account_uid": "100"})
    original = copy.deepcopy(bound)
    compact = compact_actor_context(bound)
    assert bound == original
    assert "items" not in compact["thread"] and "public_text" not in compact["thread"]
    serialized = json.dumps(compact, ensure_ascii=False)
    for ref_key in ("text_ref", "evidence_ref", "public_text_ref", "quote_ref"):
        assert ref_key not in serialized
    for row in rows:
        assert (row.get("text") or row["content"]) in serialized
    assert compact_actor_context(compact) == compact


def test_compact_public_experience_retains_clean_quote_without_quote_ref():
    source = {"comment_id": "2", "author_uid": "200", "text": "观众正在吐槽我刚才接错话"}
    reference = {"bvid": "BV1RLH367EQN", "thread_id": "1", "comment_id": "2", "quote": source["text"]}
    bound = bind_response_actors({
        "thread": {"source": source, "root": source, "items": [source]},
        "own_public_experiences": [{"public_sources": [reference]}],
    }, {"account_uid": "100"})
    original = copy.deepcopy(bound)
    compact = compact_actor_context(bound)
    citation = compact["own_public_experiences"][0]["public_sources"][0]
    assert citation == reference and "quote_ref" not in citation
    assert bound == original


@pytest.mark.parametrize("audience,lookup", [("reply", False), ("reply", True), ("third_party", False)])
async def test_video_comment_uses_cached_video_only_after_quoting_the_request(
    browsing, monkeypatch, audience, lookup
):
    from tests.support.operations_helpers import BV

    row = await prepared_row(browsing)
    key, material = await browsing._prepare_evidence(BV, row["config"])
    # Native mentions of this account already carry the work on the first turn.
    directed = audience == "third_party"
    parent = {"comment_id": "500", "thread_id": "500", "platform_user_id": row["account_id"],
              "display_name": "汐", "content": "鸡蛋在水里浮起来了"}
    source = {
        "comment_id": "501", "thread_id": "501" if directed else "500",
        "parent_comment_id": None if directed else "500", "parent_verified": True,
        "platform_user_id": "200", "display_name": "观众", "content": ("@汐 " if directed else "") + "视频里鸡蛋浮起来是加了什么？",
        "mentions": [{"uid": "300", "name": "汐"}] if directed else [],
    }
    calls = []

    async def generate(messages, schema, *, max_tokens):
        calls.append(copy.deepcopy(messages))
        content = messages[-1]["content"]
        assert "当前评论原文：" in content and source["content"] in content
        assert "[ref:" not in content
        actions = {b["properties"]["action"]["enum"][0] for b in schema["oneOf"]}
        if len(calls) == 1:
            header = json.loads(content.removeprefix("公开来源材料：").split("\n\n", 1)[0])
            assert "available_actions" not in header["thread"]["interaction"]
            assert "reply_public" in actions and "reply" not in actions
            assert "加盐之后" not in content and "title" not in header["video_source"]
            assert header["actor_roles"]["video_author"] == {
                "uid": "200", "name": "盐水实验室", "is_self": False,
            }
            assert "read_more" in actions
            if lookup:
                return {"action": "read_more", "reason": "insufficient_evidence", "explanation": "核查视频中的步骤",
                        "source_quote": "鸡蛋浮起来是加了什么", "evidence_ids": []}
        else:
            assert "read_more" not in actions
            assert "video_lookup_quote" in content
            assert content.rindex("当前评论原文") > content.index("加盐之后")
        return {
            "action": "reply_public", "reason": "specific_detail", "explanation": "接观众问鸡蛋的事",
            "text": "加了盐，鸡蛋就浮起来啦。" if lookup else "你指的是鸡蛋浮起来前刚倒下去的东西吗？",
        }

    async def read_reply(target):
        assert target["parent"] == source["comment_id"]
        return {"author_uid": "200", "text": source["content"]}

    browsing.runtime.operation_llm.generate_json = generate
    monkeypatch.setattr(browsing.adapter, "read_video_reply", read_reply, raising=False)
    result = await browsing.decisions._reply_to_video_comment(
        row, material, key, {segment["id"] for segment in browsing._segments(material)},
        source, [source] if directed else [parent, source], {"lock_wait_seconds": 0},
    )
    if audience == "third_party":
        assert result is None and not calls and not browsing.adapter.sent
        return
    expected = {"11:0", "public:501"} if lookup else {"public:501"}
    assert len(calls) == (2 if lookup else 1) and set(result["evidence"]) == expected
    assert result["material_keys"] == [key] and not browsing.adapter.sent
    browsing.review(result["id"], "approve")
    sent = await browsing.publish(result["id"])
    assert sent["status"] == "published" and set(sent["evidence"]) == expected
    assert browsing.adapter.sent == [(result["target"], result["text"])]


async def test_comment_response_discards_video_material_from_a_different_post(browsing):
    from tests.support.operations_helpers import BV, model_packet

    row = await prepared_row(browsing)
    _, material = await browsing._prepare_evidence(BV, row["config"])
    source = {"comment_id": "501", "author_uid": "321", "author_name": "观众", "text": "这个题材有趣"}
    captures = []

    async def generate(messages, schema, *, max_tokens):
        captures.append(model_packet(messages[-1]["content"]))
        return {"action": "skip", "reason": "no_interest", "explanation": "暂时略过", "text": ""}

    browsing.runtime.operation_llm.generate_json = generate
    await browsing.decisions._response(
        row, material, {"source": source, "target": {"bvid": "BV1Ab411c7mz", "oid": "100"}},
        {"11:0"}, "reply_public", {"lock_wait_seconds": 0},
    )
    assert captures[0]["reply_target"]["author_uid"] == "321"
    assert "video_source" not in captures[0] and not captures[0].get("comment_video_available")
    assert not browsing.adapter.sent


@pytest.mark.parametrize("readable", [False, True])
async def test_automatic_comment_uses_search_receipt_to_gate_publication(browsing, monkeypatch, readable):
    from tuber_studio.infra.web_client import fetch as web_fetch

    row = await prepared_row(browsing)
    monkeypatch.setattr(browsing.runtime.operation_llm, "supports_operation_web_fetch", True, raising=False)
    queries = []

    async def discover(query):
        queries.append(query)
        return ["https://example.org/docs"] if readable else []

    async def read(url):
        return {"url": url, "title": "工具手册", "excerpt": "导出只支持单声道。", "truncated": False}

    async def generate(messages, schema, *, max_tokens):
        if not queries:
            return {"web_search": ["工具 单声道导出"], "source_quote": "能导出单声道吗"}
        assert ("导出只支持单声道" in messages[-1]["content"]) == readable
        return {"action": "reply_public", "reason": "specific_detail", "explanation": "回答导出格式",
                "text": "它支持单声道导出。"}

    monkeypatch.setattr(web_fetch, "search_public_web", discover)
    monkeypatch.setattr(web_fetch, "fetch_excerpt", read)
    monkeypatch.setattr(browsing.runtime.operation_llm, "generate_json", generate)
    context = {"source": {"comment_id": "501", "author_uid": "200", "text": "请问这工具能导出单声道吗？"},
               "target": {"oid": "900", "root": "501", "parent": "501"}}
    value = await browsing.decisions._response(row, None, context, {"public:501"}, "reply_public",
                                               {"lock_wait_seconds": 0})
    task = browsing.runtime.continuations.get(value._generation_id)
    assert task["state"] == ("completed" if readable else "awaiting_review")
    step, = [item for item in task["revisions"] if item["phase"] == "web_fetch"]
    assert step["context"]["tool"] == "web_search"
    assert step["status"] == ("ok" if readable else "unavailable")
    assert not browsing.adapter.sent


async def test_response_recalls_own_public_incident_from_this_floor_without_keyword_trigger(browsing):
    from tests.support.operations_helpers import BV

    row = await prepared_row(browsing)
    char = browsing.runtime.character
    memory = browsing.runtime.daily_memory
    for root, incident in (("501", "this-floor"), ("601", "other-floor")):
        memory.record_public_incident(char["id"], char["version"],
            incident_key=incident, highlight_date="2026-11-07", headline="认错了说话对象",
            anecdote="我把别人喊朋友的评论误接成在叫自己，后来核对了公开原楼。",
            public_sources=[{"bvid": BV, "thread_id": root, "comment_id": root, "quote": "公开原话"}],
            tags=["大肥鱼"])
    data = {"kind": "reply_public", "evidence": [], "allowed_evidence_ids": ["public:502"],
            "thread": {"source": {"comment_id": "502", "author_uid": "200", "text": "哈哈"},
                       "target": {"bvid": BV, "root": "501", "parent": "502"}}}
    _, messages, _ = browsing.decisions._model_input(row, ResponseDecision, data, RESPONSE_INSTRUCTION)
    header = json.loads(messages[-1]["content"].removeprefix("公开来源材料：").split("\n\n")[0])
    assert [item["incident_key"] for item in header["own_public_experiences"]] == ["this-floor"]
    assert header["own_public_experiences"][0]["fictional"] is False


def test_response_presentation_keeps_all_text_thread_recent_and_exact_times():
    data = packet()
    original = copy.deepcopy(data)
    view = ResponseDecisionInput(data)
    header, body = view.format().split("\n\n", 1)
    parsed_header = json.loads(header)
    assert {k: v for k, v in parsed_header.items() if k != "thread"} == {
        k: v for k, v in original.items() if k not in {"evidence", "allowed_evidence_ids", "thread"}
    }
    assert "items" not in parsed_header["thread"]
    assert original["thread"]["items"][0]["text"] in json.dumps(parsed_header["thread"], ensure_ascii=False)
    for segment in original["evidence"]:
        assert segment["text"] in body
        assert segment["id"] not in body and segment["cid"] not in body
        assert str(segment["start"]) in body and str(segment["end"]) in body
    assert "[ref:" not in body
    assert body.count("材料1") == 1 and len(view.references) == 2
    assert view.references[0].source() == original["evidence"][0]
    fresh = view.references[0].source()
    fresh["text"] = "mutated copy"
    data["evidence"][0]["id"] = "mutated original"
    data["thread"]["source"]["text"] = "mutated thread"
    assert view.references[0].source() == original["evidence"][0]
    assert json.loads(view.format().split("\n\n")[0])["thread"] == parsed_header["thread"]
    bound = view.resolve(reply())
    assert bound.evidence_ids == [s["id"] for s in original["evidence"]]
    assert bound.text == reply().text


def test_all_29_segments_retained_in_python_provenance_without_ref_aliases():
    data = packet(29)
    view = ResponseDecisionInput(data)
    assert len(view.references) == 29
    assert "[ref:" not in view.format()
    result = view.resolve(reply())
    assert len(result.evidence_ids) == 29 and result.evidence_ids == [s["id"] for s in data["evidence"]]


def test_canonical_ids_remain_internal_without_wire_ref_aliases():
    first = packet()
    first["evidence"][0]["id"] = "r1"
    view = ResponseDecisionInput(first)
    assert [ref.canonical_id for ref in view.references] == ["r1", first["evidence"][1]["id"]]
    assert "[ref:" not in view.format()
    assert view.resolve(reply(), provenance=["r1"]).evidence_ids == ["r1"]
    another = ResponseDecisionInput(packet())
    assert another.resolve(reply()).evidence_ids == ["canonical-track:segment:0", "canonical-track:segment:1"]


def test_public_text_reference_is_bound_without_inventing_video_segments():
    data = {
        "kind": "reply",
        "evidence": [],
        "thread": {"source": {"text": "完整文字动态", "author_uid": "200"}},
        "allowed_evidence_ids": ["public:123"],
        "recent_public_responses": [],
        "coverage": "public_text",
    }
    view = ResponseDecisionInput(data)
    assert "[ref:" not in view.format()
    assert "public:123" not in view.format()
    assert view.references[0].source() is None
    assert view.resolve(reply()).evidence_ids == ["public:123"]
    skip = ResponseDecision(action="skip", reason="no_interest", evidence_ids=[])
    assert view.resolve(skip) == skip


def test_current_comment_text_is_readable_without_ref_prefix_or_losing_thread_context():
    source = {"comment_id": "322901117856", "author_uid": "200", "text": "钱给够能肘赢360吗？\n  原来的空白也保留。"}
    data = {"kind": "reply_public", "evidence": [], "thread": {"source": source, "root": source},
            "allowed_evidence_ids": ["public:" + source["comment_id"]], "coverage": "public_text"}
    before = copy.deepcopy(data)
    view = ResponseDecisionInput(data)
    header, body = view.format().split("\n\n", 1)
    assert body == "当前评论原文：\n" + source["text"]
    assert json.loads(header)["thread"] == before["thread"]
    assert data == before and view.references[0].source() is None
    assert view.resolve(reply()).evidence_ids == ["public:" + source["comment_id"]]


@pytest.mark.parametrize("change", [{"start": -1}, {"end": False}, {"start": 9, "end": 1}, {"text": None}])
def test_invalid_source_records_are_rejected_before_model_generation(change):
    data = packet()
    data["evidence"][0].update(change)
    with pytest.raises(ValueError):
        ResponseDecisionInput(data)


async def prepared_row(browsing):
    await browsing.preflight(for_automation=False)
    row, _ = browsing.repo.create_round("100", browsing.runtime.character, browsing.policy(), 0, True)
    return row


async def test_leaked_ref_in_speech_is_invalid_without_an_automatic_repair_call(browsing):
    from tuber_studio.operations.kernel.generation import GenerationInvalid

    browsing.store.set("browsing_policy", browsing.policy() | {"max_output_tokens": 32768})
    row = await prepared_row(browsing)
    data = packet(1)
    calls = []
    bad = reply().model_copy(update={"text": "先看[ref:1]这段。"}).model_dump()

    async def generate(messages, schema, *, max_tokens):
        calls.append((schema["title"], copy.deepcopy(messages), copy.deepcopy(schema)))
        return bad

    browsing.runtime.operation_llm.generate_json = generate
    with pytest.raises(GenerationInvalid):
        await browsing.decisions._model(
            row, ResponseDecision, data, RESPONSE_INSTRUCTION, {"lock_wait_seconds": 0}
        )
    assert [title for title, _, _ in calls] == ["ResponseDecision"]
    for title, messages, schema in calls:
        if title == "ResponseDecision":
            assert "[ref:1|" not in messages[2]["content"] and data["evidence"][0]["id"] not in messages[2]["content"]
            assert "$defs" not in schema
            assert all("evidence_ids" not in b["properties"] for b in schema["oneOf"] if "action" in b["properties"])
    saved = browsing.store.one("SELECT id FROM operation_continuations WHERE channel='generation.browsing'")
    episode = browsing.runtime.continuations.get(saved["id"])
    assert episode["binding"]["input_format"] == ResponseDecisionInput.FORMAT_VERSION
    assert episode["state"] == "invalid" and episode["original_output"] == bad
    assert any("ref:N" in str(step["feedback"]) for step in episode["revisions"])
    assert not browsing.adapter.sent and not browsing.intents()


async def test_format_version_change_does_not_reuse_previous_wire_checkpoint(browsing, monkeypatch):
    row = await prepared_row(browsing)
    data = packet(1)
    calls = []

    async def generate(messages, schema, *, max_tokens):
        calls.append(schema["title"])
        return reply().model_dump()

    browsing.runtime.operation_llm.generate_json = generate
    first = await browsing.decisions._model(
        row, ResponseDecision, data, RESPONSE_INSTRUCTION, {"lock_wait_seconds": 0}
    )
    first_capacity = browsing.decisions._capacity_signature(row["config"])
    first_format = ResponseDecisionInput.FORMAT_VERSION
    monkeypatch.setattr(ResponseDecisionInput, "FORMAT_VERSION", "test-response-v2")
    assert browsing.decisions._capacity_signature(row["config"]) != first_capacity
    second = await browsing.decisions._model(
        row, ResponseDecision, data, RESPONSE_INSTRUCTION, {"lock_wait_seconds": 0}
    )
    assert calls == ["ResponseDecision", "ResponseDecision"] and first.model_dump() == second.model_dump()
    assert first._generation_id != second._generation_id
    episodes = [
        browsing.runtime.continuations.get(r["id"])
        for r in browsing.store.all(
            "SELECT id FROM operation_continuations WHERE channel='generation.browsing'"
        )
    ]
    assert {r["binding"]["input_format"] for r in episodes} == {
        first_format,
        "test-response-v2",
    }
    assert all(r["current_output"]["evidence_ids"] == [] for r in episodes)
    assert first.evidence_ids == [data["evidence"][0]["id"]]
    assert not browsing.adapter.sent


def test_actor_roles_and_response_instruction_isolate_video_author_and_third_party():
    data = {
        "video_source": {"bvid": "BV1d8pU6xEZX", "owner_uid": "888", "owner": "二创UP主"},
        "thread": {
            "source": {"comment_id": "2", "author_uid": "200", "author_name": "观众甲", "text": "这个大肥鱼是本人吗"},
            "parent": {"comment_id": "1", "author_uid": "888", "author_name": "二创UP主", "text": "这是动画同人"},
            "root": {"comment_id": "1", "author_uid": "888", "author_name": "二创UP主", "text": "这是动画同人"},
        },
    }
    bound = bind_response_actors(data, {"account_uid": "100", "character_name": "小鲸鱼"})
    roles = bound["actor_roles"]
    assert roles["self_account"]["uid"] == "100"
    assert roles["video_author"] == {"uid": "888", "name": "二创UP主", "is_self": False}
    assert roles["current_speaker"] == {"uid": "200", "name": "观众甲", "is_self": False}
    assert roles["replying_to"] == {"comment_id": "1", "uid": "888", "name": "二创UP主", "is_self": False}
    assert "评论接对方的原话" in RESPONSE_INSTRUCTION
    assert "灵魂生命" not in RESPONSE_INSTRUCTION and "禁止顺着瞎捧迎合" not in RESPONSE_INSTRUCTION


async def test_top_level_and_comment_reply_allow_web_search_without_source_quote(browsing, monkeypatch):
    from tuber_studio.infra.web_client import fetch as web_fetch

    row = await prepared_row(browsing)
    monkeypatch.setattr(browsing.runtime.operation_llm, "supports_operation_web_fetch", True, raising=False)
    queries = []

    async def discover(query):
        queries.append(query)
        return ["https://example.org/news"]

    async def read(url):
        return {"url": url, "title": "快讯", "excerpt": "传闻已被官方辟谣。", "truncated": False}

    async def generate(messages, schema, *, max_tokens):
        if not queries:
            actions = [b.get("required") for b in schema.get("oneOf", [])]
            assert ["web_search"] in actions
            return {"web_search": ["Jensen 离职 重返"]}
        assert "传闻已被官方辟谣" in messages[-1]["content"]
        return ResponseDecision(
            action="reply_public",
            reason="specific_detail",
            explanation="核实传闻后再评论",
            text="刚才查了公开新闻，这事早辟谣了，别听风就是雨。",
            video_preference="neutral",
            preference_reason="核对消息真伪",
        ).model_dump()

    monkeypatch.setattr(web_fetch, "search_public_web", discover)
    monkeypatch.setattr(web_fetch, "fetch_excerpt", read)
    monkeypatch.setattr(browsing.runtime.operation_llm, "generate_json", generate)

    material = {
        "metadata": {"bvid": "BV1d8pU6xEZX", "aid": 42, "title": "热点快报", "owner_uid": "200", "owner": "UP", "parts": [{"cid": "11"}]},
        "coverage": "all_available_cc",
        "parts": [{"cid": "11", "segments": [{"id": "11:0", "text": "有人说某大佬昨晚离职今天又回来。", "start": 0, "end": 4}]}],
    }
    res = await browsing.decisions._response(
        row, material, {"target": {"bvid": "BV1d8pU6xEZX", "oid": "42"}}, {"11:0"}, "top_level",
        {"lock_wait_seconds": 0}, video_actions=True,
    )
    assert queries == ["Jensen 离职 重返"]
    assert "辟谣" in res.text


def test_low_context_comment_filter_skips_noise_and_keeps_direct_replies():
    from tuber_studio.operations.channels.comments.scanner import low_context_skip_reason

    assert low_context_skip_reason("@路人甲 [doge]") is not None
    assert low_context_skip_reason("[妙啊]   [吃瓜]") is not None
    assert low_context_skip_reason("哈哈") is not None
    assert low_context_skip_reason("666") is not None
    assert low_context_skip_reason("确实") is not None
    assert low_context_skip_reason("哈哈", is_direct_to_self=True) is None
    assert low_context_skip_reason("@小鲸鱼 [doge]", mentions=[{"uid": "100", "name": "小鲸鱼"}], self_uid="100") is None
    assert low_context_skip_reason("这个算法的时间复杂度是多少？") is None


async def test_discrete_relationship_no_affinity_and_post_turn_observer_dispatch(runtime, store, monkeypatch):
    runtime.store.set("browsing_policy", {"autonomous_window": {"enabled": False}})
    runtime.operations.configure({"enabled": True}, account_id="100", character=runtime.character)
    import asyncio
    import json
    from types import SimpleNamespace

    from tests.support.operations_helpers import ControlledPlatform
    from tuber_studio.core.models import OperationReply, ResponsesConfig
    from tuber_studio.infra.inference.responses_provider import ResponseTurn
    from tuber_studio.infra.platforms.bilibili.account import BilibiliAccount
    from tuber_studio.operations.channels.comments import Comments
    from tuber_studio.operations.channels.comments.turns import generate_native_comment_reply
    from tuber_studio.operations.channels.direct_messages import DirectMessages
    from tuber_studio.operations.kernel.browsing_turns import _build_browsing_tree

    class _FakeObserverProvider:
        def __init__(self):
            self.calls = []

        async def generate_json(self, messages, schema, *, max_tokens):
            self.calls.append((messages, schema, max_tokens))
            return {
                "events": [
                    {"event_type": "WARM_ACKNOWLEDGEMENT", "confidence": 0.92, "evidence": "Thanked reply."}
                ],
                "candidate_beliefs": [],
            }

    obs_provider = _FakeObserverProvider()
    runtime.persona_runtime.observer._provider = obs_provider

    # 1. _build_browsing_tree strips raw affinity and keeps discrete tier/stage/strategy_hint
    browsing_stub = SimpleNamespace(store=store, runtime=runtime, policy=lambda: {"business_timezone": "Asia/Taipei"})
    engine_stub = SimpleNamespace(
        browsing=browsing_stub,
        _channel=lambda name: {
            "resource_key": lambda tgt: "BV1rel",
            "confirmed_bot_comment_ids": lambda *a: set(),
            "model_comment_materials": lambda mats: mats,
        }[name],
    )
    tree, branch_id = _build_browsing_tree(
        engine_stub,
        {"id": "r1", "account_id": "100", "character_id": runtime.character["id"]},
        character=runtime.character,
        bound={"self_actor": {"account_uid": "100"}},
        material=None,
        context={
            "target": {"root": "10", "bvid": "BV1rel"},
            "source": {"comment_id": "11", "author_uid": "200", "author_name": "观众", "text": "你好"},
            "items": [],
            "confirmed_relationship": {
                "affinity": 75,
                "tier": "FAMILIAR",
                "stage": "熟悉",
                "strategy_hint": "像老友般松弛接梗",
            },
        },
        kind="reply_public",
        recent=[],
        comment_materials=[],
        allow_public=True,
        allow_comment_like=False,
        dynamic_source=None,
        video_actions=False,
    )
    branch_text = json.dumps([m for m in tree.get(branch_id).messages], ensure_ascii=False)
    assert "FAMILIAR" in branch_text
    assert "affinity" not in branch_text
    assert "75" not in branch_text

    # 2. comments/turns.py omits affinity and dispatches observer.schedule_post_turn
    comments = Comments(runtime.settings, store, runtime, BilibiliAccount(runtime.settings, store))
    try:
        class _FakeResp:
            config = ResponsesConfig(base_url="https://api.example.com/v1", model="test", max_output_tokens=1024)

            async def create(self, *args, **kwargs):
                return ResponseTurn("resp_c1", (), "谢谢你来逛评论区呀！", {"id": "resp_c1"})

        monkeypatch.setattr(runtime, "operation_responses", _FakeResp(), raising=False)
        store.execute(
            "INSERT INTO comments(platform,video_id,thread_id,parent_comment_id,comment_id,platform_user_id,"
            "display_name,content,category,created_at,imported_at) VALUES('bilibili','BV1rel','10',NULL,'11','200','观众','谢谢分享','normal',1,1)"
        )
        row = store.one("SELECT * FROM comments WHERE comment_id='11'")
        reply, _ = await generate_native_comment_reply(
            comments,
            row,
            runtime.character,
            {"event_id": "comment:11", "text": "谢谢分享"},
            {"affinity": 75, "tier": "FAMILIAR", "stage": "熟悉", "strategy_hint": "像老友般松弛接梗"},
            "100",
        )
        assert reply is not None and reply.spoken_text == "谢谢你来逛评论区呀！"
        await asyncio.gather(*list(runtime.persona_runtime.observer._pending_tasks), return_exceptions=True)
        assert len(obs_provider.calls) == 1
        assert runtime.persona_runtime.affect.get_snapshot(f"100:{runtime.character['id']}:bilibili:200").valence > 0.0
    finally:
        await comments.close()
        await comments.account.close()

    # 3. direct_messages/drafter.py dispatches observer.schedule_post_turn after completed DM generation
    dm = DirectMessages(runtime.settings, store, runtime, comments, ControlledPlatform())
    await dm.configure({"enabled": True})
    try:
        msg_id = dm.ingest(
            {
                "message_id": "dm_obs_1",
                "account_id": "100",
                "platform_user_id": "201",
                "display_name": "听众",
                "text": "今天多亏有你陪我聊",
                "timestamp": 100.0,
            }
        )[0]
        draft_id = dm.enqueue("message", msg_id, account_id="100", schedule=False)

        async def fake_gen(scope, character, event, relationship, mode="direct_message"):
            return OperationReply(spoken_text="我也一直在这里呀。", reply_to=[event["event_id"]]), {"output": {}}

        monkeypatch.setattr(runtime, "generate_reply", fake_gen)
        await dm._generate(draft_id, automatic=False)
        await asyncio.gather(*list(runtime.persona_runtime.observer._pending_tasks), return_exceptions=True)
        assert len(obs_provider.calls) == 2
        assert runtime.persona_runtime.affect.get_snapshot(f"100:{runtime.character['id']}:bilibili:201").valence > 0.0
    finally:
        await dm.close()
