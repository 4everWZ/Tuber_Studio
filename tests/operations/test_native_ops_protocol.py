"""End-to-end Phase A tests for native ContextTree multi-turn, OpenAI Responses tools, and boundary isolation."""

from __future__ import annotations

import asyncio
import json
import socket
import time

import httpx
import pytest

from tests.support.operations_helpers import BV  # noqa: F401
from tests.support.operations_helpers import browsing as browsing
from tuber_studio.infra.inference.responses_provider import ResponsesClient
from tuber_studio.operations.channels.comments.turns import generate_native_comment_reply
from tuber_studio.operations.channels.direct_messages.turns import generate_native_dm_reply
from tuber_studio.operations.channels.dynamics.turns import (
    evaluate_native_dynamic,
    revise_native_dynamic_caption,
)
from tuber_studio.operations.kernel.continuations import working_record
from tuber_studio.operations.kernel.l2_bridge import (
    build_base_node,
    create_context_tree,
    fork_comment_floor_branch,
    fork_dm_session_branch,
    render_openai_messages,
)
from tuber_studio.operations.kernel.tools import (
    ALL_OPERATION_TOOL_NAMES,
    OperationToolSession,
    detect_internal_protocol_leak,
    operation_tool_definitions,
    sanitize_spoken_text,
    validate_spoken_output,
)
from tuber_studio.persona.memory.recall import recall_history as l2_recall_history
from tuber_studio.persona.memory.unified import UnifiedMemoryStore


def _resp_msg(resp_id: str, text: str) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "id": resp_id,
            "status": "completed",
            "output": [{"type": "message", "content": [{"type": "output_text", "text": text}]}],
            "usage": {"input_tokens": 30, "output_tokens": 12},
        },
    )


def _resp_calls(resp_id: str, calls: list[tuple[str, str, dict]]) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "id": resp_id,
            "status": "completed",
            "output": [
                {
                    "type": "function_call",
                    "call_id": call_id,
                    "name": name,
                    "arguments": json.dumps(args, ensure_ascii=False),
                }
                for call_id, name, args in calls
            ],
            "usage": {"input_tokens": 30, "output_tokens": 18},
        },
    )


async def _attach_responses(runtime, settings, handler):
    client = ResponsesClient(settings.responses_config, "test-key")
    await client.client.aclose()

    def gateway(request):
        path = request.url.path
        if path.endswith("/models"):
            return httpx.Response(200, json={"data": [{"id": client.config.model, "max_model_len": 131072}]})
        if path.endswith("/responses/prompt_tokens"):
            return httpx.Response(200, json={"count": max(30, len(request.content) // 4)})
        return handler(request)

    client.client = httpx.AsyncClient(base_url="http://offline.invalid/v1/", transport=httpx.MockTransport(gateway))
    runtime.operation_responses = client
    return client


async def _prepared_row(browsing):
    await browsing.preflight(for_automation=False)
    row, _ = browsing.repo.create_round("100", browsing.runtime.character, browsing.policy(), 0, True)
    return row


def _sample_material(count: int = 1, *, long_text: bool = False):
    segs = [
        {
            "id": f"11:{i}",
            "cid": "11",
            "start": float(i * 10),
            "end": float(i * 10 + 10),
            "text": (f"第{i}段盐水让鸡蛋浮起来。" + ("科普实验细节" * 160 if long_text else "")),
        }
        for i in range(count)
    ]
    return {
        "metadata": {
            "bvid": BV,
            "aid": 42,
            "title": "盐水实验",
            "owner_uid": "200",
            "owner": "盐水实验室",
            "description": "加盐后密度变大 https://example.org/salt",
            "parts": [{"cid": "11", "title": "第一P", "duration": count * 10}],
        },
        "coverage": "all_available_cc",
        "parts": [{"cid": "11", "segments": segs}],
    }


@pytest.mark.parametrize("native", [True, False])
@pytest.mark.parametrize("source,text,contribution,novel", [
    ("盐水里的鸡蛋能浮起来！", "用同一颗蛋先测清水再测盐水，就能排除蛋的差别。", "用同一颗蛋排除个体差异", True),
    ("盐水里的鸡蛋能浮起来！", "这段好有意思！", "", False),
    ("打散这招我试过，放凉了真不结块，不过白醋和食用油就别加了，光白米饭就够香",
     "打散放凉不结块是真香，白醋油就别祸害白饭了，本鱼觉得光白米饭就够香。", "赞同做法并说出自己的口味", False),
    ("打散是为了散热均匀放凉不结块，第二条炒饭才能粒粒分明，打散我认，白醋油就免了",
     "打散这步我认，散热均匀确实不容易结块。白醋油就免了吧，米饭还是得先保住热白饭的正经味儿。", "保住米饭原来的味道", False),
    ("标题写12GB就能跑，往下看最小量化207G、还得48G内存，这显存更像入场券吧。",
     "我也笑死，12GB只是入场券，207G硬盘加48G内存才是真门槛。", "实际运行门槛比标题高", False),
    ("1214是不是过拟合？一个简单任务1017只要10分钟搞定，它干了快半小时了",
     "我看这都替它急了，10分钟的活磨了快半小时，1214这是过拟合，还是把自己绕晕了？", "换个角度猜是不是自己绕晕了", False),
    ("标题写12GB就能跑，往下看最小量化207G、还得48G内存，这显存更像入场券吧。",
     "12GB只是入场券，207G硬盘加48G内存也不够，第二次加载会额外占用16G缓存。", "二次加载要额外16G", True),
    ("打散是为了散热均匀放凉不结块，第二条炒饭才能粒粒分明，打散我认，白醋油就免了",
     "打散放凉不结块，白醋油就免了。我家的饭勺已经递交了梳子岗位的转岗申请。", "饭勺想转岗当梳子", True),
    ("旋律很洗脑，画风也可爱，就是弹幕的谐音梗有点太密了",
     "洗脑这点我认，旋律一响脑子就自动循环了。画风也挺戳人的，就是弹幕谐音梗确实太密集，追着看都累。",
     "认同旋律洗脑和画风戳人，同时附和弹幕谐音梗密度过高", False),
    ("那首歌居然有MV，跳舞的还是原唱，可爱是可爱，就是日文谐音，我就当没听见。",
     "MV还有跳舞版啊，跳得还挺认真。日文谐音真有点扎耳朵，我也选择性耳聋，装没听见。",
     "顺着日文谐音装没听见的梗接话", False),
    ("谐音梗整成MV，弹幕还考据国籍，笑死",
     "谐音梗都配上MV了，弹幕居然开始认真考据国籍，笑点和严谨度同时在线。",
     "顺着谐音梗MV与弹幕考据国籍的反差轻度接梗", False),
    ("日区作者用水獭形象还挺罕见的",
     "国内满地都是水獭，跑去日区居然还是稀有款了。", "吐槽国内常见、日区反而稀有", True),
    ("谐音梗整成MV，弹幕还考据国籍，笑死",
     "谐音梗都配上MV了，弹幕还考据国籍。我倒回去看了两遍，发现角落的护照是猫爪盖的章。",
     "角落的护照盖着猫爪印", True),
], ids=["new", "empty", "agreement", "opinion", "reorder", "question", "measurement", "joke",
        "padded-recap", "aside-recap", "rephrased-recap", "contrast", "new-visual-joke"])
async def test_public_comment_needs_an_independent_point(browsing, monkeypatch, native, source, text, contribution, novel):
    from tuber_studio.operations.channels.comments.timeline import comment_thread_context

    row = await _prepared_row(browsing)
    item = {"comment_id": "601", "platform_user_id": "300", "content": source}
    target = {"bvid": BV, "oid": "42", "root": "601", "parent": "601"}
    context = comment_thread_context(item, [item], target)
    # An optimistic annotation cannot turn a reshuffle of the source into an independent point.
    signals = {"contribution": contribution, "novelty": True, "relevant": True,
               "emotion_changed": True, "evidence": "public:601"} if contribution else {}
    payloads = []

    async def independent_review(runtime, data):
        assert data["source_text"] == source and data["candidate_reply"] == text
        return {"supported": novel, "reason": "判断原稿是否有独立补充"}
    monkeypatch.setitem(browsing.decisions.channels, "generate_contribution_review", independent_review)

    def native_reply(request):
        packet = json.loads(request.content)
        payloads.append(json.dumps(packet["input"], ensure_ascii=False))
        tool = next(tool for tool in packet["tools"] if tool["name"] == "submit_comment_reply")
        assert "novelty" in tool["description"] and "contribution" in tool["description"]
        return _resp_calls("c1", [("call_1", "submit_comment_reply", {"content": text, "interaction": signals})])

    async def structured_reply(messages, schema, **kwargs):
        payloads.append(messages[-1]["content"])
        assert "contribution" in json.dumps(schema)
        assert any("novelty" in m["content"] and "contribution" in m["content"] for m in messages)
        return {"action": "reply_public", "reason": "specific_detail", "text": text,
                "explanation": "针对实验", "interaction": signals}

    if native:
        client = await _attach_responses(browsing.runtime, browsing.settings, native_reply)
    else:
        monkeypatch.setattr(browsing.runtime.operation_llm, "generate_json", structured_reply)
    try:
        decision = await browsing.decisions._response(
            row, _sample_material(), context, {"public:601", "11:0"}, "reply_public", {"lock_wait_seconds": 0},
        )
    finally:
        if native:
            await client.close()
    assert len(payloads) == 1 and "participation" in payloads[0] and "discussion" in payloads[0]
    assert "available_actions" not in payloads[0]  # Internal verbs conflict with both wire protocols.
    assert decision.action == ("reply_public" if novel else "skip")
    if novel:
        assert decision.interaction.contribution == signals["contribution"]
        assert decision.text == text
    assert not browsing.adapter.sent


@pytest.mark.parametrize("native", [True, False])
async def test_both_comment_model_paths_share_independent_contribution_review(browsing, monkeypatch, native):
    from tuber_studio.operations.channels.comments.timeline import comment_thread_context

    row = await _prepared_row(browsing)
    source = "今天又把提示词写成了随机掷骰子，结果选中了第三行"
    text = "骰子还挺会挑行数的，要不看看提示词下一次结果"
    signals = {"contribution": "提示词骰子挑行数", "novelty": True, "relevant": True}
    item = {"comment_id": "601", "platform_user_id": "300", "content": source}
    context = comment_thread_context(item, [item], {"bvid": BV, "oid": "42", "root": "601", "parent": "601"})
    reviewed = []

    async def independent_review(runtime, data):
        reviewed.append(data)
        return {"supported": False, "reason": "只改写了同一个骰子笑话"}

    monkeypatch.setitem(browsing.decisions.channels, "generate_contribution_review", independent_review)
    if native:
        client = await _attach_responses(browsing.runtime, browsing.settings, lambda request: _resp_calls(
            "c1", [("call_1", "submit_comment_reply", {"content": text, "interaction": signals})]))
    else:
        async def generate(messages, schema, **kwargs):
            return {"action": "reply_public", "reason": "specific_detail", "text": text,
                    "explanation": "想接骰子梗", "interaction": signals}
        monkeypatch.setattr(browsing.runtime.operation_llm, "generate_json", generate)
    try:
        result = await browsing.decisions._response(row, _sample_material(), context,
                                                   {"public:601"}, "reply_public", {"lock_wait_seconds": 0})
        assert result.action == "skip" and result.explanation == "只改写了同一个骰子笑话"
        assert len(reviewed) == 1 and reviewed[0]["source_text"] == source and reviewed[0]["candidate_reply"] == text
        assert not browsing.adapter.sent
    finally:
        if native:
            await client.close()


@pytest.mark.parametrize("native", [True, False])
async def test_public_floor_closes_without_signals_and_reopens_for_questions(browsing, monkeypatch, native):
    from tests.support.operations_helpers import authorize
    from tuber_studio.operations.channels.comments.timeline import comment_thread_context
    from tuber_studio.persona.interaction import Interaction

    await authorize(browsing)
    await browsing.preflight(for_automation=False)
    character = browsing.runtime.character
    row, _ = browsing.repo.create_round(
        "100", character, browsing.effective() | {"decision_max_tokens": 1024},
        browsing.operations.policy()["epoch"], False,
    )
    calls = []

    def plain_text(request):
        calls.append(json.loads(request.content)["input"])
        return _resp_msg("reply", reply)

    async def structured(messages, schema, **kwargs):
        calls.append(messages)
        return {"action": "reply_public", "text": reply, "reason": "light_interaction", "explanation": "接话"}

    if native:
        client = await _attach_responses(browsing.runtime, browsing.settings, plain_text)
    else:
        monkeypatch.setattr(browsing.runtime.operation_llm, "generate_json", structured)
    parent = {"comment_id": "501", "platform_user_id": "100", "content": "风扇吹凉了饭。"}
    try:
        for event, text, reply, action in (
            ("601", "哦", "好啊，那下次再聊。", "skip"),
            ("602", "就是白饭配冷风啦。", "再吹可就冻成冰了。", "skip"),
            ("603", "对了，风扇用几伏的？", "这台是十二伏。", "reply_public"),
        ):
            item = {"comment_id": event, "thread_id": "501", "parent_comment_id": "501",
                    "platform_user_id": "300", "content": text}
            target = {"bvid": BV, "oid": "42", "root": "501", "parent": event}
            response = await browsing.decisions._response(
                row, None, comment_thread_context(item, [parent, item], target), {"public:" + event},
                "reply_public", {"lock_wait_seconds": 0},
            )
            assert response.action == action
    finally:
        if native:
            await client.close()
    question, echo, first = Interaction(browsing.store).records("100", character["id"])
    assert question.reopened and question.pending
    assert echo.action == first.action == "silence"
    assert len(calls) == 3 and not browsing.adapter.sent


def test_tool_definitions_and_post_guard_enforce_zero_citation_protocol():
    tools = operation_tool_definitions(format="responses")
    assert [t["name"] for t in tools] == list(ALL_OPERATION_TOOL_NAMES)
    assert "inspect_self_appearance" in ALL_OPERATION_TOOL_NAMES
    assert len(tools) == 11

    assert sanitize_spoken_text("<think>internal reasoning</think>这就是盐水实验的浮力原理！") == "这就是盐水实验的浮力原理！"
    assert validate_spoken_output("<|im_start|>今天海底的水草也摇晃得很好看。", kind="dynamic") == "今天海底的水草也摇晃得很好看。"

    for bad in (
        "先看[ref:0]这一段",
        "注意这里(指 ref:1)",
        "前面ref:12说过",
        "看[e1|00:00]字幕",
        '{"action": "reply_public", "text": "你好"}',
        '{"text": "包了一层JSON"}',
    ):
        assert detect_internal_protocol_leak(bad) is not None
        with pytest.raises(ValueError):
            validate_spoken_output(bad, kind="reply_public")

    for allowed in ("DeepSeek R1 这代效果挺稳", "R84 这款键盘手感怎么样", "pref:84_model"):
        assert detect_internal_protocol_leak(allowed) is None
        assert validate_spoken_output(allowed, kind="reply_public") == allowed


async def test_responses_payload_has_zero_citation_ceremony_and_exposes_all_8_tools(browsing):
    captured: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/responses")
        body = json.loads(request.content)
        captured.append(body)
        return _resp_msg("resp_1", "<think>内部判断</think>原来加盐后浮力变大，鸡蛋才会慢慢飘上来。")

    client = await _attach_responses(browsing.runtime, browsing.settings, handler)
    try:
        row = await _prepared_row(browsing)
        material = _sample_material(1)
        decision = await browsing.decisions._response(
            row,
            material,
            {"target": {"bvid": BV, "oid": "42"}},
            {"11:0"},
            "top_level",
            {"lock_wait_seconds": 0},
            video_actions=True,
        )
    finally:
        await client.close()

    assert len(captured) == 1
    payload = captured[0]
    assert payload["store"] is False
    assert payload["tool_choice"] == "auto"
    assert payload["chat_template_kwargs"]["enable_thinking"] is True
    expected_top_level_tools = [
        name for name in ALL_OPERATION_TOOL_NAMES if name not in {"queue_dm_handoff", "propose_follow"}
    ]
    assert [t["name"] for t in payload["tools"]] == [*expected_top_level_tools, "submit_video_comment"]
    assert "response_format" not in payload
    dumped = json.dumps(payload, ensure_ascii=False)
    for forbidden in ("[ref:", "text_ref", "quote_ref", "public_text_ref", "evidence_ids", "[e1|", '"ref:1"'):
        assert forbidden not in dumped

    assert decision.action == "reply_public"
    assert decision.text == "原来加盐后浮力变大，鸡蛋才会慢慢飘上来。"
    assert "<think>" not in decision.text
    assert decision.evidence_ids == ["11:0"]


async def test_multi_turn_video_tools_segment_read_frames_and_like_video(browsing, monkeypatch):
    captured: list[dict] = []
    frame_calls: list[list[str]] = []

    async def fake_sample(material, matched_ids, *, row, question=""):
        frame_calls.append(list(matched_ids))
        return [{"id": "frame:11:10", "cid": "11", "start": 10.0, "end": 10.0, "text": "透明杯底残留着一圈未融化的盐粒。"}]

    monkeypatch.setattr(browsing.evidence, "has_visual_provider", lambda: True)
    monkeypatch.setattr(browsing.evidence, "sample_frames", fake_sample, raising=False)

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        captured.append(body)
        step = len(captured)
        if step == 1:
            return _resp_calls("resp_1", [("call_seg", "read_video_segment", {"part": 1, "start_seconds": 0, "end_seconds": 25})])
        if step == 2:
            return _resp_calls(
                "resp_2",
                [
                    ("call_frm", "inspect_video_frames", {"part": 1, "start_seconds": 10, "end_seconds": 20, "reason": "看杯底状态"}),
                    ("call_like", "like_video", {"like": True, "favorite": True, "reason": "实验步骤完整直观"}),
                ],
            )
        return _resp_msg("resp_3", "杯底那圈没化开的盐粒刚好能看清，实验演示得很清楚。")

    client = await _attach_responses(browsing.runtime, browsing.settings, handler)
    try:
        row = await _prepared_row(browsing)
        material = _sample_material(30, long_text=True)
        decision = await browsing.decisions._response(
            row,
            material,
            {"target": {"bvid": BV, "oid": "42"}},
            {f"11:{i}" for i in range(30)},
            "top_level",
            {"lock_wait_seconds": 0},
            video_actions=True,
        )
    finally:
        await client.close()

    assert len(captured) == 3
    assert any(item.get("type") == "function_call_output" and "透明杯底" in item.get("output", "") for item in captured[2]["input"])
    assert frame_calls
    assert decision.action == "reply_public"
    assert decision.video_preference == "like"
    assert "frame:11:10" in decision.evidence_ids
    assert "11:0" in decision.evidence_ids


async def test_memory_tools_strictly_isolate_public_and_owner_scopes(browsing):
    now = time.time()
    unified = UnifiedMemoryStore(browsing.store)
    unified.add_memory("号主私人部署密码在本地env", scope="owner", character_id="whale", source="owner_chat")
    unified.add_memory("之前公开讨论过盐水密度实验", scope="public", character_id="whale", source="comments")

    # Seed Layer 2 episodic tables (owner-only chat archive vs public comment timeline).
    browsing.store.execute(
        "CREATE TABLE IF NOT EXISTS operator_chat_turns ("
        "request_id TEXT PRIMARY KEY, character_id TEXT NOT NULL, character_version INTEGER NOT NULL, "
        "message TEXT NOT NULL, result TEXT NOT NULL, created_at REAL NOT NULL)"
    )
    browsing.store.execute(
        "INSERT INTO operator_chat_turns(request_id, character_id, character_version, message, result, created_at) "
        "VALUES(?,?,?,?,?,?)",
        (
            "req-owner-secret",
            "whale",
            1,
            "号主私人部署密码在本地env",
            json.dumps({"reply_text": "收到，这个只在本地保密。", "account_id": "100"}, ensure_ascii=False),
            now,
        ),
    )
    browsing.store.execute(
        "INSERT INTO browsing_comment_timeline("
        "account_id, character_id, resource, root_id, comment_id, parent_comment_id, "
        "author_uid, author_name, text, created_at, resource_author_uid) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
        ("100", "whale", BV, "601", "601", None, "300", "盐水观众", "之前公开讨论过盐水密度实验", now, "200"),
    )

    session = OperationToolSession(
        channel="comment_reply",
        character=browsing.runtime.character,
        account_id="100",
        store=browsing.store,
        unified_memory=unified,
    )

    saved = await session.execute("save_memory", {"content": "观众喜欢盐水实验的细节", "scope": "owner", "tags": ["科普"]})
    assert saved["ok"] is True
    assert saved["scope"] == "public"

    owner_rows = browsing.store.all("SELECT content FROM memories WHERE scope='owner' AND character_id='whale'")
    assert [r["content"] for r in owner_rows] == ["号主私人部署密码在本地env"]

    # Owner-scoped Layer 2 recall can read operator_chat_turns...
    owner_recall = l2_recall_history(
        browsing.store, query="部署密码", scope="owner", character_id="whale", account_id="100"
    )
    assert any("部署密码" in item["text"] and item["scope"] == "owner" for item in owner_recall["items"])

    # ...while public operations tools are strictly pinned to public scope and never see owner turns.
    recalled_secret = await session.execute("recall_history", {"query": "部署密码", "scope": "owner"})
    assert recalled_secret["scope"] == "public"
    assert recalled_secret["items"] == []

    recalled_public = await session.execute("recall_history", {"query": "盐水", "scope": "owner"})
    assert recalled_public["scope"] == "public"
    assert any("盐水" in item["text"] for item in recalled_public["items"])
    assert all(item["scope"] == "public" for item in recalled_public["items"])


async def test_queue_dm_handoff_enforces_confirmed_invitation_boundary():
    session_uninvited = OperationToolSession(
        channel="comment_reply",
        character={"id": "whale", "name": "Aqua"},
        account_id="100",
        handoff_eligibility={"eligible": False, "blocked_reason": "uninvited"},
    )
    blocked = await session_uninvited.execute("queue_dm_handoff", {"reason": "模型自作主张", "summary": "私聊"})
    assert blocked["ok"] is False and blocked["reason"] == "uninvited"
    assert session_uninvited.handoff_queued is None

    session_invited = OperationToolSession(
        channel="comment_reply",
        character={"id": "whale", "name": "Aqua"},
        account_id="100",
        handoff_eligibility={
            "eligible": True,
            "recipient_uid": "999",
            "source_comment_id": "601",
            "source_quote": "方便私信我细聊参数吗？",
            "contact_trigger": "invitation",
        },
    )
    allowed = await session_invited.execute(
        "queue_dm_handoff", {"reason": "对方邀请私聊", "summary": "讨论实验参数", "recipient_uid": "spoofed"}
    )
    assert allowed["ok"] is True
    assert session_invited.handoff_queued["recipient_uid"] == "999"
    assert session_invited.handoff_queued["source_quote"] == "方便私信我细聊参数吗？"


def test_shared_video_base_identical_prefix_and_owner_takeover_history():
    material = _sample_material(2)
    char = {"id": "whale", "name": "Aqua", "display_name": "Aqua", "core": {"identity": "个人常驻搭档"}}
    self_actor = {"account_uid": "100", "account_display_name": "Aqua官方", "character_name": "Aqua"}
    base = build_base_node(
        char,
        channel="comment_reply",
        self_actor=self_actor,
        operating_account=self_actor,
        memories=[{"content": "公开记忆：喜欢简洁聊天", "scope": "public"}],
        memory_scope="public",
        video_material=material,
    )
    tree = create_context_tree(base)
    base_msgs = render_openai_messages(tree, base.node_id)

    timeline = [
        {"comment_id": "601", "author_uid": "300", "author_name": "路人", "text": "视频里的参数怎么调？"},
        {"comment_id": "602", "author_uid": "100", "author_name": "号主", "text": "这里我先手工回复一下，先把温度调低。"},
        {"comment_id": "603", "author_uid": "100", "author_name": "Aqua", "text": "收到，后面看盐水浓度就行。"},
        {"comment_id": "605", "author_uid": "888", "author_name": "Aqua", "text": "我的投稿已经做完了。",
         "speaker_role": "Aqua", "publication": "confirmed", "parent_comment_id": "602", "parent_verified": False},
        {"comment_id": "999", "thread_id": "999", "author_uid": "100", "text": "这是另一个讨论楼。"},
    ]
    b1 = fork_comment_floor_branch(
        tree,
        root_id="601",
        timeline=timeline,
        reply_target={"comment_id": "604", "author_uid": "300", "author_name": "路人", "text": "那现在还用加盐吗？"},
        self_uid="100",
        confirmed_bot_comment_ids={"603", "605"},
    )
    b2 = fork_comment_floor_branch(
        tree,
        root_id="701",
        timeline=[{"comment_id": "701", "author_uid": "400", "author_name": "新观众", "text": "第一天来看。"}],
        reply_target={"comment_id": "701", "author_uid": "400", "author_name": "新观众", "text": "第一天来看。"},
        self_uid="100",
        confirmed_bot_comment_ids=set(),
    )

    m1 = render_openai_messages(tree, b1.node_id)
    m2 = render_openai_messages(tree, b2.node_id)
    assert m1[: len(base_msgs)] == base_msgs
    assert m2[: len(base_msgs)] == base_msgs

    takeover_msg = next(m for m in m1 if "手工回复" in m["content"])
    assert takeover_msg["role"] == "user"
    assert "[同账号发言" in takeover_msg["content"]
    bot_msg = next(m for m in m1 if "后面看盐水浓度" in m["content"])
    assert bot_msg["role"] == "assistant"
    other = next(m for m in m1 if "我的投稿已经做完了" in m["content"])
    assert other["role"] == "user" and "[评论者" in other["content"] and "(回复" not in other["content"]
    assert all("这是另一个讨论楼" not in item["content"] for item in m1)

    dm_branch = fork_dm_session_branch(
        tree,
        peer_uid="300",
        peer_name="观众甲",
        conversation=[
            {"message_id": "d1", "origin": "viewer", "text": "刚才视频参数能私信发一份吗"},
            {"message_id": "d2", "origin": "operator", "text": "先告诉你调到5%就行"},
            {"message_id": "d3", "origin": "oc", "text": "对的，照这个比例试一次看看"},
        ],
        open_messages=[{"message_id": "d4", "origin": "viewer", "text": "谢谢，加完盐要等多久？"}],
    )
    dm_msgs = render_openai_messages(tree, dm_branch.node_id)
    assert dm_msgs[: len(base_msgs)] == base_msgs
    assert any(m["role"] == "user" and "[人工接管" in m["content"] and "5%" in m["content"] for m in dm_msgs)
    assert any(m["role"] == "assistant" and "照这个比例试一次看看" in m["content"] for m in dm_msgs)


async def test_native_comments_and_dm_channels_preserve_takeovers_and_skip(browsing):
    captured_dm: list[dict] = []
    captured_cmt: list[dict] = []

    def dm_handler(request: httpx.Request) -> httpx.Response:
        captured_dm.append(json.loads(request.content))
        return _resp_calls("dm_1", [("skip_dm", "skip_reply", {"reason": "handled", "explanation": "号主已经手工回复"})])

    client = await _attach_responses(browsing.runtime, browsing.settings, dm_handler)
    try:
        draft = {"id": "dm-draft-1", "account_id": "100", "platform_user_id": "300", "recipient_name": "观众甲"}
        event = {
            "event_id": "evt-dm-1",
            "account_id": "100",
            "recipient_uid": "300",
            "recipient_name": "观众甲",
            "conversation": [
                {"message_id": "m1", "origin": "viewer", "text": "怎么加盐？"},
                {"message_id": "m2", "origin": "operator", "text": "号主已手工处理：加一勺就好"},
            ],
            "open_messages": [{"message_id": "m3", "origin": "viewer", "text": "好嘞收到谢谢"}],
        }
        reply, _ = await generate_native_dm_reply(
            browsing.messages,
            draft,
            browsing.runtime.character,
            event,
            {},
            {1: "m3"},
            {(1, 2): {"outgoing": 2}},
        )
        assert reply.text == ""
        assert len(reply.handled) == 1 and reply.handled[0].incoming == 1 and reply.handled[0].outgoing == 2
        assert any(item.get("role") == "user" and "[人工接管" in str(item.get("content")) for item in captured_dm[0]["input"])
    finally:
        await client.close()

    def cmt_handler(request: httpx.Request) -> httpx.Response:
        captured_cmt.append(json.loads(request.content))
        return _resp_msg("cmt_1", "确实，稍微放点盐就浮起来啦。")

    client2 = await _attach_responses(browsing.runtime, browsing.settings, cmt_handler)
    try:
        source = {
            "comment_id": "602",
            "thread_id": "601",
            "parent_comment_id": "601",
            "platform_user_id": "300",
            "display_name": "观众甲",
            "content": "加一点盐真有用吗？",
        }
        root = {"comment_id": "601", "platform_user_id": "100", "display_name": "Aqua", "content": "可以做浮力小实验。"}
        browse_target = json.dumps({"bvid": BV, "root": "0", "parent": "0"})
        browsing.store.execute(
            "INSERT INTO browsing_intents(id,account_id,character_id,kind,status,text,target,receipt,updated_at) "
            "VALUES('root-601','100','whale','top_level','published',?,?,?,?)",
            (root["content"], browse_target, '{"rpid":"601"}', time.time()),
        )
        browsing.comments.import_items(BV, [root, source])
        row = browsing.store.one("SELECT * FROM comments WHERE video_id=? AND comment_id='602'", (BV,))
        character = browsing.runtime.character
        event = browsing.comments._comment_event(row) | browsing.comments._comment_actors(row, character, "100")
        reply_obj, _ = await generate_native_comment_reply(
            browsing.comments, row, character, event, {}, "100"
        )
        assert reply_obj is not None and reply_obj.spoken_text == "确实，稍微放点盐就浮起来啦。"
        prompt = captured_cmt[0]["input"]
        assert {"role": "assistant", "content": root["content"]} in prompt
        assert any("对方正在直接 @ 或回复本账号" in item["content"] for item in prompt)
        assert "[ref:" not in json.dumps(prompt, ensure_ascii=False)
    finally:
        await client2.close()


async def test_dynamics_dual_track_grounded_and_standalone_native_posts(browsing):
    public_sources = [
        {
            "id": "src-1",
            "type": "published_reply",
            "bvid": BV,
            "video": {"bvid": BV, "title": "盐水实验"},
            "reference": {"resource": BV, "thread_id": "80"},
            "original_comment": {
                "id": "80",
                "author_name": "盐水实验室",
                "author_uid": "200",
                "text": "加盐后鸡蛋浮起来了",
            },
            "reply": "浮力变大之后一下就托住了",
        }
    ]
    mode = {"standalone": False}
    captured = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        captured.append(body)
        if any(
            tool.get("name") == "choose_action"
            and "decide_dynamic_editorial" in json.dumps(tool, ensure_ascii=False)
            for tool in (body.get("tools") or ())
        ):
            return httpx.Response(200, json={
                "id": "ed-1", "status": "completed",
                "output": [{
                    "type": "function_call", "call_id": "call-ed", "name": "choose_action",
                    "arguments": json.dumps({"action": {"name": "decide_dynamic_editorial", "arguments": {
                        "decision": "draft",
                        "reason": "聊聊刚才的随想" if mode["standalone"] else "聊聊盐水实验细节",
                        "source_ids": [] if mode["standalone"] else ["src-1"],
                        "angle": "安静看着水波发呆" if mode["standalone"] else "盐水实验细节",
                        "opening_approach": "", "next_evaluation_seconds": 1800,
                    }}}, ensure_ascii=False),
                }],
                "usage": {"input_tokens": 80, "output_tokens": 24, "total_tokens": 104},
            })
        if mode["standalone"]:
            return _resp_msg("dyn_2", "今天安静看着水波发呆了一会儿，原来放空也蛮舒服的。")
        return _resp_msg("dyn_1", f"刚才和 @盐水实验室 聊完《盐水实验》才注意到细节，视频在这里 https://www.bilibili.com/video/{BV}")

    client = await _attach_responses(browsing.runtime, browsing.settings, handler)
    try:
        char = browsing.runtime.character
        grounded, _ = await evaluate_native_dynamic(
            browsing.dynamics,
            char=char,
            evaluation_account="100",
            recent_posts=[],
            related_posts=[{"status": "pending", "content": "海面上的旧草稿"},
                           {"status": "shared", "content": "海面上的已发记录"}],
            public_sources=public_sources,
            unified_public=[],
            current_time="2026-11-24T12:00:00Z",
        )
        assert grounded["action"] == "post"
        assert grounded["source_ids"] == ["src-1"]
        assert grounded["link_source_ids"] == ["src-1"]
        assert grounded["illustration"] == "comment_card"
        assert "@盐水实验室" in grounded["content"] and grounded["mentions"] == []
        prompt = json.dumps(captured[0], ensure_ascii=False)
        assert "有待发稿" in prompt and "海面上的旧草稿" not in prompt
        assert "已分享" in prompt and "海面上的已发记录" not in prompt

        browsing.dynamics.store.set("browsing_policy", browsing.policy())
        row = {"id": "dyn-row-1", "account_id": "100", "character_version": 1, "created_at": time.time()}
        revised_caption, mentions, pending = await revise_native_dynamic_caption(
            browsing.dynamics,
            row,
            {"text": grounded["content"], "mentions": [{"uid": "200", "name": "盐水实验室"}]},
            "语气再简短一点",
        )
        assert revised_caption
        assert isinstance(mentions, list) and isinstance(pending, list)

        mode["standalone"] = True
        standalone, _ = await evaluate_native_dynamic(
            browsing.dynamics,
            char=char,
            evaluation_account="100",
            recent_posts=[],
            related_posts=[],
            public_sources=[],
            unified_public=[],
            current_time="2026-11-24T12:05:00Z",
        )
        assert standalone["action"] == "post"
        assert standalone["source_ids"] == []
        assert standalone["points"] == []
        assert "水波发呆" in standalone["content"]
    finally:
        await client.close()


async def test_incomplete_responses_preserves_only_visible_diagnostic_without_using_it_as_draft(browsing, monkeypatch):
    partial = "这一段是网关返回的可见半稿。\n"
    calls = []
    hidden = ("模型私有思考", "不完整终稿参数", "无关拒答字段")
    fresh = "在新的一轮，我想聊聊窗边的风。"

    async def unexpected_tool(*_args):
        pytest.fail("未完成的 Responses 工具不得执行")

    monkeypatch.setattr(OperationToolSession, "execute", unexpected_tool)

    def handler(request: httpx.Request):
        body = json.loads(request.content)
        calls.append(body)
        if len(calls) > 1:
            return _resp_msg("fresh", fresh)
        limit = body["max_output_tokens"]
        return httpx.Response(200, json={
            "id": "incomplete-dynamic",
            "status": "incomplete",
            "incomplete_details": {"reason": "max_output_tokens"},
            "output": [
                {"type": "reasoning", "summary": [{"text": hidden[0]}]},
                {"type": "message", "status": "incomplete", "role": "assistant", "content": [
                    {"type": "output_text", "text": partial},
                    {"type": "refusal", "text": hidden[2]},
                ]},
                {"type": "function_call", "status": "incomplete", "call_id": "partial-call",
                 "name": "submit_dynamic_draft", "arguments": '{"content":"' + hidden[1]},
            ],
            "usage": {
                "input_tokens": 303,
                "output_tokens": limit,
                "total_tokens": 303 + limit,
                "output_tokens_details": {"reasoning_tokens": limit - 19, "unverified": "no"},
            },
        })

    service = browsing.dynamics
    client = await _attach_responses(browsing.runtime, browsing.settings, handler)
    try:
        saved = await service.evaluate(manual=True)
        assert saved["status"] == "checkpoint" and saved["post_id"] is None
        assert len(calls) == 1 and not service.list_posts()
        identity = saved["generation_continuation_id"]
        coordinator = service.runtime.continuations
        audit = coordinator.get(identity)
        diagnostic, = [step for step in audit["revisions"] if step["phase"] == "generation_output_limit"]
        assert diagnostic["status"] == "incomplete" and diagnostic["output"] == partial
        assert diagnostic["context"] == {
            "reason": "max_output_tokens",
            "usage": {"input_tokens": 303, "output_tokens": 8192, "total_tokens": 8495,
                      "output_tokens_details": {"reasoning_tokens": 8173}},
        }
        assert audit["feedback"]["usage"] == diagnostic["context"]["usage"]
        assert audit["original_output"] is None and audit["current_output"] is None
        assert not coordinator.native_checkpoint(identity) and not coordinator.generation_checkpoint(identity)
        assert all(fragment not in json.dumps(audit, ensure_ascii=False) for fragment in hidden)
        assert partial.strip() not in json.dumps(working_record(audit), ensure_ascii=False)

        resumed = await service.resume_continuation(f"generation:{saved['id']}", identity)
        assert len(calls) == 2 and partial.strip() not in json.dumps(calls[-1], ensure_ascii=False)
        post = service._post(resumed["decision"]["post_id"])
        assert post["status"] == "pending_review" and post["content"] == fresh
    finally:
        await client.close()


async def test_native_dynamic_preserves_rejected_planning_output_for_review(browsing):
    from tuber_studio.operations.kernel.generation import GenerationInvalid

    leaked = "Final draft:\nLet me polish the caption. Should I skip? No.\n\n刷到有人在聊插件市场。"
    calls = []

    def handler(request):
        body = json.loads(request.content)
        if any(
            tool.get("name") == "choose_action"
            and "decide_dynamic_editorial" in json.dumps(tool, ensure_ascii=False)
            for tool in (body.get("tools") or ())
        ):
            return httpx.Response(200, json={
                "id": "ed-leak", "status": "completed",
                "output": [{
                    "type": "function_call", "call_id": "call-ed", "name": "choose_action",
                    "arguments": json.dumps({"action": {"name": "decide_dynamic_editorial", "arguments": {
                        "decision": "draft", "reason": "聊聊插件市场", "source_ids": [],
                        "angle": "聊聊插件市场讨论", "opening_approach": "", "next_evaluation_seconds": 1800,
                    }}}, ensure_ascii=False),
                }],
                "usage": {"input_tokens": 60, "output_tokens": 20, "total_tokens": 80},
            })
        calls.append(request.url.path)
        return _resp_msg("dynamic-leak", leaked)

    client = await _attach_responses(browsing.runtime, browsing.settings, handler)
    try:
        with pytest.raises(GenerationInvalid, match="思考过程"):
            await evaluate_native_dynamic(
                browsing.dynamics, char=browsing.runtime.character, evaluation_account="100",
                recent_posts=[], related_posts=[], public_sources=[], unified_public=[],
                current_time="2026-11-27T12:00:00+08:00",
            )
        saved = browsing.store.one("SELECT id FROM operation_continuations WHERE channel='generation.dynamics'")
        episode = browsing.runtime.continuations.get(saved["id"])
        assert episode["state"] == "invalid" and episode["original_output"] == leaked
        assert len(calls) == 1 and not browsing.adapter.sent
    finally:
        await client.close()


@pytest.mark.parametrize(
    "bad_text",
    [
        "主评就发这句：原来加盐会让密度变大。",
        "已发主评：海面波光好好看。",
        "Comment: Nice experiment!",
        "私信转接不适用这个场景，我就在评论区回一句吧。",
    ],
)
def test_meta_announcement_wrappers_rejected_by_protocol_leak_guard(bad_text):
    assert detect_internal_protocol_leak(bad_text) is not None
    with pytest.raises(ValueError):
        validate_spoken_output(bad_text, kind="top_level")


@pytest.mark.parametrize("imported", [False, True])
async def test_native_floors_retrieve_only_matching_cached_excerpts(browsing, imported):
    calls = []
    material = _sample_material(4)
    item = {"comment_id": "601", "thread_id": "601", "platform_user_id": "300", "display_name": "观众",
            "content": "P1 00:15 加了什么才浮起来？", "mentions": [{"uid": "100", "name": "本账号"}]}

    def handle(request):
        body = json.loads(request.content)
        calls.append(json.dumps(body["input"], ensure_ascii=False))
        return _resp_msg("floor", "这里往水里加的是盐。")

    client = await _attach_responses(browsing.runtime, browsing.settings, handle)
    try:
        row = await _prepared_row(browsing)
        browsing.repo.save_watch_evidence(row, BV, {"material": material})
        if imported:
            browsing.comments.import_items(BV, [item])
            record = browsing.store.one("SELECT * FROM comments WHERE video_id=? AND comment_id='601'", (BV,))
            event = browsing.comments._comment_event(record)
            reply, check = await generate_native_comment_reply(
                browsing.comments, record, browsing.runtime.character, event, {}, "100",
            )
            assert reply.spoken_text == "这里往水里加的是盐。"
            assert [s["id"] for s in check["video_context"]["segments"]] == ["11:1"]
        else:
            from tuber_studio.operations.channels.comments.timeline import comment_thread_context

            target = {"bvid": BV, "oid": "42", "root": "601", "parent": "601"}
            decision = await browsing.decisions._response(
                row, material, comment_thread_context(item, [item], target),
                {"11:0", "11:1", "11:2"}, "reply_public", {"lock_wait_seconds": 0},
            )
            assert decision.evidence_ids == ["public:601", "11:1"]
        assert len(calls) == 1 and "第1段盐水" in calls[0] and "P1 字幕" in calls[0]
        assert all(f"第{i}段盐水" not in calls[0] for i in (0, 2, 3))
        assert not browsing.store.all("SELECT * FROM browsing_watch_starts") and not browsing.adapter.sent
    finally:
        await client.close()


@pytest.mark.parametrize("imported", [False, True])
async def test_native_followup_reads_account_parent_without_impersonating_it(browsing, imported):
    from tuber_studio.operations.channels.comments.timeline import observe_thread, scoped_thread_context

    row = await _prepared_row(browsing)
    old = {"comment_id": "601", "thread_id": "601", "platform_user_id": "100", "content": "这杯只放了五克盐"}
    source = {"comment_id": "602", "thread_id": "601", "parent_comment_id": "601",
              "platform_user_id": "300", "content": "五克盐配多少水？"}
    with browsing.store.db:
        observe_thread(browsing.store, row | {"preview": False}, BV, [old], via="comment_visit")
    prompts = []

    def handle(request):
        prompts.append(json.loads(request.content)["input"])
        return _resp_calls("finish", [("skip", "skip_reply", {"reason": "no_interest", "explanation": "没量水量"})])

    client = await _attach_responses(browsing.runtime, browsing.settings, handle)
    try:
        if imported:
            browsing.comments.import_items(BV, [source])
            record = browsing.store.one("SELECT * FROM comments WHERE video_id=? AND comment_id='602'", (BV,))
            event = browsing.comments._comment_event(record) | browsing.comments._comment_actors(
                record, browsing.runtime.character, "100",
            )
            await generate_native_comment_reply(browsing.comments, record, browsing.runtime.character, event, {}, "100")
        else:
            target = {"bvid": BV, "oid": "42", "root": "601", "parent": "602"}
            context = scoped_thread_context(browsing.store, row, source, [source], target)
            await browsing.decisions._response(
                row, _sample_material(), context, {"public:602"}, "reply_public", {"lock_wait_seconds": 0},
            )
    finally:
        await client.close()
    prompt, = prompts
    prior = [msg for msg in prompt if old["content"] in str(msg["content"])]
    assert prior and all(msg["role"] == "user" for msg in prior)
    assert any("同账号发言" in msg["content"] for msg in prior)
    assert any("对方正在直接 @ 或回复本账号" in msg["content"] for msg in prompt)
    assert not browsing.adapter.sent


@pytest.mark.parametrize("imported", [False, True])
async def test_native_comment_uses_explicit_uid_for_real_mention_in_both_entrypoints(browsing, imported):
    from tuber_studio.operations.channels.comments.timeline import comment_thread_context

    root = {"comment_id": "601", "thread_id": "601", "platform_user_id": "71", "display_name": "同名",
            "content": "我在做实验"}
    item = {"comment_id": "602", "thread_id": "601", "parent_comment_id": "601", "platform_user_id": "81",
            "display_name": "同名", "content": "鸡蛋为什么浮起来？",
            "mentions": [{"uid": "100", "name": "本账号"}]}
    text = "@同名 你可以先比较清水和盐水的密度。"

    def handle(request):
        body = json.loads(request.content)
        tool = next(tool for tool in body["tools"] if tool["name"] == "submit_comment_reply")
        assert "mentions" in tool["parameters"]["properties"]
        return _resp_calls("finish", [("answer", "submit_comment_reply", {
            "content": text, "interaction": {}, "mentions": [{"label": "@同名", "account": "71"}],
        })])

    client = await _attach_responses(browsing.runtime, browsing.settings, handle)
    try:
        row = await _prepared_row(browsing)
        if imported:
            browsing.comments.import_items(BV, [root, item])
            record = browsing.store.one("SELECT * FROM comments WHERE video_id=? AND comment_id='602'", (BV,))
            event = browsing.comments._comment_event(record)
            reply, selection = await generate_native_comment_reply(
                browsing.comments, record, browsing.runtime.character, event, {}, "100",
            )
            assert reply.spoken_text == text
        else:
            target = {"bvid": BV, "oid": "42", "root": "601", "parent": "602"}
            decision = await browsing.decisions._response(
                row, _sample_material(), comment_thread_context(item, [root, item], target),
                {"11:0"}, "reply_public", {"lock_wait_seconds": 0},
            )
            assert decision.text == text
            selection = decision._mention_selection
        assert selection["mentions"] == [{"uid": "71", "name": "同名", "start": 0, "end": 3}]
        assert not selection["pending_mentions"] and not browsing.adapter.sent
    finally:
        await client.close()


@pytest.mark.parametrize("evidence", ["第2段盐水", "第3段盐水", "观众在问液体的种类", ""])
async def test_native_read_tool_uses_same_range_as_the_reply_and_checks_the_claim(browsing, evidence):
    from tuber_studio.operations.channels.comments.timeline import comment_thread_context
    from tuber_studio.operations.kernel.generation import GenerationInvalid

    calls = []

    def handle(request):
        body = json.loads(request.content)
        calls.append(json.dumps(body["input"], ensure_ascii=False))
        reply_tool = next(tool for tool in body["tools"] if tool["name"] == "submit_comment_reply")
        assert "没有精确引用就留空" in reply_tool["description"]
        assert "概述和观点填 contribution" in reply_tool["description"]
        if len(calls) == 1:
            return _resp_calls("read", [("read0", "read_video_segment",
                                         {"part": 1, "start_seconds": 21, "end_seconds": 39})])
        return _resp_calls("finish", [("answer", "submit_comment_reply", {
            "content": "我看过这段，里面用的是盐水。", "interaction": {"evidence": evidence},
        })])

    client = await _attach_responses(browsing.runtime, browsing.settings, handle)
    try:
        row = await _prepared_row(browsing)
        item = {"comment_id": "602", "thread_id": "602", "platform_user_id": "300", "display_name": "观众",
                "content": "这是啥呀？", "mentions": [{"uid": "100", "name": "本账号"}]}
        target = {"bvid": BV, "oid": "42", "root": "602", "parent": "602"}
        turn = browsing.decisions._response(
            row, _sample_material(4), comment_thread_context(item, [item], target),
            {"11:0", "11:1", "11:2"}, "reply_public", {"lock_wait_seconds": 0},
        )
        if evidence in ("第2段盐水", ""):
            reply = await turn
            assert reply.evidence_ids == ["public:602", "11:2"]
            assert browsing.runtime.continuations.get(reply._generation_id)["state"] == "completed"
        else:
            with pytest.raises(GenerationInvalid, match="依据无法"):
                await turn
        assert len(calls) == 2 and "第2段盐水" not in calls[0] and "第2段盐水" in calls[1]
        assert "第3段盐水" not in calls[1] and not browsing.adapter.sent
    finally:
        await client.close()


async def test_native_main_comment_retains_operation_report_as_invalid_diagnostic(browsing):
    from tuber_studio.operations.kernel.generation import GenerationInvalid

    text = "盐水里的鸡蛋飘起来了。\n执行状态：已经提交主评。"
    calls = []

    def handle(request):
        calls.append(request.url.path)
        return _resp_calls("main", [("submit", "submit_video_comment", {
            "content": text, "topic": {"relation": "independent", "reason": "聊浮力", "quote": "盐水让鸡蛋浮起来"},
        })])

    client = await _attach_responses(browsing.runtime, browsing.settings, handle)
    try:
        row = await _prepared_row(browsing)
        with pytest.raises(GenerationInvalid, match="操作说明") as failure:
            await browsing.decisions._response(
                row, _sample_material(), {"target": {"bvid": BV, "oid": "42"}},
                {"11:0"}, "top_level", {"lock_wait_seconds": 0}, video_actions=True,
            )
        episode = browsing.runtime.continuations.get(failure.value.continuation["id"])
        assert episode["original_output"] == text and episode["state"] == "invalid"
        assert len(calls) == 1 and not browsing.adapter.sent
    finally:
        await client.close()


async def test_native_web_search_reads_verified_pages_via_real_search_contract(browsing, monkeypatch):
    model_requests = []
    web_requests = []

    def model(request):
        body = json.loads(request.content)
        model_requests.append(body)
        if len(model_requests) == 1:
            return _resp_calls("lookup", [("search", "search_web", {"query": "盐水密度"})])
        return _resp_msg("reply", "可以对同一颗鸡蛋做清水和盐水的对照实验。")

    client = await _attach_responses(browsing.runtime, browsing.settings, model)
    try:
        row = await _prepared_row(browsing)
        async_client = httpx.AsyncClient
        url = "https://example.org/salt"
        denied = f"https://www.bilibili.com/video/{BV}"

        def web(request):
            host = request.headers["host"]
            web_requests.append((host, request.url.path))
            if host == "www.bing.com":
                assert request.url.params["format"] == "rss"
                query = request.url.params["q"]
                if query == "搜索中断":
                    return httpx.Response(503)
                if query == "网页不可读":
                    return httpx.Response(200, text=(
                        "<rss><channel><item><link>https://bad.example.org/info</link></item></channel></rss>"
                    ))
                assert query in {"盐水密度", "纸扇"}
                redirect = (
                    "<item><link>https://redirect.example.org/salt</link></item>"
                    if request.url.params["q"] == "盐水密度" else ""
                )
                return httpx.Response(200, text=(
                    f"<rss><channel><item><link>{url}</link><description>未读摘要</description></item>"
                    f"{redirect}</channel></rss>"
                ))
            if host == "example.org":
                return httpx.Response(200, headers={"content-type": "text/html"}, text=(
                    "<html><title>对照实验</title><body>真实读取正文：盐水密度实验。</body></html>"
                ))
            if host == "redirect.example.org":
                return httpx.Response(302, headers={"location": denied})
            if host == "bad.example.org":
                return httpx.Response(503)
            pytest.fail("unexpected web request")

        async def resolve(host, port, **kwargs):
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.215.14", port))]

        monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", resolve)
        monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: async_client(
            transport=httpx.MockTransport(web), **kwargs,
        ))
        result = await browsing.decisions._response(
            row, _sample_material(), {"target": {"bvid": BV, "oid": "42"}},
            {"11:0"}, "top_level", {"lock_wait_seconds": 0}, video_actions=True,
        )
        assert result.action == "reply_public"
        assert "web:" + url in result.evidence_ids
        assert "真实读取正文" in json.dumps(model_requests[1]["input"], ensure_ascii=False)
        assert "未读摘要" not in json.dumps(model_requests[1]["input"], ensure_ascii=False)
        assert ("redirect.example.org", "/salt") in web_requests
        assert not any(host == "www.bilibili.com" for host, _ in web_requests)
        assert not browsing.adapter.sent

        # The ordinary non-browsing tool session uses the same real search and page APIs.
        session = OperationToolSession(channel="dynamic_post", character=browsing.runtime.character,
                                       account_id="100", settings=browsing.settings)
        found = await session.execute("search_web", {"query": "纸扇"})
        assert found["ok"] and found["results"][0]["url"] == url
        assert "真实读取正文" in found["results"][0]["snippet"]
        assert session.provenance == ["web:" + url]
        unavailable = await session.execute("search_web", {"query": "搜索中断"})
        unreadable = await session.execute("search_web", {"query": "网页不可读"})
        assert not unavailable["ok"] and unavailable["reason"] == "web_search_unavailable"
        assert not unreadable["ok"] and unreadable["reason"] == "no_readable_results"
        assert session.provenance == ["web:" + url]
    finally:
        await client.close()


async def test_browsing_turns_filters_inapplicable_tools_and_blocks_unpublished_save_memory(browsing):
    captured: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        captured.append(body)
        return _resp_msg("resp_filter", "实验步骤很清晰。")

    client = await _attach_responses(browsing.runtime, browsing.settings, handler)
    try:
        row = await _prepared_row(browsing)
        material = _sample_material(1)
        # video_actions=False, handoff ineligible, follow_draft_enabled=False -> omits like_video, queue_dm_handoff, propose_follow
        await browsing.decisions._response(
            row,
            material,
            {"target": {"bvid": BV, "oid": "42"}},
            {"11:0"},
            "top_level",
            {"lock_wait_seconds": 0},
            video_actions=False,
        )
        tool_names = [t["name"] for t in captured[-1]["tools"]]
        assert "like_video" not in tool_names
        assert "queue_dm_handoff" not in tool_names
        assert "propose_follow" not in tool_names

        # Check save_memory description explicitly forbids unpublished draft claims
        save_schema = next(t for t in captured[-1]["tools"] if t["name"] == "save_memory")
        assert "已发主评" in save_schema["description"]
    finally:
        await client.close()

    # OperationToolSession rejects saving unpublished draft as already-published action
    from tuber_studio.persona.memory.unified import UnifiedMemoryStore

    unified = UnifiedMemoryStore(browsing.store)
    session = OperationToolSession(
        channel="video_browsing",
        character=browsing.runtime.character,
        account_id="100",
        store=browsing.store,
        unified_memory=unified,
    )
    rejected = await session.execute("save_memory", {"content": f"在 {BV} 下发了主评夸赞实验很清楚"})
    assert rejected["ok"] is False
    assert rejected["action"] == "rejected"
    assert rejected["reason"] == "unconfirmed_publication_memory"
    assert unified.list_memories(scope="public", character_id=browsing.runtime.character["id"]) == []

    # Legitimate observation memory still saves cleanly
    accepted = await session.execute("save_memory", {"content": "观众对盐水浮力实验反应热烈"})
    assert accepted["ok"] is True
    assert accepted["action"] == "created"


async def test_native_bare_mention_includes_work_and_parent(browsing):
    from tuber_studio.operations.channels.comments.timeline import scoped_thread_context

    row = await _prepared_row(browsing)
    parent = {"comment_id": "601", "thread_id": "601", "platform_user_id": "400", "content": "杯底有气泡"}
    source = {"comment_id": "602", "thread_id": "601", "parent_comment_id": "601",
              "platform_user_id": "300", "content": "@小鱼", "mentions": [{"uid": "100", "name": "小鱼"}]}
    target = {"bvid": BV, "oid": "42", "root": "601", "parent": "602"}
    context = scoped_thread_context(browsing.store, row, source, [parent, source], target)
    prompts = []

    def handle(request):
        prompts.append(json.dumps(json.loads(request.content)["input"], ensure_ascii=False))
        return _resp_calls("finish", [("skip", "skip_reply", {"reason": "no_interest", "explanation": "没有补充"})])

    client = await _attach_responses(browsing.runtime, browsing.settings, handle)
    try:
        decision = await browsing.decisions._response(
            row, _sample_material(4), context, {"11:0", "11:2"}, "reply_public", {"lock_wait_seconds": 0},
        )
    finally:
        await client.close()
    prompt, = prompts
    assert decision.action == "skip" and not browsing.adapter.sent
    assert "杯底有气泡" in prompt and "第0段盐水" in prompt and "第2段盐水" in prompt
    assert "第1段盐水" not in prompt and "第3段盐水" not in prompt
