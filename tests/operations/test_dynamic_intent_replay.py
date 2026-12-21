"""Targeted zero-write tests for dynamic expression intent replay and product regressions."""

from __future__ import annotations

import json
import time
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from evaluations.operations.dynamic_intent_replay import (
    DEFAULT_WINDOW_TIMEZONE,
    GENERIC_POST_REASONS,
    SCENARIO_ORDER,
    analyze_database,
    analyze_decision_transitions,
    analyze_source_composition,
    canonical_source_ref,
    classify_decision_record,
    identify_entry_point,
    main,
    run_dynamic_intent_replay,
)
from tests.support.operations_helpers import browsing as browsing
from tuber_studio.agent.observations.bilibili_sightings import BilibiliSightingsPlugin
from tuber_studio.core.observations import ObservationContext, ObservationItem
from tuber_studio.core.store import dump
from tuber_studio.infra.inference.responses_provider import FunctionCall, ResponseTurn
from tuber_studio.operations.channels.comments.timeline import observe_thread
from tuber_studio.operations.channels.dynamics.dedup import (
    dedupe_watched_video_projections,
    filter_auto_dynamic_sources,
    recent_consumed_source_ids,
)
from tuber_studio.operations.channels.dynamics.observation_sources import promote_observation_to_dynamic_draft
from tuber_studio.operations.kernel.closeout_material import public_period_brief
from tuber_studio.persona.memory.observations import ObservationLedger, save_observation_policy


def test_canonical_source_ref_collapses_public_observation_and_watched_video_same_bv():
    bvid = "BV00TEST1234"
    watched = {
        "id": f"video:{bvid}", "type": "watched_video",
        "video": {"bvid": bvid, "title": "灯塔实验"},
        "source_url": f"https://www.bilibili.com/video/{bvid}", "material_version": "ver-1",
    }
    obs_watch = {
        "id": "obs:bili_watch:abc123", "type": "public_observation",
        "observation_kind": "watched_video_highlight",
        "source_url": f"https://www.bilibili.com/video/{bvid}", "reference": {"resource": bvid},
    }
    closeout_watch = {
        "id": f"watch:{bvid}", "type": "closeout_event", "event_kind": "watched_video",
        "source_url": f"https://www.bilibili.com/video/{bvid}", "reference": {"resource": bvid},
    }

    assert canonical_source_ref(watched)["canonical_key"] == f"video:{bvid}"
    assert canonical_source_ref(obs_watch)["canonical_key"] == f"video:{bvid}"
    assert canonical_source_ref(closeout_watch)["canonical_key"] == f"video:{bvid}"

    only_watch = analyze_source_composition([watched])
    overlapped = analyze_source_composition([watched, obs_watch])
    assert overlapped["raw_source_count"] == 2
    assert overlapped["distinct_resource_count"] == 1
    assert overlapped["material_bucket"] == "single_video"
    assert overlapped["has_public_observation_watched_video_overlap"] is True
    assert overlapped["structure_fingerprint"] == only_watch["structure_fingerprint"]

    followup_comment = {
        "id": "obs:bili_followup:xyz789", "type": "public_observation",
        "observation_kind": "own_post_followup",
        "source_url": f"https://www.bilibili.com/video/{bvid}#reply991",
        "reference": {"resource": bvid, "comment_id": "991"},
    }
    video_plus_comment = analyze_source_composition([watched, followup_comment])
    assert video_plus_comment["distinct_resource_count"] == 2
    assert video_plus_comment["material_bucket"] == "multi_material"
    assert video_plus_comment["has_public_observation_watched_video_overlap"] is False

    standalone = analyze_source_composition([])
    assert standalone["material_bucket"] == "zero_video" and standalone["is_standalone"] is True

    non_video = analyze_source_composition([
        followup_comment, {"id": "memory:42", "type": "public_memory", "text": "旧船票"},
    ])
    assert non_video["material_bucket"] == "zero_video" and non_video["is_multi_material"] is True


@pytest.mark.parametrize(
    "decision,continuation,expected_category,expected_subtype",
    [
        ({"id": 1, "action": "wait", "manual": 0, "reason": "尚未达到角色动态最小发布间隔", "evaluation_account_id": "900"}, None, "system_quota_interval_wait", "min_interval"),
        ({"id": 2, "action": "wait", "manual": 0, "reason": "角色已达到24小时动态发布上限", "evaluation_account_id": "900"}, None, "system_quota_interval_wait", "quota_limit"),
        ({"id": 3, "action": "wait", "manual": 0, "reason": "当前处于动态夜间静默时段（23:30–09:00），顺延至次日 09:00 评估", "evaluation_account_id": "900"}, None, "system_quota_interval_wait", "quiet_window"),
        ({"id": 4, "action": "wait", "manual": 0, "reason": "所选素材近期已有动态或待发稿，跳过重复分享", "evaluation_account_id": "900"}, {"state": "completed", "binding": json.dumps({"manual": False, "context": {"sources": []}})}, "system_dedup_wait", "post_generation_dedup"),
        ({"id": 5, "action": "wait", "manual": 0, "reason": "本次运营生成已保留检查点", "evaluation_account_id": "900"}, {"state": "checkpoint", "binding": json.dumps({"manual": False, "context": {"sources": []}})}, "checkpoint_wait", "checkpoint"),
        ({"id": 6, "action": "wait", "manual": 0, "reason": "今天只看了一条普通切片，没有想展开的新观点", "evaluation_account_id": "900"}, {"state": "deferred", "binding": json.dumps({"manual": False, "context": {"sources": []}})}, "subjective_wait", "model_declined"),
        ({"id": 7, "action": "wait", "manual": 0, "reason": "历史无上下文记录的暂缓说明", "evaluation_account_id": "900"}, None, "unknown_wait", "insufficient_structural_evidence"),
    ],
)
def test_distinguishes_subjective_wait_system_wait_dedup_checkpoint_and_unknown(
    decision, continuation, expected_category, expected_subtype
):
    rec = classify_decision_record(decision, continuation=continuation)
    assert rec["intent_category"] == expected_category
    assert rec["wait_subtype"] == expected_subtype


def test_generic_post_reason_flagged_and_classification_independent_of_prose_keywords():
    src = [{"id": "video:BV00TEST1234", "type": "watched_video", "video": {"bvid": "BV00TEST1234"}}]
    cont = {"state": "completed", "binding": json.dumps({"manual": False, "context": {"sources": src}})}
    for template_reason in GENERIC_POST_REASONS:
        rec = classify_decision_record(
            {"id": 10, "action": "post", "manual": 0, "reason": template_reason, "sources": json.dumps(src), "created_at": 1000.0},
            post={"id": 1, "sources": json.dumps(src), "status": "pending_review", "account_id": "900"},
            continuation=cont,
        )
        assert rec["reason_is_generic_template"] is True
        assert rec["intent_category"] == "post_grounded"

    prose_with_quota_words = classify_decision_record(
        {"id": 11, "action": "wait", "manual": 0, "reason": "和额度或间隔无关，单纯觉得这条素材单薄先不发", "created_at": 1000.0},
        continuation={"state": "deferred", "binding": json.dumps({"manual": False, "context": {"sources": src}})},
    )
    assert prose_with_quota_words["intent_category"] == "subjective_wait"


def test_transition_rules_cover_48s_cross_entry_unknown_entry_system_wait_reopen_and_flip():
    src_v1 = [{"id": "video:BV00TEST1234", "type": "watched_video", "video": {"bvid": "BV00TEST1234"}, "material_version": "v1"}]
    src_v2 = [{"id": "video:BV00TEST1234", "type": "watched_video", "video": {"bvid": "BV00TEST1234"}, "material_version": "v2"}]
    src_plus_comment = [*src_v1, {"id": "comment:BV00TEST1234:42:42", "type": "public_comment", "reference": {"resource": "BV00TEST1234", "comment_id": "42"}}]

    def make_rec(did, at, action, *, manual, cont_state, sources, closeout=None, reason="ok"):
        cont = (
            {"state": cont_state, "entity_id": "operations-closeout:r1" if closeout else f"eval-{did}",
             "binding": json.dumps({"manual": bool(manual), "context": {"sources": sources}})}
            if cont_state is not None else None
        )
        post = {"id": did, "sources": json.dumps(sources), "status": "pending_review", "account_id": "900"} if action == "post" else None
        return classify_decision_record(
            {"id": did, "action": action, "manual": manual, "reason": reason,
             "sources": json.dumps(sources if action == "post" else []), "created_at": at,
             "post_id": did if action == "post" else None, "evaluation_account_id": "900", "character_id": "whale"},
            post=post, continuation=cont, closeout=closeout,
        )

    t1 = analyze_decision_transitions([
        make_rec(1, 1000.0, "wait", manual=0, cont_state="deferred", sources=src_v1),
        make_rec(2, 1048.0, "post", manual=0, cont_state="completed", sources=src_v1, closeout={"dynamic_id": 2}),
    ])[0]
    assert t1["elapsed_seconds"] == 48.0 and t1["reversal_verdict"] == "different_entry_point" and t1["is_reversal"] is False

    t2 = analyze_decision_transitions([
        make_rec(3, 2000.0, "wait", manual=None, cont_state=None, sources=src_v1, reason="未标记入口的等待"),
        make_rec(4, 2048.0, "post", manual=0, cont_state="completed", sources=src_v1),
    ])[0]
    assert t2["prior_entry_point"] == "unknown" and t2["reversal_verdict"] == "indeterminate_unknown_entry" and t2["is_reversal"] is False

    t3 = analyze_decision_transitions([
        make_rec(5, 3000.0, "wait", manual=0, cont_state=None, sources=[], reason="尚未达到角色动态最小发布间隔"),
        make_rec(6, 3120.0, "post", manual=0, cont_state="completed", sources=src_v1),
    ])[0]
    assert t3["reversal_verdict"] == "after_system_gate_wait" and t3["is_reversal"] is False

    w_same = make_rec(7, 4000.0, "wait", manual=0, cont_state="deferred", sources=src_v1)
    t4 = analyze_decision_transitions([w_same, make_rec(8, 4120.0, "post", manual=0, cont_state="completed", sources=src_plus_comment)])[0]
    assert t4["reversal_verdict"] == "reopened_with_new_evidence" and t4["is_reversal"] is False

    t5 = analyze_decision_transitions([w_same, make_rec(9, 4180.0, "post", manual=0, cont_state="completed", sources=src_v2)])[0]
    assert t5["reversal_verdict"] == "reopened_with_new_evidence" and t5["is_reversal"] is False

    t6 = analyze_decision_transitions([w_same, make_rec(10, 4060.0, "post", manual=0, cont_state="completed", sources=src_v1)])[0]
    assert t6["reversal_verdict"] == "same_entry_same_structure_flip" and t6["is_reversal"] is True


async def test_watched_video_and_public_observation_merge_without_cutting_comments_or_new_versions(browsing):
    dynamics = browsing.dynamics
    account, bvid, other_bvid = "100", "BV00TEST7701", "BV00TEST7702"
    dynamics.account.display_account_id = lambda: account
    dynamics.account.credentials = {"sessdata": "test", "csrf": "test"}
    char = dynamics._character()
    dynamics.operations.configure({"enabled": True}, account_id=account, character=char)
    save_observation_policy(dynamics.store, {"enabled": True, "own_post_followup_enabled": True})

    t0 = time.time() - 600
    v1_material = {
        "metadata": {"bvid": bvid, "title": "潮间带微距记录", "owner": "潜摄员", "parts": [{"cid": "1", "page": 1}]},
        "parts": [{"cid": "1", "segments": [{"start": 10, "text": "荧光海葵在蓝光下慢慢张开"}]}],
    }
    dynamics.store.execute(
        "INSERT INTO browsing_video_progress(account_id,character_id,bvid,material,decisions,read_state,updated_at) "
        "VALUES(?,?,?,?,'[]','complete',?)", (account, char["id"], bvid, dump(v1_material), t0),
    )
    observe_thread(
        dynamics.store, {"account_id": account, "character_id": char["id"], "round_id": "r-c1"},
        bvid, [{"comment_id": "55101", "user_id": "801", "username": "海葵观察员", "text": "这段蓝光配色好通透"}],
        via="test",
    )
    ledger = ObservationLedger(dynamics.store)
    obs_watch = await BilibiliSightingsPlugin(ledger=ledger, store=dynamics.store).collect(
        ObservationContext(character_id=char["id"], account_id=account, now_ts=t0 + 30)
    )
    # Also seed: (a) own_post_followup on the SAME BV, and (b) standalone watched_video_highlight on another BV without watched_video twin.
    obs_followup = ObservationItem(
        id="obs_fu_same_bv", source_plugin_id="bilibili_sightings", kind="own_post_followup",
        scope="public", fictional=False, title="同视频观众跟进", plain_fact="观众追问蓝光滤镜型号。",
        evidence={"bvid": bvid, "comment_id": "55102", "source_url": f"https://www.bilibili.com/video/{bvid}#reply55102",
                  "verbatim_excerpt": "请问蓝光滤镜是什么型号"},
        self_relevance=0.85, novelty=0.85, surface_policy="proactive_eligible",
        dedup_key=f"fu:{bvid}:55102", occurred_at=t0 + 40, observed_at=t0 + 40,
        character_id=char["id"], account_id=account,
    )
    obs_solo_video = ObservationItem(
        id="obs_solo_other_bv", source_plugin_id="bilibili_sightings", kind="watched_video_highlight",
        scope="public", fictional=False, title="看过《孤立观察视频》", plain_fact="看完了《孤立观察视频》。",
        evidence={"bvid": other_bvid, "url": f"https://www.bilibili.com/video/{other_bvid}"},
        self_relevance=0.75, novelty=0.7, surface_policy="digest_only",
        dedup_key=f"watched_video_highlight:{other_bvid}", occurred_at=t0 + 50, observed_at=t0 + 50,
        character_id=char["id"], account_id=account,
    )
    ledger.record_many([*obs_watch, obs_followup, obs_solo_video])
    obs_watch_id = f"obs:{obs_watch[0].id}"

    # 1. Raw _sources() keeps all real records; _candidate_pool() merges duplicate same-BV obs into video:<bvid>.
    raw_ids = {s["id"] for s in dynamics._sources()}
    assert {f"video:{bvid}", obs_watch_id, f"comment:{bvid}:55101:55101", "obs:obs_fu_same_bv", "obs:obs_solo_other_bv"} <= raw_ids

    pool_ids = {s["id"] for s in dynamics._candidate_pool([], False)}
    assert f"video:{bvid}" in pool_ids
    assert obs_watch_id not in pool_ids
    assert f"comment:{bvid}:55101:55101" in pool_ids
    assert "obs:obs_fu_same_bv" in pool_ids
    assert "obs:obs_solo_other_bv" in pool_ids

    # Explicit bound_ids preserves a pinned obs_watch_id (e.g. deferred or saved interest).
    assert any(s["id"] == obs_watch_id for s in dedupe_watched_video_projections(dynamics._sources(), bound_ids=[obs_watch_id]))

    # 2. Promoting obs_watch_id into a draft consumes BOTH obs_watch_id and unchanged video:<bvid>,
    #    while preserving comments/followups and reopening video:<bvid> on substantial new reading material!
    promoted = promote_observation_to_dynamic_draft(
        dynamics, dynamics.store, observation_id=obs_watch[0].id, character_id=char["id"], account_id=account
    )
    assert promoted["status"] == "pending_review" and dynamics._valid_sources(promoted["post"]) is True

    consumed = recent_consumed_source_ids(dynamics.store, account_id=account, character_id=char["id"])
    rem_same = {s["id"] for s in filter_auto_dynamic_sources(dynamics._sources(), consumed_ids=consumed)}
    assert obs_watch_id not in rem_same and f"video:{bvid}" not in rem_same
    assert f"comment:{bvid}:55101:55101" in rem_same and "obs:obs_fu_same_bv" in rem_same

    v2_material = {
        "metadata": v1_material["metadata"],
        "parts": [{"cid": "1", "segments": [
            {"start": 10, "text": "荧光海葵在蓝光下慢慢张开"},
            {"start": 95, "text": "第二段实拍触手捕食浮游生物全过程"},
        ]}],
    }
    dynamics.store.execute(
        "UPDATE browsing_video_progress SET material=?, updated_at=? WHERE account_id=? AND character_id=? AND bvid=?",
        (dump(v2_material), t0 + 300, account, char["id"], bvid),
    )
    rem_new = {s["id"] for s in filter_auto_dynamic_sources(dynamics._sources(), consumed_ids=consumed)}
    assert f"video:{bvid}" in rem_new and obs_watch_id not in rem_new


async def test_native_dispositions_match_structured_validation_and_reject_forged_values(browsing):
    dynamics = browsing.dynamics
    account, bvid = "100", "BV00TEST8801"
    dynamics.account.display_account_id = lambda: account
    dynamics.account.credentials = {"sessdata": "test", "csrf": "test"}
    char = dynamics._character()
    dynamics.operations.configure({"enabled": True}, account_id=account, character=char)
    await dynamics.set_policy({"enabled": True, "auto_publish": False, "min_post_interval_seconds": 0, "max_posts_per_day": 0})

    excerpt = "手工铜铃浇铸后还要经过三次冷水退火"
    material = {
        "metadata": {"bvid": bvid, "title": "古法铜铃浇铸", "owner": "铸铜匠", "parts": [{"cid": "1", "page": 1}]},
        "parts": [{"cid": "1", "segments": [{"start": 12, "text": excerpt}]}],
    }
    dynamics.store.execute(
        "INSERT INTO browsing_video_progress(account_id,character_id,bvid,material,decisions,read_state,updated_at) "
        "VALUES(?,?,?,?,'[]','complete',?)", (account, char["id"], bvid, dump(material), time.time() - 60),
    )
    sid = f"video:{bvid}"

    def _two_stage(draft_turn):
        async def _create(_inputs, **options):
            if any(tool["name"] == "decide_dynamic_editorial" for tool in options.get("tools") or ()):
                return ResponseTurn("ed", (FunctionCall("c-ed", "decide_dynamic_editorial", {
                    "decision": "draft", "reason": "聊聊铜铃冷水退火",
                    "source_ids": [sid], "angle": "三次冷水退火的工艺细节",
                    "opening_approach": "", "next_evaluation_seconds": 1800,
                }),), "", {})
            return draft_turn
        return _create

    # 1. Forged disposition values MUST be rejected with zero posts and zero interest changes.
    for bad_disp in ("forged_publish", "delete", "wait", 123, ""):
        dynamics.store.set("dynamic_schedule", {"next_evaluation_at": 0, "backoff_until": None, "last_error": None})
        dynamics.runtime.operation_responses = SimpleNamespace(
            create=_two_stage(ResponseTurn(
                "bad", (FunctionCall("c-bad", "submit_dynamic_draft", {
                    "disposition": bad_disp, "content": "三次冷水退火很有意思",
                    "sources": [{"source_id": sid, "source_excerpt": excerpt, "caption_excerpt": "三次冷水退火"}],
                }),), "", {},
            ))
        )
        dec = await dynamics.evaluate(manual=False)
        assert dec["action"] == "error" and dec["post_id"] is None
    assert dynamics.store.all("SELECT * FROM persona_interests") == []

    # 2. Native collect with invitations OR empty sources OR unauthorized source MUST be rejected.
    for invalid_args in (
        {"disposition": "collect", "content": "记住冷水退火", "sources": []},
        {"disposition": "collect", "content": "记住冷水退火",
         "sources": [{"source_id": sid, "source_excerpt": excerpt, "caption_excerpt": "冷水退火"}],
         "invitations": [{"uid": "20", "name": "铸铜匠", "source_id": sid, "reason": "一起聊"}]},
        {"disposition": "collect", "content": "记住冷水退火",
         "sources": [{"source_id": "video:BV00UNKNOWN1", "source_excerpt": excerpt, "caption_excerpt": "冷水退火"}]},
    ):
        dynamics.store.set("dynamic_schedule", {"next_evaluation_at": 0, "backoff_until": None, "last_error": None})
        dynamics.runtime.operation_responses = SimpleNamespace(
            create=_two_stage(ResponseTurn(
                "inv", (FunctionCall("c-inv", "submit_dynamic_draft", _args := invalid_args),), "", {},
            ))
        )
        dec = await dynamics.evaluate(manual=False)
        assert dec["action"] == "error" and dec["post_id"] is None
    assert dynamics.store.all("SELECT * FROM persona_interests") == []

    # 3. Structured _parse also enforces non-empty source_ids on collect/merge/shelve.
    sources = dynamics._sources()
    for disp in ("collect", "merge", "shelve"):
        with pytest.raises(ValueError, match="请关联灵感的来源"):
            dynamics._parse(
                {"action": disp, "reason": "先记下", "content": "", "source_ids": [], "next_evaluation_seconds": 1800},
                sources,
            )

    # 4. Manual evaluation with native collect MUST NOT mutate autonomous persona_interests (isolation).
    dynamics.runtime.operation_responses = SimpleNamespace(
        create=lambda *_a, **_kw: _async_return(ResponseTurn(
            "manual-c", (FunctionCall("c-mc", "submit_dynamic_draft", {
                "disposition": "collect", "content": "手动记下三次冷水退火",
                "sources": [{"source_id": sid, "source_excerpt": excerpt, "caption_excerpt": "三次冷水退火"}],
            }),), "", {},
        ))
    )
    m_dec = await dynamics.evaluate(manual=True)
    assert m_dec["action"] == "collect" and m_dec["post_id"] is None
    assert dynamics.store.all("SELECT * FROM persona_interests") == []

    # 5. Autonomous native collect -> merge -> shelve succeeds and transitions persona_interests cleanly.
    for idx, (disp, expected_state) in enumerate((("collect", "following"), ("merge", "following"), ("shelve", "shelved")), 1):
        dynamics.store.set("dynamic_schedule", {"next_evaluation_at": 0, "backoff_until": None, "last_error": None})
        dynamics.runtime.operation_responses = SimpleNamespace(
            create=_two_stage(ResponseTurn(
                f"ok-{disp}", (FunctionCall(f"c-{disp}", "submit_dynamic_draft", {
                    "disposition": disp, "content": f"关于三次冷水退火的{disp}笔记",
                    "sources": [{"source_id": sid, "source_excerpt": excerpt, "caption_excerpt": "三次冷水退火"}],
                }),), "", {},
            ))
        )
        dec = await dynamics.evaluate(manual=False)
        assert dec["action"] == disp and dec["post_id"] is None
        row = next(item for item in dynamics.interest_list() if item["source_id"] == sid)
        assert (row["state"], row["version"]) == (expected_state, idx)

    assert dynamics.store.one("SELECT COUNT(*) AS n FROM dynamic_posts")["n"] == 0
    assert dynamics.store.one("SELECT COUNT(*) AS n FROM account_writes")["n"] == 0


async def _async_return(value):
    return value


async def test_closeout_wait_preserves_continuation_and_entry_point_and_readonly_file(browsing, settings):
    dynamics = browsing.dynamics
    account, bvid = "100", "BV00TEST5678"
    dynamics.account.display_account_id = lambda: account
    dynamics.account.credentials = {"sessdata": "test", "csrf": "test"}
    char = dynamics._character()
    dynamics.operations.configure({"enabled": True}, account_id=account, character=char)
    save_observation_policy(dynamics.store, {"enabled": True})

    now = time.time()
    material = {
        "metadata": {"bvid": bvid, "title": "珊瑚礁微距", "owner": "潜摄员", "parts": [{"cid": "1", "page": 1}]},
        "parts": [{"cid": "1", "segments": [{"start": 5, "text": "荧光珊瑚在蓝光下像星星"}]}],
    }
    dynamics.store.execute(
        "INSERT INTO browsing_rounds(id,account_id,character_id,preview,status,config,created_at) VALUES('r1',?,?,0,'completed','{}',?)",
        (account, char["id"], now - 600),
    )
    dynamics.store.execute(
        "INSERT INTO browsing_video_progress(account_id,character_id,bvid,material,decisions,read_state,updated_at) "
        "VALUES(?,?,?,?,'[]','complete',?)", (account, char["id"], bvid, dump(material), now - 300),
    )
    dynamics.store.execute(
        "INSERT INTO browsing_tasks(id,round_id,bvid,status,payload,material_key,updated_at) VALUES('t1','r1',?,'selected',?,'m',?)",
        (bvid, dump({"task_kind": "new_video"}), now - 300),
    )
    # Closeout skip preserves continuation_id -> entry_point == "schedule_closeout"
    run = {"id": "run-skip-1", "account_id": account, "character_id": char["id"], "character_version": char["version"],
           "period_timezone": DEFAULT_WINDOW_TIMEZONE, "period_start_at": now - 1800, "period_end_at": now, "dynamic_retry_at": 0}
    dynamics.runtime.operation_responses = SimpleNamespace(
        create=lambda *_a, **_kw: _async_return(ResponseTurn("sk", (FunctionCall("c-sk", "decide_dynamic_editorial", {
            "decision": "wait", "reason": "收尾先跳过", "source_ids": [], "angle": "",
            "opening_approach": "", "next_evaluation_seconds": 1800,
        }),), "", {}))
    )
    assert await dynamics.prepare_schedule_closeout(run, public_period_brief(dynamics.store, run), char, guard=lambda: None) is None

    # Operator topic + observation promote
    ledger = ObservationLedger(dynamics.store)
    obs = await BilibiliSightingsPlugin(ledger=ledger, store=dynamics.store).collect(
        ObservationContext(character_id=char["id"], account_id=account, now_ts=now - 100)
    )
    ledger.record_many(obs)
    promoted = promote_observation_to_dynamic_draft(dynamics, dynamics.store, observation_id=obs[0].id, character_id=char["id"], account_id=account)
    dynamics.runtime.operation_responses = SimpleNamespace(
        create=lambda *_a, **_kw: _async_return(ResponseTurn("op", (FunctionCall("c1", "submit_dynamic_draft", {"content": "聊聊珊瑚礁微距光影。", "sources": []}),), "", {}))
    )
    op_post = await dynamics.create_operator_draft(char, "req-intent-1", "聊聊珊瑚礁微距", account=account)

    db_path = Path(settings.runtime) / "test.sqlite3"
    before_stat = db_path.stat()
    report = analyze_database(db_path)
    assert db_path.stat().st_mtime_ns == before_stat.st_mtime_ns
    assert report["summary"]["account_writes"] == 0 and report["summary"]["dynamic_write_attempts"] == 0

    by_action_entry = {(r["action"], r["entry_point"]) for r in report["decisions"]}
    assert ("wait", "schedule_closeout") in by_action_entry
    assert ("post", "observation_promote") in by_action_entry
    assert ("post", "operator_topic") in by_action_entry
    assert promoted["status"] == op_post["status"] == "pending_review"

    entry, _ = identify_entry_point({"action": "post", "manual": 1, "sources": "[]", "source_ids": "[]"},
                                    continuation={"binding": json.dumps({"manual": False})})
    assert entry == "unknown"


async def test_quiet_window_block_classified_as_system_quota_interval_wait(browsing, monkeypatch):
    dynamics = browsing.dynamics
    account = "100"
    dynamics.account.display_account_id = lambda: account
    dynamics.account.credentials = {"sessdata": "test", "csrf": "test"}
    char = dynamics._character()
    dynamics.operations.configure({"enabled": True}, account_id=account, character=char)
    await dynamics.set_policy({"enabled": True, "auto_publish": True, "quiet_window_enabled": True})

    night_ts = datetime(2026, 12, 20, 2, 30, tzinfo=ZoneInfo(DEFAULT_WINDOW_TIMEZONE)).timestamp()
    monkeypatch.setattr("time.time", lambda: night_ts)
    assert (await dynamics.evaluate(manual=False))["action"] == "wait"

    report = analyze_database(dynamics.store)
    rec = report["decisions"][-1]
    assert (rec["entry_point"], rec["intent_category"], rec["wait_subtype"], rec["has_continuation"]) == (
        "auto_evaluate", "system_quota_interval_wait", "quiet_window", False,
    )
    assert report["summary"]["account_writes"] == 0


async def test_full_dynamic_intent_replay_suite_passes_with_zero_writes():
    report = await run_dynamic_intent_replay()
    assert report["all_passed"] is True
    assert report["zero_write_verified"] == {
        "platform_adapter_calls": 0, "account_writes": 0, "dynamic_write_attempts": 0, "zero_writes_ok": True,
    }
    assert tuple(report["scenarios"].keys()) == SCENARIO_ORDER
    for name, item in report["scenarios"].items():
        assert item["passed"] is True and item["evidence"] and item["assumptions"], name

    overlap_ev = report["scenarios"]["single_video_vs_overlap"]["evidence"]
    assert overlap_ev["obs_filtered_after_video_post"] is True
    assert overlap_ev["same_bv_comment_preserved"] is True
    assert overlap_ev["same_bv_new_material_version_reopened"] is True

    insp_ev = report["scenarios"]["inspiration_dispositions"]["evidence"]
    assert insp_ev["parity"] is True
    assert insp_ev["shelved_excluded_video_and_obs_twin"] is True
    assert insp_ev["forged_disposition_rejected_as"] == "error"

    agg = report["aggregate"]
    assert agg["by_intent_category"]["inspiration_collect"] == 2
    assert agg["by_intent_category"]["inspiration_merge"] == 2
    assert agg["by_intent_category"]["inspiration_shelve"] == 2
    assert agg["by_reversal_verdict"] == {
        "different_entry_point": 3,
        "indeterminate_unknown_entry": 2,
        "reopened_with_new_evidence": 2,
        "same_entry_same_structure_flip": 2,
    }
    assert agg["single_video_near_recovery_count"] == 1


def test_cli_single_scenario_outputs_valid_desensitized_json(capsys):
    assert main(["--scenario", "wait_then_48s_other_entry"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["all_passed"] is True and payload["zero_write_verified"]["zero_writes_ok"] is True
    assert list(payload["scenarios"].keys()) == ["wait_then_48s_other_entry"]
