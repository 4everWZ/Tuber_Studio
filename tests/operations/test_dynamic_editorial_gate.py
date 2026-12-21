"""Independent tests for separated dynamic editorial gate, style patterns, and watch-time formatting."""

from __future__ import annotations

import json
import time
from datetime import datetime
from zoneinfo import ZoneInfo

import httpx
import pytest

from evaluations.operations.dynamic_intent_audit import analyze_database
from tests.support.builders import public_memory
from tests.support.fake_providers import responses_wire_actions, responses_wire_call
from tests.support.operations_helpers import browsing as browsing
from tests.support.operations_helpers import service as service
from tuber_studio.agent.observations.bilibili_sightings import BilibiliSightingsPlugin
from tuber_studio.core.errors import SendLimitReached
from tuber_studio.core.observations import ObservationContext
from tuber_studio.core.store import dump
from tuber_studio.infra.inference.responses_provider import ResponsesClient
from tuber_studio.operations.channels.dynamics import publisher
from tuber_studio.operations.channels.dynamics.editorial import (
    DYNAMIC_EDITORIAL_TOOL,
    EDITORIAL_INTENT_MAX_TOKENS,
    editorial_alignment_review,
    validate_editorial_intent,
)
from tuber_studio.operations.channels.dynamics.rhythm import (
    classify_caption_structure,
    rhythm,
)
from tuber_studio.operations.channels.dynamics.turns import (
    _format_dynamic_sources,
    _verify_draft_sources,
)
from tuber_studio.operations.kernel.closeout_material import public_period_brief
from tuber_studio.persona.memory.observations import ObservationLedger, save_observation_policy

ACCOUNT = "100"
BV1 = "BV00EDIT1001"
BV2 = "BV00EDIT1002"


def _choose_action(name: str, **arguments) -> dict:
    return {
        "type": "function_call",
        "call_id": f"call-{name}",
        "name": "choose_action",
        "arguments": json.dumps({"action": {"name": name, "arguments": arguments}}, ensure_ascii=False),
    }


def _ok_response(output: list[dict], *, resp_id: str = "resp-1") -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "id": resp_id,
            "status": "completed",
            "output": output,
            "usage": {"input_tokens": 120, "output_tokens": 48, "total_tokens": 168},
        },
    )


async def _attach_wire_client(browsing, handler) -> ResponsesClient:
    client = ResponsesClient(
        {"base_url": "http://127.0.0.1:8080/llm/v1", "model": "test-llm"},
        "token",
    )

    def dispatch(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/models"):
            return httpx.Response(200, json={"data": [{"id": client.config.model, "max_model_len": 131072}]})
        if request.url.path.endswith("/responses/prompt_tokens"):
            return httpx.Response(200, json={"count": 300})
        return handler(request)

    await client.client.aclose()
    client.client = httpx.AsyncClient(
        base_url="http://127.0.0.1:8080/llm/v1/",
        transport=httpx.MockTransport(dispatch),
    )
    browsing.runtime.operation_responses = client
    return client


def _configure_dynamics(browsing, *, auto_publish: bool = True, min_interval: int = 0, max_per_day: int = 0):
    dynamics = browsing.dynamics
    dynamics.account.display_account_id = lambda: ACCOUNT
    dynamics.account.credentials = {"sessdata": "test-sess", "csrf": "test-csrf"}
    char = dynamics._character()
    dynamics.operations.configure({"enabled": True}, account_id=ACCOUNT, character=char)
    dynamics.store.set(
        "dynamic_policy",
        {
            "enabled": True,
            "auto_publish": auto_publish,
            "quiet_window_enabled": False,
            "evaluate_interval_seconds": 1800,
            "min_post_interval_seconds": min_interval,
            "max_posts_per_day": max_per_day,
        },
    )
    return dynamics, char


def _seed_video(
    store,
    char_id: str,
    bvid: str,
    title: str,
    segments: list[dict],
    *,
    duration: int | float | None = None,
    part_duration: int | float | None = None,
    updated_at: float | None = None,
    for_closeout: bool = False,
):
    now = time.time() - 120 if updated_at is None else updated_at
    part_meta = {"cid": "101", "page": 1}
    if part_duration is not None:
        part_meta["duration"] = part_duration
    metadata = {"bvid": bvid, "title": title, "owner": "示例作者", "owner_uid": "7001", "parts": [part_meta]}
    if duration is not None:
        metadata["duration"] = duration
    material = {"metadata": metadata, "parts": [{"cid": "101", "segments": segments}]}
    store.execute(
        "INSERT OR REPLACE INTO browsing_video_progress(account_id,character_id,bvid,material,decisions,read_state,updated_at) "
        "VALUES(?,?,?,?,'[]','complete',?)",
        (ACCOUNT, char_id, bvid, dump(material), now),
    )
    if for_closeout:
        rid = f"round-{bvid}"
        store.execute(
            "INSERT OR IGNORE INTO browsing_rounds(id,account_id,character_id,preview,status,config,created_at) "
            "VALUES(?,?,?,0,'completed','{}',?)",
            (rid, ACCOUNT, char_id, now - 60),
        )
        store.execute(
            "INSERT OR REPLACE INTO browsing_tasks(id,round_id,bvid,status,payload,material_key,updated_at) "
            "VALUES(?,?,?,'selected',?,'mat-key',?)",
            (f"task-{bvid}", rid, bvid, dump({"task_kind": "new_video"}), now),
        )


def test_style_patterns_detect_paraphrased_isomorphism_and_protect_privacy(service):
    now = time.time()
    char = service._character()["id"]

    # Paraphrased openings ("刚刷到一个" vs "刚蹲到一个") share structure even though first 5 chars differ.
    p1 = "刚刷到一个做饭视频，仔细一看火候稳得很，可惜换我来炒肯定糊锅！"
    p2 = "刚蹲到一个电梯音乐片段，细听竟然连环境音都在踩拍子，不过换我听久了会犯困！"
    old_2d = "刚看完一段木雕记录，细看竟然连木纹都顺着走，可惜我自己上手大概会刻歪！"
    private_legacy = "刚刷到一个私聊秘密话题，仔细看其实全靠暗号，不过不能外传！"

    def insert_post(actor, status, remote, caption, ago, *, sources="[]"):
        service.store.execute(
            "INSERT INTO dynamic_posts(character_id,character_version,account_id,content,status,receipt,"
            "sources,published_at,attempted_at,created_at) VALUES(?,1,?,?,?,?,?,?,?,?)",
            (
                actor,
                ACCOUNT,
                caption,
                status,
                json.dumps({"dynamic_id": remote}) if remote else None,
                sources,
                now - ago if status == "published" else None,
                now - ago,
                now - ago,
            ),
        )

    insert_post(char, "published", "901", p1, 300)
    insert_post(char, "published", "902", p2, 120)
    insert_post(char, "published", "903", old_2d, 36 * 3600)  # >24h but within 7d style window
    insert_post(char, "pending_review", None, "刚刷到一个未发布草稿，仔细看不能泄露，可惜没人看到！", 60)
    insert_post(char, "publish_uncertain", None, "刚刷到一个不确定回执，仔细看也不算送达，可惜！", 50)
    insert_post("other-char", "published", "904", p1, 40)
    insert_post(
        char,
        "published",
        "905",
        private_legacy,
        30,
        sources=json.dumps([{"id": "daily-chat:1", "type": "daily_chat"}]),
    )

    state = rhythm(service.store, char, service.policy(), account=ACCOUNT, now=now, include_style=True)
    # Existing 24h opening_reuse contract stays exact (p1/p2/905 first 5 chars: 刚刷到一个 x2, 刚蹲到一个 x1).
    assert state["delivered_24h"] == 3
    assert state["opening_reuse"] == {"sample": 3, "repeated": 1}

    patterns = state["style_patterns"]
    # 905 has legacy daily-chat lineage so it is excluded; 901, 902, 903 are all isomorphic watch-recap-verdict.
    assert patterns["sample"] == 3
    assert patterns["repeated_structures"] == 2
    assert patterns["repeated_openings"] == 2
    assert patterns["consecutive_same_opening"] == 3
    assert patterns["consecutive_same_structure"] == 3
    assert patterns["opening_frames"] == {"consumption_report": 3}
    assert patterns["discourse_arcs"] == {"announce_recap_verdict": 3}

    dumped = json.dumps(state, ensure_ascii=False)
    for leaked in ("做饭", "电梯音乐", "木雕", "暗号", "未发布", "糊锅", "刚刷到", "刚蹲到"):
        assert leaked not in dumped

    # Diverse posts produce distinct closed-vocabulary structures.
    assert classify_caption_structure("水银槽承重的旋转棱镜几乎没有摩擦声。") == (
        "direct_observation",
        "single_beat",
        "plain_statement",
    )
    assert classify_caption_structure("风铃响的时候怎么刚好和窗外电梯声错开半拍？") == (
        "question_hook",
        "question_driven",
        "audience_prompt",
    )


def test_watch_material_distinguishes_clip_start_from_total_duration(browsing):
    dynamics, char = _configure_dynamics(browsing)
    # 1. Total duration missing, only start=18
    _seed_video(
        dynamics.store,
        char["id"],
        BV1,
        "电梯环境音实拍",
        [{"start": 18, "text": "轿厢关门后有一小段低频嗡鸣"}],
    )
    # 2. Total duration present (240s) and different from start (18s), plus segment range end=32
    _seed_video(
        dynamics.store,
        char["id"],
        BV2,
        "手绘水面笔触拆解",
        [{"start": 18, "end": 32, "text": "逆向短线把波光拉出层次"}],
        duration=240,
    )
    by_id = {src["id"]: src for src in dynamics._sources()}
    missing_dur = by_id[f"video:{BV1}"]
    with_dur = by_id[f"video:{BV2}"]

    assert "duration_seconds" not in missing_dur["video"]
    assert "视频总时长未记录" in missing_dur["text"]
    assert "片段起点 00:18（第18秒起，非总时长）" in missing_dur["text"]
    assert "· 18s ·" not in missing_dur["text"]

    assert with_dur["video"]["duration_seconds"] == 240.0
    assert "视频总时长 04:00（240秒）" in with_dur["text"]
    assert "片段位置 00:18-00:32（起始第18秒）" in with_dur["text"]
    assert with_dur["coordinates"][0]["end"] == 32

    rendered = _format_dynamic_sources([missing_dur, with_dur])
    assert "视频总时长未记录，片段时码仅代表起始位置非总时长" in rendered
    assert "视频总时长 04:00（240秒），片段时码仅代表起始位置非总时长" in rendered

    # Verbatim source excerpts still validate cleanly after timestamp clarification.
    evidence = _verify_draft_sources(
        {
            "content": "逆向短线把波光拉出层次，看得出画得很克制。",
            "sources": [
                {
                    "source_id": f"video:{BV2}",
                    "source_excerpt": "逆向短线把波光拉出层次",
                    "caption_excerpt": "逆向短线把波光拉出层次",
                }
            ],
        },
        "逆向短线把波光拉出层次，看得出画得很克制。",
        by_id,
    )
    assert len(evidence) == 1


async def test_native_editorial_gate_wire_separates_intent_from_drafting_and_caps_budget(browsing, monkeypatch):
    dynamics, char = _configure_dynamics(browsing, auto_publish=True)
    excerpt = "海湾灯塔的旋转棱镜靠水银槽承重，转起来几乎没有摩擦声"
    _seed_video(dynamics.store, char["id"], BV1, "灯塔棱镜拆解", [{"start": 18, "text": excerpt}], duration=215)
    enqueued = []
    monkeypatch.setattr(browsing.sends, "enqueue", lambda *args: enqueued.append(args))

    # Case 1: Stage 1 chooses wait -> 1 lightweight HTTP call only, zero drafting!
    requests_wait = []

    def handle_wait(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        requests_wait.append(body)
        return _ok_response(
            [
                _choose_action(
                    "decide_dynamic_editorial",
                    decision="wait",
                    reason="这条只是常规机械介绍，暂时没有想补充的独立观点",
                    source_ids=[],
                    angle="",
                    opening_approach="",
                    next_evaluation_seconds=1800,
                )
            ],
            resp_id="wait-1",
        )

    client = await _attach_wire_client(browsing, handle_wait)
    try:
        dec_wait = await dynamics.evaluate(manual=False)
    finally:
        await client.close()

    assert len(requests_wait) == 1
    stage1_req = requests_wait[0]
    assert stage1_req["max_output_tokens"] <= EDITORIAL_INTENT_MAX_TOKENS
    stage1_choices = stage1_req["tools"][0]["parameters"]["properties"]["action"]["anyOf"]
    assert {item["properties"]["name"]["enum"][0] for item in stage1_choices} == {DYNAMIC_EDITORIAL_TOOL["name"]}
    stage1_wire_text = json.dumps(stage1_req["input"], ensure_ascii=False)
    assert "style_patterns" in stage1_wire_text
    assert "max_posts_per_day" not in stage1_wire_text and "attempts_24h" not in stage1_wire_text
    assert dec_wait["action"] == "wait" and dec_wait["post_id"] is None
    assert dec_wait["wait_kind"] == "editorial"
    assert dec_wait["editorial_intent"]["decision"] == "wait"
    assert dec_wait["continuation"]["state"] == "deferred"
    assert not enqueued
    audit = analyze_database(dynamics.store)
    assert audit["decisions"][-1]["intent_category"] == "subjective_wait"

    # Case 2: Stage 1 chooses draft on single video with concrete angle -> Stage 2 drafts & enqueues!
    dynamics.store.set("dynamic_schedule", {"next_evaluation_at": 0, "backoff_until": None, "last_error": None})
    requests_draft = []

    def handle_draft(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        requests_draft.append(body)
        if len(requests_draft) == 1:
            return _ok_response(
                [
                    _choose_action(
                        "decide_dynamic_editorial",
                        decision="draft",
                        reason="水银槽承重几乎无摩擦的巧思值得单聊",
                        source_ids=[f"video:{BV1}"],
                        angle="单聊旋转棱镜靠水银槽承重消掉摩擦的设计巧思",
                        opening_approach="direct_detail",
                        next_evaluation_seconds=1800,
                    )
                ],
                resp_id="draft-s1",
            )
        return _ok_response(
            [
                responses_wire_call(body,
                    "submit_dynamic_draft",
                    disposition="post",
                    content="靠水银槽托住整组旋转棱镜来消掉摩擦声，这种老机械的克制巧思越琢磨越着迷。",
                    sources=[
                        {
                            "source_id": f"video:{BV1}",
                            "source_excerpt": excerpt,
                            "caption_excerpt": "靠水银槽托住整组旋转棱镜来消掉摩擦声",
                        }
                    ],
                )
            ],
            resp_id="draft-s2",
        )

    client2 = await _attach_wire_client(browsing, handle_draft)
    try:
        dec_post = await dynamics.evaluate(manual=False)
    finally:
        await client2.close()

    assert len(requests_draft) == 2
    assert requests_draft[0]["max_output_tokens"] <= EDITORIAL_INTENT_MAX_TOKENS
    s2_tool_names = responses_wire_actions(requests_draft[1])
    assert "submit_dynamic_draft" in s2_tool_names and DYNAMIC_EDITORIAL_TOOL["name"] not in s2_tool_names
    assert "单聊旋转棱镜靠水银槽承重消掉摩擦的设计巧思" in json.dumps(requests_draft[1]["input"], ensure_ascii=False)
    assert dec_post["action"] == "post" and dec_post["post_id"] is not None
    assert dec_post["reason"] == "水银槽承重几乎无摩擦的巧思值得单聊"
    assert dec_post["wait_kind"] is None
    assert dec_post["editorial_intent"]["angle"] == "单聊旋转棱镜靠水银槽承重消掉摩擦的设计巧思"
    post = dynamics._post(dec_post["post_id"])
    assert post["presentation"]["editorial_intent"]["opening_approach"] == "direct_detail"
    assert enqueued == [("dynamics", post["id"])]

    # Case 3: Zero-video standalone life thought succeeds through Stage 1 -> Stage 2!
    dynamics.store.execute("DELETE FROM browsing_video_progress")
    dynamics.store.set("dynamic_schedule", {"next_evaluation_at": 0, "backoff_until": None, "last_error": None})
    requests_zero = []

    def handle_zero(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        requests_zero.append(body)
        if len(requests_zero) == 1:
            return _ok_response(
                [
                    _choose_action(
                        "decide_dynamic_editorial",
                        decision="draft",
                        reason="傍晚风铃错开半拍的节奏很有画面感",
                        source_ids=[],
                        angle="写傍晚窗边风铃和走廊脚步错开半拍的安静感",
                        opening_approach="daily_moment",
                        next_evaluation_seconds=1800,
                    )
                ],
                resp_id="zero-s1",
            )
        return _ok_response(
            [
                responses_wire_call(body,
                    "submit_dynamic_draft",
                    disposition="post",
                    content="窗边风铃慢半拍撞上的那一刻，连走廊里的脚步声都像跟着放轻了。",
                    sources=[],
                )
            ],
            resp_id="zero-s2",
        )

    client3 = await _attach_wire_client(browsing, handle_zero)
    try:
        dec_zero = await dynamics.evaluate(manual=False)
    finally:
        await client3.close()

    assert len(requests_zero) == 2
    zero_choices = requests_zero[0]["tools"][0]["parameters"]["properties"]["action"]["anyOf"]
    assert {item["properties"]["name"]["enum"][0] for item in zero_choices} == {DYNAMIC_EDITORIAL_TOOL["name"]}
    assert requests_zero[0]["max_output_tokens"] <= EDITORIAL_INTENT_MAX_TOKENS
    zero_post = dynamics._post(dec_zero["post_id"])
    assert zero_post["source_ids"] == []
    assert zero_post["presentation"]["editorial_intent"]["opening_approach"] == "daily_moment"
    assert enqueued[-1] == ("dynamics", zero_post["id"])


@pytest.mark.parametrize("native", [True, False])
async def test_editorial_gate_collect_merge_and_direct_shelve_parity(browsing, monkeypatch, native):
    dynamics, char = _configure_dynamics(browsing, auto_publish=False)
    save_observation_policy(dynamics.store, {"enabled": True})
    excerpt = "鼠标停在桌面文件夹上三十秒没有任何操作"
    _seed_video(dynamics.store, char["id"], BV1, "无声桌面录屏", [{"start": 10, "text": excerpt}])
    ledger = ObservationLedger(dynamics.store)
    obs = await BilibiliSightingsPlugin(ledger=ledger, store=dynamics.store).collect(
        ObservationContext(character_id=char["id"], account_id=ACCOUNT, now_ts=time.time())
    )
    ledger.record_many(obs)
    sid = f"video:{BV1}"

    calls = []

    async def _run_with_payload(payload: dict):
        if native:
            client = await _attach_wire_client(
                browsing,
                lambda req: (
                    calls.append(json.loads(req.content)),
                    _ok_response([_choose_action("decide_dynamic_editorial", **payload)]),
                )[1],
            )
            return client
        monkeypatch.setattr(dynamics.runtime, "operation_responses", None, raising=False)
        monkeypatch.setattr(dynamics.runtime, "responses_client", None, raising=False)

        async def generate_json(messages, schema, *, max_tokens):
            calls.append({"messages": messages, "schema": schema, "max_tokens": max_tokens})
            return payload

        monkeypatch.setattr(dynamics.runtime.operation_llm, "generate_json", generate_json)
        return None

    # Direct shelve on an uncollected video immediately shelves it and excludes both video & obs twin.
    client = await _run_with_payload(
        {
            "decision": "shelve",
            "reason": "无声停顿录屏没有可展开的公共价值，直接搁置",
            "source_ids": [sid],
            "angle": "",
            "opening_approach": "",
            "next_evaluation_seconds": 1800,
        }
    )
    try:
        dec_shelve = await dynamics.evaluate(manual=False)
    finally:
        if client:
            await client.close()

    assert len(calls) == 1
    assert dec_shelve["action"] == "shelve" and dec_shelve["post_id"] is None
    assert dec_shelve["wait_kind"] == "editorial"
    assert dec_shelve["editorial_intent"]["decision"] == "shelve"
    interest = next(item for item in dynamics.interest_list() if item["source_id"] == sid)
    assert interest["state"] == "shelved"
    pool_ids = [item["id"] for item in dynamics._candidate_pool([], False)]
    assert sid not in pool_ids and not any(item.startswith("obs:bili_watch:") for item in pool_ids)

    # Second video: collect -> merge in 1 lightweight call each, zero drafts!
    _seed_video(dynamics.store, char["id"], BV2, "潮汐叶片记录", [{"start": 12, "text": "退潮时叶片反向转动"}])
    sid2 = f"video:{BV2}"
    for action_name, expected_version in (("collect", 1), ("merge", 2)):
        dynamics.store.set("dynamic_schedule", {"next_evaluation_at": 0, "backoff_until": None, "last_error": None})
        before = len(calls)
        c = await _run_with_payload(
            {
                "decision": action_name,
                "reason": f"先把这条素材{action_name}下来，等后续相关记录",
                "source_ids": [sid2],
                "angle": "",
                "opening_approach": "",
                "next_evaluation_seconds": 1800,
            }
        )
        try:
            dec = await dynamics.evaluate(manual=False)
        finally:
            if c:
                await c.close()
        assert len(calls) == before + 1
        assert dec["action"] == action_name and dec["post_id"] is None
        row = next(item for item in dynamics.interest_list() if item["source_id"] == sid2)
        assert (row["state"], row["version"]) == ("following", expected_version)

    assert dynamics.store.one("SELECT COUNT(*) AS n FROM dynamic_posts")["n"] == 0


def test_validate_editorial_intent_rejects_invalid_and_forged_inputs():
    sources = [{"id": f"video:{BV1}"}]
    for bad in (
        {"decision": "publish_now", "reason": "x", "source_ids": [], "angle": "", "opening_approach": ""},
        {"decision": "draft", "reason": "缺切入点", "source_ids": [f"video:{BV1}"], "angle": "  ", "opening_approach": ""},
        {"decision": "wait", "reason": "沉默", "source_ids": [], "angle": "不应带切入点", "opening_approach": ""},
        {"decision": "collect", "reason": "空来源", "source_ids": [], "angle": "", "opening_approach": ""},
        {"decision": "shelve", "reason": "越权来源", "source_ids": ["video:BV9999999999"], "angle": "", "opening_approach": ""},
    ):
        with pytest.raises(ValueError):
            validate_editorial_intent(bad, sources)


@pytest.mark.parametrize("native", [True, False])
async def test_editorial_gate_consistent_across_reconsideration_and_closeout(browsing, monkeypatch, native):
    dynamics, char = _configure_dynamics(browsing, auto_publish=True)
    excerpt = "盐度升高后鸡蛋慢慢立在杯子中间"
    _seed_video(dynamics.store, char["id"], BV1, "盐水浮力实验", [{"start": 15, "text": excerpt}], for_closeout=True)
    sid = f"video:{BV1}"
    source = next(item for item in dynamics._sources() if item["id"] == sid)

    # 1. Reconsideration of a due deferred autonomous draft enters Stage 1 and can wait directly (1 call).
    deferred_post_id = dynamics._save_decision(
        char,
        False,
        {"action": "post", "reason": "旧草稿", "content": "旧的盐水草稿。", "source_ids": [sid], "next_evaluation_seconds": 1800},
        [source],
        account_id=ACCOUNT,
        decide_image=False,
    )["post_id"]
    assert dynamics.defer_autonomous(deferred_post_id, SendLimitReached("暂缓", time.time() - 5))
    dynamics.store.set("dynamic_schedule", {"next_evaluation_at": 0, "backoff_until": None, "last_error": None})

    reconsider_calls = []
    if native:
        client = await _attach_wire_client(
            browsing,
            lambda req: (
                reconsider_calls.append(json.loads(req.content)),
                _ok_response(
                    [
                        _choose_action(
                            "decide_dynamic_editorial",
                            decision="wait",
                            reason="延期后再看没有新进展，先放下",
                            source_ids=[],
                            angle="",
                            opening_approach="",
                            next_evaluation_seconds=1800,
                        )
                    ]
                ),
            )[1],
        )
    else:
        client = None
        monkeypatch.setattr(dynamics.runtime, "operation_responses", None, raising=False)
        monkeypatch.setattr(dynamics.runtime, "responses_client", None, raising=False)

        async def decide_wait(messages, schema, *, max_tokens):
            reconsider_calls.append({"messages": messages, "schema": schema, "max_tokens": max_tokens})
            return {
                "decision": "wait",
                "reason": "延期后再看没有新进展，先放下",
                "source_ids": [],
                "angle": "",
                "opening_approach": "",
                "next_evaluation_seconds": 1800,
            }

        monkeypatch.setattr(dynamics.runtime.operation_llm, "generate_json", decide_wait)

    try:
        dec_reconsider = await dynamics.evaluate(manual=False)
    finally:
        if client:
            await client.close()

    assert len(reconsider_calls) == 1
    assert dec_reconsider["action"] == "wait" and dec_reconsider["wait_kind"] == "editorial"
    assert dynamics._post(deferred_post_id)["reconsidered_by"] == dec_reconsider["id"]

    # 2. Schedule closeout runs the exact same Stage 1 -> Stage 2 flow on BOTH native and structured!
    now = time.time()
    start = now - 1800
    schedule = await browsing.schedules.create(
        {
            "kind": "duration",
            "duration_minutes": 30,
            "scope_discovery": False,
            "closeout": {"dynamic_mode": "automatic", "video_mode": "off"},
        },
        now=start,
    )
    run_id = f"closeout-{'native' if native else 'struct'}"
    dynamics.store.execute(
        "INSERT INTO operation_schedule_closeouts("
        "id,schedule_id,account_id,character_id,character_version,period_start_at,period_end_at,period_timezone,"
        "config,dynamic_status,video_status,cancelled) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,0)",
        (
            run_id, schedule["id"], ACCOUNT, char["id"], char["version"],
            start, now, "Asia/Taipei",
            dump({"dynamic_mode": "automatic", "video_mode": "off"}),
            "pending", "skipped",
        ),
    )
    run = dynamics.store.one("SELECT * FROM operation_schedule_closeouts WHERE id=?", (run_id,))
    brief = public_period_brief(dynamics.store, run)
    closeout_calls = []

    if native:
        def handle_closeout(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content)
            closeout_calls.append(body)
            if len(closeout_calls) == 1:
                return _ok_response(
                    [
                        _choose_action(
                            "decide_dynamic_editorial",
                            decision="draft",
                            reason="鸡蛋悬浮在杯中的瞬间挺有意思",
                            source_ids=[f"watch:{BV1}"],
                            angle="聊聊盐度刚过临界点时鸡蛋慢慢立起来的那一秒",
                            opening_approach="direct_detail",
                            next_evaluation_seconds=1800,
                        )
                    ]
                )
            return _ok_response(
                [
                    _choose_action(
                        "submit_dynamic_draft",
                        disposition="post",
                        content="《盐水浮力实验》里鸡蛋刚过临界点立在杯子正中的那一秒，比直接浮到水面更有意思。",
                        sources=[
                            {
                                "source_id": f"watch:{BV1}",
                                "source_excerpt": "盐水浮力实验",
                                "caption_excerpt": "盐水浮力实验",
                            }
                        ],
                    )
                ]
            )

        c2 = await _attach_wire_client(browsing, handle_closeout)
    else:
        c2 = None

        async def handle_closeout_struct(messages, schema, *, max_tokens):
            closeout_calls.append({"messages": messages, "schema": schema, "max_tokens": max_tokens})
            if len(closeout_calls) == 1:
                return {
                    "decision": "draft",
                    "reason": "鸡蛋悬浮在杯中的瞬间挺有意思",
                    "source_ids": [f"watch:{BV1}"],
                    "angle": "聊聊盐度刚过临界点时鸡蛋慢慢立起来的那一秒",
                    "opening_approach": "direct_detail",
                    "next_evaluation_seconds": 1800,
                }
            return {
                "action": "post",
                "reason": "分享近期经历与互动",
                "content": "《盐水浮力实验》里鸡蛋刚过临界点立在杯子正中的那一秒，比直接浮到水面更有意思。",
                "source_ids": [f"watch:{BV1}"],
                "points": [{"text": "盐水浮力实验", "source_ids": [f"watch:{BV1}"]}],
                "next_evaluation_seconds": 1800,
            }

        monkeypatch.setattr(dynamics.runtime.operation_llm, "generate_json", handle_closeout_struct)

    try:
        closeout_draft = await dynamics.prepare_schedule_closeout(run, brief, char, guard=lambda: None)
    finally:
        if c2:
            await c2.close()

    assert len(closeout_calls) == 2
    assert closeout_draft is not None and not closeout_draft["error"]
    assert closeout_draft["reason"] == "鸡蛋悬浮在杯中的瞬间挺有意思"
    assert closeout_draft["presentation"]["editorial_intent"]["opening_approach"] == "direct_detail"

    # Publish closeout succeeds cleanly (presentation matches _closeout_presentation).
    sent = []

    async def fake_publish(_adapter, text, *, before_send):
        before_send()
        sent.append(text)
        return {"dynamic_id": "556677"}

    monkeypatch.setattr(publisher, "publish_text", fake_publish)
    published = await dynamics.publish_schedule_closeout(closeout_draft, lambda: char)
    assert published["status"] == "published" and len(sent) == 1


async def test_manual_operator_topic_stage2_recovery_and_rule_wait_diagnostics(browsing, monkeypatch):
    dynamics, char = _configure_dynamics(browsing, auto_publish=False)
    excerpt = "潮汐发电机叶片在退潮时反向旋转"
    _seed_video(dynamics.store, char["id"], BV1, "潮汐叶片实拍", [{"start": 12, "text": excerpt}])

    # 1. Manual evaluation skips Stage 1 completely (1 direct drafting call).
    manual_calls = []

    def handle_manual(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        manual_calls.append(body)
        return _ok_response(
            [
                responses_wire_call(body,
                    "submit_dynamic_draft",
                    disposition="post",
                    content="退潮时叶片反向旋转发电这个细节挺耐看。",
                    sources=[{"source_id": f"video:{BV1}", "source_excerpt": excerpt, "caption_excerpt": "退潮时叶片反向旋转"}],
                )
            ]
        )

    c_manual = await _attach_wire_client(browsing, handle_manual)
    try:
        dec_manual = await dynamics.evaluate(manual=True)
    finally:
        await c_manual.close()

    assert len(manual_calls) == 1
    assert DYNAMIC_EDITORIAL_TOOL["name"] not in responses_wire_actions(manual_calls[0])
    assert dec_manual["post_id"] is not None and dec_manual["editorial_intent"] is None

    # 2. Operator topic skips Stage 1 completely.
    op_calls = []

    def handle_op(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        op_calls.append(body)
        return _ok_response(
            [responses_wire_call(body, "submit_dynamic_draft", disposition="post", content="按约定聊聊今天的潮汐观察。", sources=[])]
        )

    c_op = await _attach_wire_client(browsing, handle_op)
    try:
        op_post = await dynamics.create_operator_draft(char, "req-ed-1", "聊聊今天的潮汐观察", account=ACCOUNT)
    finally:
        await c_op.close()

    assert len(op_calls) == 1 and op_post["status"] == "pending_review"

    # 3. Stage 2 interruption recovers cleanly WITHOUT re-running Stage 1!
    dynamics.store.execute("DELETE FROM dynamic_posts")
    dynamics.store.set("dynamic_schedule", {"next_evaluation_at": 0, "backoff_until": None, "last_error": None})
    recovery_calls = []

    def handle_recovery(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        recovery_calls.append(body)
        if len(recovery_calls) == 1:
            return _ok_response(
                [
                    _choose_action(
                        "decide_dynamic_editorial",
                        decision="draft",
                        reason="叶片反向旋转的物理反差很有趣",
                        source_ids=[f"video:{BV1}"],
                        angle="单写退潮反向旋转的设计反差",
                        opening_approach="direct_detail",
                        next_evaluation_seconds=1800,
                    )
                ]
            )
        if len(recovery_calls) == 2:
            raise httpx.ConnectError("transient network drop in Stage 2")
        return _ok_response(
            [
                responses_wire_call(body,
                    "submit_dynamic_draft",
                    disposition="post",
                    content="退潮时叶片反向旋转照样发电，这种双向借力的设计真干脆。",
                    sources=[{"source_id": f"video:{BV1}", "source_excerpt": excerpt, "caption_excerpt": "退潮时叶片反向旋转"}],
                )
            ]
        )

    c_rec = await _attach_wire_client(browsing, handle_recovery)
    try:
        interrupted = await dynamics.evaluate(manual=False)
        assert interrupted["status"] == "checkpoint" and interrupted["post_id"] is None
        assert interrupted["wait_kind"] == "checkpoint"
        assert interrupted["editorial_intent"]["decision"] == "draft"
        resumed = await dynamics.resume_continuation(
            f"generation:{interrupted['id']}", interrupted["generation_continuation_id"],
        )
    finally:
        await c_rec.close()

    # Only 3 calls total: Stage 1 (ok) -> Stage 2 (ConnectError) -> Resumed Stage 2 (ok). Stage 1 NOT re-run!
    assert len(recovery_calls) == 3
    assert "submit_dynamic_draft" in responses_wire_actions(recovery_calls[2])
    assert DYNAMIC_EDITORIAL_TOOL["name"] not in responses_wire_actions(recovery_calls[2])
    assert resumed["decision"]["post_id"] is not None
    assert resumed["decision"]["reason"] == "叶片反向旋转的物理反差很有趣"

    # 4. Rule gate wait (quiet window) produces wait_kind == "rule_gate" with 0 model calls.
    await dynamics.set_policy({"enabled": True, "auto_publish": False, "quiet_window_enabled": True})
    dynamics.store.set("dynamic_schedule", {"next_evaluation_at": 0, "backoff_until": None, "last_error": None})
    night_ts = datetime(2026, 12, 20, 2, 30, tzinfo=ZoneInfo("Asia/Taipei")).timestamp()
    monkeypatch.setattr("time.time", lambda: night_ts)
    dec_rule = await dynamics.evaluate(manual=False)
    assert dec_rule["action"] == "wait"
    assert dec_rule["wait_kind"] == "rule_gate"
    assert dec_rule["editorial_intent"] is None


async def test_source_revocation_between_stage1_and_stage2_aborts_draft(browsing, monkeypatch):
    dynamics, char = _configure_dynamics(browsing, auto_publish=True)
    mem_id = public_memory(dynamics, "窗台上的纸船被海风吹翻了一次。")
    sid = f"memory:{mem_id}"
    calls = []

    def handle_revoke(request: httpx.Request) -> httpx.Response:
        calls.append(json.loads(request.content))
        if len(calls) == 1:
            # Revoke public authorization right after Stage 1 decides to draft!
            dynamics.mark_memory(mem_id, False)
            return _ok_response(
                [
                    _choose_action(
                        "decide_dynamic_editorial",
                        decision="draft",
                        reason="纸船被吹翻的小插曲挺可爱",
                        source_ids=[sid],
                        angle="写窗台纸船被海风吹翻的小瞬间",
                        opening_approach="daily_moment",
                        next_evaluation_seconds=1800,
                    )
                ]
            )
        pytest.fail("Stage 2 should not run after source authorization is revoked")

    c = await _attach_wire_client(browsing, handle_revoke)
    try:
        dec = await dynamics.evaluate(manual=False)
    finally:
        await c.close()

    assert len(calls) == 1
    assert dec["action"] == "error" and dec["post_id"] is None
    assert dynamics.store.one("SELECT COUNT(*) AS n FROM dynamic_posts")["n"] == 0


def test_editorial_topic_switch_remains_reviewable_and_watch_projection_equivalent():
    data = {"action": "post", "source_ids": ["memory:2"],
            "editorial_decision": {"decision": "draft", "source_ids": ["memory:1"]}}
    sources = [{"id": "memory:1"}, {"id": "memory:2"}]
    assert editorial_alignment_review(data, sources)
    assert editorial_alignment_review(data | {"source_ids": ["memory:1", "memory:2"]}, sources) is None
    watched = {"id": f"video:{BV1}", "type": "watched_video", "video": {"bvid": BV1}}
    projection = {"id": f"watch:{BV1}", "type": "closeout_event", "event_kind": "watched_video",
                  "reference": {"resource": BV1}}
    assert editorial_alignment_review(data | {"source_ids": [watched["id"]], "editorial_decision": {
        "decision": "draft", "source_ids": [projection["id"]]}}, [watched, projection]) is None


async def test_native_completed_draft_saved_if_admission_closes_at_response(browsing):
    dynamics, char = _configure_dynamics(browsing, auto_publish=True)
    mem_id = public_memory(dynamics, "窗台上的纸船被海风吹翻了一次。")
    sid = f"memory:{mem_id}"
    calls = []
    body = "窗台上的纸船被海风吹翻了一次。想给它折个压住角的小船底。"

    def handle_response(request: httpx.Request) -> httpx.Response:
        calls.append(json.loads(request.content))
        if len(calls) == 1:
            return _ok_response([_choose_action("decide_dynamic_editorial", decision="draft", reason="小插曲",
                source_ids=[sid], angle="纸船折角", opening_approach="daily_moment", next_evaluation_seconds=1800)])
        dynamics.operations.configure({"enabled": False})
        return _ok_response([responses_wire_call(calls[-1], "submit_dynamic_draft", content=body, disposition="post",
            sources=[{"source_id": sid, "source_excerpt": "纸船被海风吹翻了一次", "caption_excerpt": "纸船被海风吹翻了一次"}])])

    client = await _attach_wire_client(browsing, handle_response)
    try:
        decision = await dynamics.evaluate(manual=False)
    finally:
        await client.close()
    assert len(calls) == 2
    assert decision["post_id"]
    assert dynamics._post(decision["post_id"])["content"] == body
    assert dynamics._post(decision["post_id"])["status"] == "pending_review"


@pytest.mark.parametrize("close_after", [1, 2])
async def test_structured_admission_checked_between_requests_but_completed_draft_retained(browsing, monkeypatch, close_after):
    dynamics, _ = _configure_dynamics(browsing, auto_publish=True)
    mem_id = public_memory(dynamics, "窗台上的纸船被海风吹翻了一次。")
    sid = f"memory:{mem_id}"
    monkeypatch.setattr(dynamics.runtime, "operation_responses", None, raising=False)
    monkeypatch.setattr(dynamics.runtime, "responses_client", None, raising=False)
    calls = []
    body = "纸船被海风吹翻了一次。给它折个压住角的小船底。"

    async def generate(messages, schema, *, max_tokens):
        calls.append(schema)
        if len(calls) == close_after:
            dynamics.operations.configure({"enabled": False})
        if len(calls) == 1:
            return {"decision": "draft", "reason": "小插曲", "source_ids": [sid], "angle": "纸船折角",
                    "opening_approach": "daily_moment", "next_evaluation_seconds": 1800}
        return {"action": "post", "reason": "纸船故事", "content": body, "source_ids": [sid],
                "points": [{"text": "纸船被海风吹翻了一次", "source_ids": [sid]}], "next_evaluation_seconds": 1800}

    monkeypatch.setattr(dynamics.runtime.operation_llm, "generate_json", generate)
    decision = await dynamics.evaluate(manual=False)
    assert len(calls) == close_after
    if close_after == 1:
        assert decision["post_id"] is None
    else:
        assert dynamics._post(decision["post_id"])["content"] == body
        assert dynamics._post(decision["post_id"])["status"] == "pending_review"


async def test_stage2_can_still_abort_after_stage1_draft_and_closeout_can_silence_in_one_call(browsing):
    dynamics, char = _configure_dynamics(browsing, auto_publish=True)
    excerpt = "海湾灯塔的棱镜靠水银槽承重"
    _seed_video(dynamics.store, char["id"], BV1, "灯塔棱镜", [{"start": 20, "text": excerpt}], for_closeout=True)

    # 1. Stage 1 picks draft, Stage 2 changes mind via skip_reply -> editorial wait, 0 drafts.
    calls = []

    def handle_abort(request: httpx.Request) -> httpx.Response:
        calls.append(json.loads(request.content))
        if len(calls) == 1:
            return _ok_response(
                [
                    _choose_action(
                        "decide_dynamic_editorial",
                        decision="draft",
                        reason="先试试围绕水银槽切入",
                        source_ids=[f"video:{BV1}"],
                        angle="聊聊水银槽承重",
                        opening_approach="direct_detail",
                        next_evaluation_seconds=1800,
                    )
                ]
            )
        return _ok_response(
            [responses_wire_call(calls[-1], "skip_reply", reason="no_interest", explanation="落笔时觉得视角还不够完整，先不发")]
        )

    c1 = await _attach_wire_client(browsing, handle_abort)
    try:
        dec = await dynamics.evaluate(manual=False)
    finally:
        await c1.close()

    assert len(calls) == 2
    assert dec["action"] == "wait" and dec["post_id"] is None and dec["wait_kind"] == "editorial"
    assert "不够完整" in dec["reason"]

    # 2. Closeout Stage 1 chooses wait -> 1 call only, returns None, audited as schedule_closeout + subjective_wait.
    now = time.time()
    run = {
        "id": "closeout-silent-1",
        "account_id": ACCOUNT,
        "character_id": char["id"],
        "character_version": char["version"],
        "period_timezone": "Asia/Taipei",
        "period_start_at": now - 1800,
        "period_end_at": now,
        "dynamic_retry_at": 0,
    }
    closeout_calls = []

    def handle_silent_closeout(request: httpx.Request) -> httpx.Response:
        closeout_calls.append(json.loads(request.content))
        return _ok_response(
            [
                _choose_action(
                    "decide_dynamic_editorial",
                    decision="wait",
                    reason="收尾回顾没有值得单独成篇的新观点，直接沉默",
                    source_ids=[],
                    angle="",
                    opening_approach="",
                    next_evaluation_seconds=1800,
                )
            ]
        )

    c2 = await _attach_wire_client(browsing, handle_silent_closeout)
    try:
        draft = await dynamics.prepare_schedule_closeout(run, public_period_brief(dynamics.store, run), char, guard=lambda: None)
    finally:
        await c2.close()

    assert draft is None and len(closeout_calls) == 1
    audit = analyze_database(dynamics.store)
    last = audit["decisions"][-1]
    assert last["entry_point"] == "schedule_closeout" and last["intent_category"] == "subjective_wait"
