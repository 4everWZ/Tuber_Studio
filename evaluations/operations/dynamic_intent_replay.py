"""Desensitized, zero-write scenario replay runner and CLI for dynamic expression intent.

Run inside the locked environment:
  uv run --locked --offline python -m evaluations.operations.dynamic_intent_replay

Structural audit primitives live in `evaluations.operations.dynamic_intent_audit` and
are re-exported here for single-entry callers.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import tempfile
import time
from collections import Counter
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from zoneinfo import ZoneInfo

from tuber_studio.agent.observations.bilibili_sightings import BilibiliSightingsPlugin
from tuber_studio.agent.observations.registry import ObservationPluginRegistry
from tuber_studio.core.config import ROOT, Settings
from tuber_studio.core.models import content_hash
from tuber_studio.core.observations import ObservationContext
from tuber_studio.core.plugins import PluginHub
from tuber_studio.core.store import Store, dump
from tuber_studio.infra.inference.responses_provider import FunctionCall, ResponseTurn
from tuber_studio.infra.platforms.bilibili.account import BilibiliAccount
from tuber_studio.operations.channels.comments import Comments
from tuber_studio.operations.channels.comments.timeline import observe_thread
from tuber_studio.operations.channels.direct_messages import DirectMessages
from tuber_studio.operations.channels.dynamics import Dynamics
from tuber_studio.operations.channels.dynamics.dedup import (
    filter_auto_dynamic_sources,
    recent_consumed_source_ids,
)
from tuber_studio.operations.channels.dynamics.observation_sources import (
    promote_observation_to_dynamic_draft,
    public_observation_sources,
)
from tuber_studio.operations.channels.dynamics.rhythm import rhythm
from tuber_studio.operations.kernel.closeout_material import public_period_brief
from tuber_studio.operations.kernel.continuations import ContinuationCoordinator
from tuber_studio.operations.kernel.control import OperationsControl
from tuber_studio.operations.kernel.models import BrowsingPolicy
from tuber_studio.operations.kernel.repository import BrowsingRepository
from tuber_studio.operations.service import BrowsingService
from tuber_studio.persona.assets.illustration_policy import migrate_illustration_policy
from tuber_studio.persona.characters.presets import upgrade_bundled_characters
from tuber_studio.persona.memory.core_memory import GroundedMemory
from tuber_studio.persona.memory.observations import ObservationLedger, save_observation_policy

from .dynamic_intent_audit import (
    DEFAULT_NEAR_ELIGIBILITY_SECONDS,
    DEFAULT_SHORT_TRANSITION_SECONDS,
    DEFAULT_WINDOW_TIMEZONE,
    GENERIC_POST_REASONS,
    analyze_database,
    analyze_decision_transitions,
    analyze_source_composition,
    canonical_source_ref,
    classify_decision_record,
    identify_entry_point,
)

_STARTUP_MIGRATIONS = (migrate_illustration_policy, upgrade_bundled_characters)

SCENARIO_ORDER = (
    "single_video_vs_overlap",
    "multi_material_window",
    "zero_video_window",
    "near_eligibility_interval",
    "inspiration_dispositions",
    "same_structure_counterfactual",
    "wait_then_48s_other_entry",
    "unknown_entry_no_reversal",
    "reopen_with_new_evidence",
)


class _OfflinePlatform:
    def __init__(self, account_id: str = "900001") -> None:
        self.account_id, self.forbidden_calls = account_id, []

    async def close(self) -> None:
        return None

    async def self_uid(self) -> str:
        return self.account_id

    def __getattr__(self, name: str) -> Any:
        async def _forbid(*_a: Any, **_kw: Any) -> Any:
            self.forbidden_calls.append(name)
            raise AssertionError(f"Offline replay forbids platform call: {name}")
        return _forbid


class _OfflineDM:
    async def sessions(self) -> tuple[str, list[Any]]:
        return "900001", []

    async def close(self) -> None:
        return None


class _ScriptedLLM:
    def __init__(self) -> None:
        self.calls: list[Any] = []
        self.outputs: list[dict[str, Any]] = []

    async def count_tokens(self, messages: list[dict[str, Any]]) -> int:
        return sum(len(str(m.get("content") or "")) for m in messages) // 2 + 1

    async def generate_json(self, messages: list[dict[str, Any]], _schema: dict[str, Any], *, max_tokens: int) -> dict[str, Any]:
        del max_tokens
        self.calls.append(messages)
        return self.outputs.pop(0) if self.outputs else {
            "action": "wait", "reason": "当前素材单薄，先观望", "content": "",
            "source_ids": [], "points": [], "next_evaluation_seconds": 1800,
        }


class _ScriptedResponses:
    def __init__(self, turns: list[ResponseTurn]) -> None:
        self._turns, self.packets = list(turns), []

    async def create(self, inputs: Any, **options: Any) -> ResponseTurn:
        self.packets.append({"inputs": inputs, "tool_choice": options.get("tool_choice")})
        return self._turns.pop(0)


@contextmanager
def _virtual_clock(initial_ts: float):
    state, real_time = {"now": float(initial_ts)}, time.time

    class _Clock:
        def get(self) -> float:
            return state["now"]

        def set(self, ts: float) -> float:
            state["now"] = float(ts)
            return state["now"]

        def advance(self, sec: float) -> float:
            state["now"] += float(sec)
            return state["now"]

    time.time = lambda: state["now"]
    try:
        yield _Clock()
    finally:
        time.time = real_time


def _window_reference() -> dict[str, Any]:
    zone = ZoneInfo(DEFAULT_WINDOW_TIMEZONE)
    start = datetime(2026, 12, 20, 13, 0, tzinfo=zone)
    anchor = datetime(2026, 12, 20, 14, 0, tzinfo=zone)
    end = datetime(2026, 12, 20, 17, 0, tzinfo=zone)
    return {
        "timezone": DEFAULT_WINDOW_TIMEZONE, "window_start": start.timestamp(), "window_end": end.timestamp(),
        "anchor_ts": anchor.timestamp(), "anchor_iso": anchor.isoformat(),
        "window_label": f"{start:%Y-%m-%d %H:%M} 至 {end:%H:%M} ({DEFAULT_WINDOW_TIMEZONE})",
        "policy_baseline": {"min_post_interval_seconds": 21600, "max_posts_per_day": 2,
                            "evaluate_interval_seconds": 1800, "quiet_window_enabled": True},
    }


@contextmanager
def _offline_env(tmp_dir: Path, *, account_id: str = "900001"):
    tmp_dir.mkdir(parents=True, exist_ok=True)
    settings = Settings(runtime=tmp_dir)
    settings.data["omni"].update(context_tokens=131072, native_context_tokens=131072,
                                 auto_compact_token_limit=117964, operations_max_tokens=4096)
    seeds = json.loads((ROOT / "config/characters.json").read_text(encoding="utf-8"))
    store = Store(tmp_dir / "replay.sqlite3", seeds, migrations=_STARTUP_MIGRATIONS)
    try:
        store.set("illustration_policy", {"use_memes": False, "generate_images": False})
        save_observation_policy(store, {"enabled": True, "own_post_followup_enabled": True})
        adapter = _OfflinePlatform(account_id)
        account = BilibiliAccount(settings, store, adapter)
        account.credentials = {"sessdata": "synthetic-offline", "csrf": "synthetic-offline"}
        account.display_account_id = lambda: account_id
        ops = OperationsControl(store)
        ledger = ObservationLedger(store)
        hub = PluginHub()
        hub.register_registry("observation", ObservationPluginRegistry(store=store))
        legacy_llm, lock = _ScriptedLLM(), asyncio.Lock()
        runtime = SimpleNamespace(
            store=store, settings=settings, character=store.character(), operations=ops,
            browsing_repository=BrowsingRepository(store), continuations=ContinuationCoordinator(store, ops),
            observation_ledger=ledger, plugins=hub, operation_llm=legacy_llm, operation_responses=None,
            generation_lock=lock, offline_generation=lambda _lane: lock,
        )
        comments = Comments(settings, store, runtime, account)
        messages = DirectMessages(settings, store, runtime, comments, _OfflineDM(), account=account)
        dynamics = Dynamics(settings, store, runtime, comments, account=account)
        comments.direct_messages = messages
        browsing = BrowsingService(settings, store, runtime, comments, messages, dynamics, read_interval=0, bilibili_account=account)
        runtime.browsing = browsing
        store.set("browsing_policy", BrowsingPolicy(top_level_enabled=True, business_timezone=DEFAULT_WINDOW_TIMEZONE,
                                                    autonomous_window={"enabled": False}).model_dump())
        ops.configure({"enabled": True, "min_comment_interval_seconds": 0, "min_reaction_interval_seconds": 0},
                      account_id=account_id, character=store.character())
        enqueued: list[tuple[str, Any]] = []
        browsing.sends.enqueue = lambda ch, sid, *_a, **_kw: enqueued.append((ch, sid))
        yield SimpleNamespace(store=store, runtime=runtime, adapter=adapter, dynamics=dynamics,
                              ledger=ledger, legacy_llm=legacy_llm, enqueued=enqueued,
                              account_id=account_id, char=store.character())
    finally:
        store.close()


def _seed_video(env: Any, bvid: str, title: str, segments: list[dict[str, Any]], updated_at: float,
                *, read_state: str = "complete", for_closeout: bool = False) -> None:
    material = {"metadata": {"bvid": bvid, "title": title, "owner": "合成作者", "owner_uid": "70010",
                             "parts": [{"cid": "101", "page": 1}]},
                "parts": [{"cid": "101", "segments": segments}]}
    env.store.execute(
        "INSERT OR REPLACE INTO browsing_video_progress(account_id,character_id,bvid,material,decisions,read_state,updated_at) "
        "VALUES(?,?,?,?,'[]',?,?)", (env.account_id, env.char["id"], bvid, dump(material), read_state, updated_at),
    )
    if for_closeout:
        rid = f"round-{bvid}-{int(updated_at)}"
        env.store.execute("INSERT OR IGNORE INTO browsing_rounds(id,account_id,character_id,preview,status,config,created_at) "
                          "VALUES(?,?,?,0,'completed','{}',?)", (rid, env.account_id, env.char["id"], updated_at - 60))
        env.store.execute("INSERT OR REPLACE INTO browsing_tasks(id,round_id,bvid,status,payload,material_key,updated_at) "
                          "VALUES(?,?,?,'selected',?,'synthetic-material',?)",
                          (f"task-{bvid}-{int(updated_at)}", rid, bvid, dump({"task_kind": "new_video"}), updated_at))


def _seed_comment(env: Any, bvid: str, cid: str, uid: str, author: str, text: str, at: float) -> str:
    observe_thread(env.store, {"account_id": env.account_id, "character_id": env.char["id"], "round_id": f"r-{cid}"},
                   bvid, [{"comment_id": cid, "user_id": uid, "username": author, "text": text, "created_at": at}],
                   via="synthetic_replay")
    return f"comment:{bvid}:{cid}:{cid}"


def _seed_prior_post(env: Any, dynamic_id: str, content: str, published_at: float) -> None:
    env.store.execute(
        "INSERT INTO dynamic_posts(character_id,character_version,model,content,reason,source_ids,sources,status,"
        "receipt,send_payload,created_at,updated_at,published_at,attempted_at,content_hash,manual,account_id) "
        "VALUES(?,?,'synthetic',?,'historical','[]','[]','published',?,?,?,?,?,?,?,0,?)",
        (env.char["id"], env.char["version"], content, dump({"dynamic_id": dynamic_id}), dump({"token": f"hist-{dynamic_id}"}),
         published_at, published_at, published_at, published_at, content_hash(content), env.account_id),
    )


def _editorial(
    decision: str,
    reason: str,
    *,
    source_ids: list[str] | tuple[str, ...] = (),
    angle: str = "",
    opening_approach: str = "",
    call_id: str = "c-editorial",
) -> ResponseTurn:
    return ResponseTurn(
        f"editorial-{decision}",
        (
            FunctionCall(
                call_id,
                "decide_dynamic_editorial",
                {
                    "decision": decision,
                    "reason": reason,
                    "source_ids": list(source_ids),
                    "angle": angle,
                    "opening_approach": opening_approach,
                    "next_evaluation_seconds": 1800,
                },
            ),
        ),
        "",
        {},
    )


def _skip(explanation: str) -> ResponseTurn:
    return ResponseTurn("skip", (FunctionCall("c-skip", "skip_reply", {"reason": "no_interest", "explanation": explanation}),), "", {})


def _draft(content: str, sources: list[dict[str, str]], *, disposition: str = "post", call_id: str = "c-draft") -> ResponseTurn:
    args: dict[str, Any] = {"content": content, "sources": sources}
    if disposition != "post":
        args["disposition"] = disposition
    return ResponseTurn(f"draft-{disposition}", (FunctionCall(call_id, "submit_dynamic_draft", args),), "", {})


def _due(dynamics: Dynamics) -> None:
    dynamics.store.set("dynamic_schedule", {"next_evaluation_at": 0, "backoff_until": None, "last_error": None})


def _pack(name: str, envs: list[Any], analyses: list[dict[str, Any]], *, evidence: dict[str, Any], assumptions: list[str]) -> dict[str, Any]:
    zw = {
        "platform_adapter_calls": sum(len(e.adapter.forbidden_calls) for e in envs),
        "account_writes": sum(a["summary"]["account_writes"] for a in analyses),
        "dynamic_write_attempts": sum(a["summary"]["dynamic_write_attempts"] for a in analyses),
    }
    assert all(v == 0 for v in zw.values()), f"Non-zero writes detected: {zw}"
    decisions = [d for a in analyses for d in a["decisions"]]
    transitions = [t for a in analyses for t in a["transitions"]]
    return {
        "scenario": name, "passed": True, "zero_writes": zw, "evidence": evidence, "assumptions": assumptions,
        "summary": {"decision_count": len(decisions), "transition_count": len(transitions),
                    "reversal_count": sum(bool(t["is_reversal"]) for t in transitions)},
        "decisions": decisions, "transitions": transitions,
    }


async def _sc_single_video_vs_overlap(tmp_dir: Path, win: dict[str, Any], *, near_s: float) -> dict[str, Any]:
    anchor, bvid = win["anchor_ts"], "BV00DEMO1001"
    v1_text = "海湾灯塔的旋转棱镜靠水银槽承重，转起来几乎没有摩擦声"
    v2_text = "后半段拆开了水银槽密封环，展示夜间防漏结构"
    c_text = "这台旧灯塔现在还在用原来的水银槽吗"
    with _offline_env(tmp_dir) as env:
        with _virtual_clock(anchor) as clock:
            await env.dynamics.set_policy({"enabled": True, "auto_publish": True, "min_post_interval_seconds": 0, "max_posts_per_day": 0})
            _seed_video(env, bvid, "灯塔棱镜结构拆解", [{"start": 18, "text": v1_text}], anchor - 300)
            cid = _seed_comment(env, bvid, "71001", "50101", "海边路人", c_text, anchor - 200)
            obs_items = await BilibiliSightingsPlugin(ledger=env.ledger, store=env.store).collect(
                ObservationContext(character_id=env.char["id"], account_id=env.account_id, now_ts=anchor - 120)
            )
            env.ledger.record_many(obs_items)
            obs_id = public_observation_sources(env.store, character_id=env.char["id"], account_id=env.account_id)[0]["id"]

            raw_comp = analyze_source_composition([s for s in env.dynamics._sources() if s["id"] in {f"video:{bvid}", obs_id}])
            pool_ids = [s["id"] for s in env.dynamics._candidate_pool([], False)]
            assert f"video:{bvid}" in pool_ids and obs_id not in pool_ids and cid in pool_ids

            env.runtime.operation_responses = _ScriptedResponses([
                _editorial("draft", "分享近期经历与互动", source_ids=[f"video:{bvid}"], angle="旋转棱镜靠水银槽承重"),
                _draft("看到灯塔旋转棱镜靠水银槽承重几乎没有摩擦声，老机械巧思真迷人。",
                       [{"source_id": f"video:{bvid}", "source_excerpt": v1_text, "caption_excerpt": "靠水银槽承重几乎没有摩擦声"}]),
            ])
            assert (await env.dynamics.evaluate(manual=False))["post_id"] is not None

            consumed = recent_consumed_source_ids(env.store, account_id=env.account_id, character_id=env.char["id"], now=clock.get())
            rem_v1 = [s["id"] for s in filter_auto_dynamic_sources(env.dynamics._sources(), consumed_ids=consumed)]
            assert f"video:{bvid}" not in rem_v1 and obs_id not in rem_v1 and cid in rem_v1

            clock.advance(600)
            _seed_video(env, bvid, "灯塔棱镜结构拆解", [{"start": 18, "text": v1_text}, {"start": 95, "text": v2_text}], clock.get())
            rem_v2 = [s["id"] for s in filter_auto_dynamic_sources(env.dynamics._sources(), consumed_ids=consumed)]
            assert f"video:{bvid}" in rem_v2 and obs_id not in rem_v2

        an = analyze_database(env.store, window_start=win["window_start"], window_end=win["window_end"], near_eligibility_seconds=near_s)
        rec = an["decisions"][0]
        assert raw_comp["has_public_observation_watched_video_overlap"] is True and raw_comp["material_bucket"] == "single_video"
        assert rec["material_bucket"] == "single_video" and rec["reason_is_generic_template"] is True
        return _pack("single_video_vs_overlap", [env], [an], evidence={
            "raw_overlap_detected": True, "candidate_pool_merged_ids": pool_ids,
            "obs_filtered_after_video_post": obs_id not in rem_v1,
            "same_bv_comment_preserved": cid in rem_v1,
            "same_bv_new_material_version_reopened": f"video:{bvid}" in rem_v2,
            "auto_enqueued_count": len(env.enqueued),
        }, assumptions=["合成视频 + BilibiliSightingsPlugin 离线收集，验证同 BV 跨入口合并、去重及新版本/独立评论保留。"])


async def _sc_multi_material(tmp_dir: Path, win: dict[str, Any], *, near_s: float) -> dict[str, Any]:
    anchor, v_txt, c_txt = win["anchor_ts"], "盐度升高后浮力让鸡蛋慢慢立在杯子中间", "换成温水溶盐会快很多，不容易沉底"
    with _offline_env(tmp_dir) as env:
        with _virtual_clock(anchor):
            await env.dynamics.set_policy({"enabled": True, "auto_publish": True, "min_post_interval_seconds": 0, "max_posts_per_day": 0})
            _seed_video(env, "BV00DEMO2001", "盐水浮力小实验", [{"start": 24, "text": v_txt}], anchor - 400)
            cid = _seed_comment(env, "BV00DEMO2002", "88001", "50011", "实验搭子", c_txt, anchor - 200)
            env.runtime.operation_responses = _ScriptedResponses([
                _editorial("draft", "分享近期经历与互动", source_ids=["video:BV00DEMO2001", cid], angle="盐水浮力与温水溶盐"),
                _draft("盐水里鸡蛋慢慢立在杯子中间，再加上温水溶盐更不容易沉底的提醒，晚上想复现一下。", [
                    {"source_id": "video:BV00DEMO2001", "source_excerpt": v_txt, "caption_excerpt": "鸡蛋慢慢立在杯子中间"},
                    {"source_id": cid, "source_excerpt": c_txt, "caption_excerpt": "温水溶盐更不容易沉底"},
                ]),
            ])
            assert (await env.dynamics.evaluate(manual=False))["post_id"] is not None
        an = analyze_database(env.store, window_start=win["window_start"], window_end=win["window_end"], near_eligibility_seconds=near_s)
        rec = an["decisions"][0]
        assert rec["material_bucket"] == "multi_material" and rec["selected_composition"]["distinct_resource_count"] == 2
        assert rec["reason_is_generic_template"] is True and rec["bound_point_count"] == 2
        return _pack("multi_material_window", [env], [an], evidence={
            "material_bucket": rec["material_bucket"], "distinct_resource_count": 2,
            "canonical_resources": rec["selected_composition"]["canonical_resources"],
        }, assumptions=["同窗口 1 条观看视频 + 1 条不同资源公开评论，验证真多素材归类与模板理由标记。"])


async def _sc_zero_video(tmp_dir: Path, win: dict[str, Any], *, near_s: float) -> dict[str, Any]:
    anchor, c_txt = win["anchor_ts"], "把旧船票夹进乐谱里，翻页时会掉出一股海风味"
    with _offline_env(tmp_dir) as env:
        with _virtual_clock(anchor) as clock:
            await env.dynamics.set_policy({"enabled": True, "auto_publish": False, "min_post_interval_seconds": 0, "max_posts_per_day": 0})
            env.runtime.operation_responses = _ScriptedResponses([
                _editorial("draft", "分享当下随想与观察", source_ids=[], angle="午后风铃与海盐柚子茶"),
                _draft("下午的风吹得风铃叮当响，想泡一杯海盐柚子茶。", []),
            ])
            assert (await env.dynamics.evaluate(manual=False))["post_id"] is not None
            clock.advance(600)
            _due(env.dynamics)
            cid = _seed_comment(env, "BV00DEMO3001", "88002", "50012", "翻谱路人", c_txt, clock.get() - 120)
            GroundedMemory(env.store).record("test", env.char, "ev-zero", "assistant", "抽屉里留着去年折的蓝纸船。", kind="role_story")
            mid = env.store.one("SELECT MAX(id) AS id FROM grounded_memory")["id"]
            env.dynamics.mark_memory(mid, True)
            env.runtime.operation_responses = _ScriptedResponses([
                _editorial("draft", "分享近期经历与互动", source_ids=[cid, f"memory:{mid}"], angle="旧船票与抽屉里的蓝纸船"),
                _draft("有人把旧船票夹进乐谱里，我也翻出抽屉里去年折的蓝纸船。", [
                    {"source_id": cid, "source_excerpt": c_txt, "caption_excerpt": "旧船票夹进乐谱里"},
                    {"source_id": f"memory:{mid}", "source_excerpt": "去年折的蓝纸船", "caption_excerpt": "去年折的蓝纸船"},
                ]),
            ])
            assert (await env.dynamics.evaluate(manual=False))["post_id"] is not None
        an = analyze_database(env.store, window_start=win["window_start"], window_end=win["window_end"], near_eligibility_seconds=near_s)
        d1, d2 = an["decisions"]
        assert (d1["intent_category"], d1["material_bucket"]) == ("post_standalone", "zero_video")
        assert (d2["intent_category"], d2["material_bucket"], d2["selected_composition"]["is_multi_material"]) == ("post_grounded", "zero_video", True)
        return _pack("zero_video_window", [env], [an], evidence={
            "standalone": d1["intent_category"], "non_video_grounded": d2["intent_category"], "both_zero_video": True,
        }, assumptions=["同窗口零视频对照：纯随想与公开评论+公开记忆。"])


async def _sc_near_eligibility(tmp_dir: Path, win: dict[str, Any], *, near_s: float) -> dict[str, Any]:
    anchor, min_int, bvid, txt = win["anchor_ts"], win["policy_baseline"]["min_post_interval_seconds"], "BV00DEMO4001", "潮汐发电机叶片在退潮时反向旋转发电"
    with _offline_env(tmp_dir / "wait") as ea, _offline_env(tmp_dir / "post") as eb, _offline_env(tmp_dir / "cap") as ec:
        for e in (ea, eb):
            _seed_prior_post(e, "700001", "六小时前动态。", anchor - min_int)
            _seed_video(e, bvid, "潮汐叶片原理短片", [{"start": 10, "text": txt}], anchor - 600)
            await e.dynamics.set_policy({"enabled": True, "auto_publish": True, "min_post_interval_seconds": min_int,
                                         "max_posts_per_day": 2, "quiet_window_enabled": True})
        with _virtual_clock(anchor - 120.0) as clock:
            r_before = rhythm(ea.store, ea.char["id"], ea.dynamics.policy(), now=clock.get())
            ea.runtime.operation_responses = _ScriptedResponses([_editorial("wait", "单条切片内容单薄，暂不发")])
            assert (await ea.dynamics.evaluate(manual=False))["action"] == "wait" and len(ea.runtime.operation_responses.packets) == 0
            clock.set(anchor + 15.0)
            _due(ea.dynamics)
            assert (await ea.dynamics.evaluate(manual=False))["action"] == "wait" and len(ea.runtime.operation_responses.packets) == 1
        with _virtual_clock(anchor + 15.0):
            eb.runtime.operation_responses = _ScriptedResponses([
                _editorial("draft", "分享近期经历与互动", source_ids=[f"video:{bvid}"], angle="退潮时叶片反向旋转发电"),
                _draft("潮汐叶片在退潮时反向旋转发电，好想听听水流声。", [{"source_id": f"video:{bvid}", "source_excerpt": txt, "caption_excerpt": "退潮时反向旋转发电"}]),
            ])
            assert (await eb.dynamics.evaluate(manual=False))["post_id"] is not None
        _seed_prior_post(ec, "700011", "早间动态。", anchor - 28800)
        _seed_prior_post(ec, "700012", "午间动态。", anchor - 7200)
        await ec.dynamics.set_policy({"enabled": True, "auto_publish": True, "min_post_interval_seconds": 0,
                                      "max_posts_per_day": 2, "quiet_window_enabled": True})
        with _virtual_clock(anchor + 15.0):
            ec.runtime.operation_responses = _ScriptedResponses([])
            assert (await ec.dynamics.evaluate(manual=False))["action"] == "wait" and len(ec.runtime.operation_responses.packets) == 0

        ans = [analyze_database(e.store, window_start=win["window_start"], window_end=win["window_end"], near_eligibility_seconds=near_s) for e in (ea, eb, ec)]
        w_sys, w_subj = ans[0]["decisions"]
        p_near, w_cap = ans[1]["decisions"][0], ans[2]["decisions"][0]
        assert r_before["blocked_reason"] == "尚未达到角色动态最小发布间隔"
        assert (w_sys["intent_category"], w_sys["wait_subtype"], w_sys["before_eligibility_window"]) == ("system_quota_interval_wait", "min_interval", True)
        assert (w_subj["intent_category"], w_subj["near_eligibility_window"]) == ("subjective_wait", True)
        assert (p_near["single_video_near_recovery"], w_cap["wait_subtype"]) == (True, "quota_limit")
        return _pack("near_eligibility_interval", [ea, eb, ec], ans, evidence={
            "pre_interval_model_calls": 0, "pre_interval_seconds_from_eligible": w_sys["seconds_from_eligible"],
            "post_interval_subjective_wait_seconds": w_subj["seconds_from_eligible"],
            "post_interval_single_video_flagged": True, "daily_cap_subtype": w_cap["wait_subtype"],
        }, assumptions=["窗口前合成历史送达触发真实 rhythm() 6h 间隔与 24h 上限，在可发时刻 +15s 对照主观等待与单视频分享。"])


async def _sc_inspirations(tmp_dir: Path, win: dict[str, Any], *, near_s: float) -> dict[str, Any]:
    anchor, bvid, txt = win["anchor_ts"], "BV00DEMO5001", "木质八音盒的音梳长度决定共振余音"
    steps = (
        ("collect", "先记下八音盒的音梳长度影响共振余音，后面看到乐器再合并。"),
        ("merge", "把音梳长度决定共振余音并进之前的声学灵感里。"),
        ("shelve", "共振余音近期无新进展，先搁置不主动推荐。"),
    )
    with _offline_env(tmp_dir / "native") as en, _offline_env(tmp_dir / "structured") as es:
        with _virtual_clock(anchor) as clock:
            await en.dynamics.set_policy({"enabled": True, "auto_publish": False, "min_post_interval_seconds": 0, "max_posts_per_day": 0})
            _seed_video(en, bvid, "手工八音盒音梳打磨", [{"start": 45, "text": txt}], anchor - 300)
            obs_items = await BilibiliSightingsPlugin(ledger=en.ledger, store=en.store).collect(
                ObservationContext(character_id=en.char["id"], account_id=en.account_id, now_ts=anchor - 120)
            )
            en.ledger.record_many(obs_items)
            native_states = {}
            for i, (disp, thought) in enumerate(steps):
                if i:
                    clock.advance(600)
                    _due(en.dynamics)
                en.runtime.operation_responses = _ScriptedResponses([
                    _editorial(disp, thought, source_ids=[f"video:{bvid}"], call_id=f"n-{disp}")
                ])
                dec = await en.dynamics.evaluate(manual=False)
                assert dec["action"] == disp and dec["post_id"] is None
                row = next(item for item in en.dynamics.interest_list() if item["source_id"] == f"video:{bvid}")
                native_states[disp] = {"state": row["state"], "version": row["version"]}
            pool_after_shelve = [s["id"] for s in en.dynamics._candidate_pool([], False)]
            assert f"video:{bvid}" not in pool_after_shelve and not any(sid.startswith("obs:bili_watch:") for sid in pool_after_shelve)

            clock.advance(600)
            _due(en.dynamics)
            en.runtime.operation_responses = _ScriptedResponses([
                _editorial("forged_publish", "伪造动作测试共振余音", source_ids=[f"video:{bvid}"], call_id="n-forged")
            ])
            forged = await en.dynamics.evaluate(manual=False)
            assert forged["action"] == "error" and forged["post_id"] is None

        with _virtual_clock(anchor) as clock:
            await es.dynamics.set_policy({"enabled": True, "auto_publish": False, "min_post_interval_seconds": 0, "max_posts_per_day": 0})
            _seed_video(es, bvid, "手工八音盒音梳打磨", [{"start": 45, "text": txt}], anchor - 300)
            es.runtime.operation_responses = None
            struct_states = {}
            for i, (disp, thought) in enumerate(steps):
                if i:
                    clock.advance(600)
                    _due(es.dynamics)
                es.legacy_llm.outputs = [{
                    "decision": disp, "reason": thought, "source_ids": [f"video:{bvid}"],
                    "angle": "", "opening_approach": "", "next_evaluation_seconds": 1800,
                }]
                dec = await es.dynamics.evaluate(manual=False)
                assert dec["action"] == disp and dec["post_id"] is None
                row = next(item for item in es.dynamics.interest_list() if item["source_id"] == f"video:{bvid}")
                struct_states[disp] = {"state": row["state"], "version": row["version"]}

        an_n = analyze_database(en.store, window_start=win["window_start"], window_end=win["window_end"], near_eligibility_seconds=near_s)
        an_s = analyze_database(es.store, window_start=win["window_start"], window_end=win["window_end"], near_eligibility_seconds=near_s)
        assert native_states == struct_states == {
            "collect": {"state": "following", "version": 1},
            "merge": {"state": "following", "version": 2},
            "shelve": {"state": "shelved", "version": 3},
        }
        assert [r["intent_category"] for r in an_n["decisions"]] == ["inspiration_collect", "inspiration_merge", "inspiration_shelve", "error"]
        assert [r["intent_category"] for r in an_s["decisions"]] == ["inspiration_collect", "inspiration_merge", "inspiration_shelve"]
        return _pack("inspiration_dispositions", [en, es], [an_n, an_s], evidence={
            "native_states": native_states, "structured_states": struct_states, "parity": True,
            "shelved_excluded_video_and_obs_twin": True, "forged_disposition_rejected_as": forged["action"],
        }, assumptions=["原生与结构化路径同窗口执行 collect/merge/shelve 并验证伪造 disposition 被拒绝。"])


async def _sc_same_structure(tmp_dir: Path, win: dict[str, Any], *, near_s: float) -> dict[str, Any]:
    anchor, bvid, txt = win["anchor_ts"], "BV00DEMO6001", "潜水钟下潜前要先把阀门排气检查两遍"
    cap = "看到潜水钟下潜前要把阀门排气检查两遍，仪式感拉满。"
    with _offline_env(tmp_dir / "native") as en, _offline_env(tmp_dir / "legacy") as el:
        for e in (en, el):
            await e.dynamics.set_policy({"enabled": True, "auto_publish": False, "min_post_interval_seconds": 0, "max_posts_per_day": 0})
            _seed_video(e, bvid, "潜水钟排气检查记录", [{"start": 12, "text": txt}], anchor - 300)
        with _virtual_clock(anchor) as clock:
            en.runtime.operation_responses = _ScriptedResponses([_editorial("wait", "例行检查片段较薄，先观望")])
            await en.dynamics.evaluate(manual=False)
            clock.advance(60.0)
            _due(en.dynamics)
            en.runtime.operation_responses = _ScriptedResponses([
                _editorial("draft", "分享近期经历与互动", source_ids=[f"video:{bvid}"], angle="下潜前排气检查两遍"),
                _draft(cap, [{"source_id": f"video:{bvid}", "source_excerpt": txt, "caption_excerpt": "阀门排气检查两遍"}]),
            ])
            await en.dynamics.evaluate(manual=False)
        with _virtual_clock(anchor) as clock:
            el.runtime.operation_responses = None
            el.legacy_llm.outputs = [
                {"decision": "wait", "reason": "素材较薄", "source_ids": [], "angle": "", "opening_approach": "", "next_evaluation_seconds": 1800},
                {"decision": "draft", "reason": "分享近期经历与互动", "source_ids": [f"video:{bvid}"], "angle": "下潜前排气检查两遍", "opening_approach": "", "next_evaluation_seconds": 1800},
                {"action": "post", "reason": "分享近期经历与互动", "content": cap, "source_ids": [f"video:{bvid}"],
                 "points": [{"text": "阀门排气检查两遍", "source_ids": [f"video:{bvid}"]}], "next_evaluation_seconds": 1800},
            ]
            await el.dynamics.evaluate(manual=False)
            clock.advance(60.0)
            _due(el.dynamics)
            await el.dynamics.evaluate(manual=False)
        an_n = analyze_database(en.store, window_start=win["window_start"], window_end=win["window_end"], near_eligibility_seconds=near_s)
        an_l = analyze_database(el.store, window_start=win["window_start"], window_end=win["window_end"], near_eligibility_seconds=near_s)
        assert an_n["decisions"][0]["candidate_composition"]["structure_fingerprint"] == an_l["decisions"][0]["candidate_composition"]["structure_fingerprint"]
        assert an_n["transitions"][0]["reversal_verdict"] == an_l["transitions"][0]["reversal_verdict"] == "same_entry_same_structure_flip"
        assert an_n["transitions"][0]["is_reversal"] is True and an_l["transitions"][0]["is_reversal"] is True
        return _pack("same_structure_counterfactual", [en, el], [an_n, an_l], evidence={
            "fingerprints_equal": True, "native_verdict": an_n["transitions"][0]["reversal_verdict"],
            "legacy_verdict": an_l["transitions"][0]["reversal_verdict"],
        }, assumptions=["原生与旧结构化路径在相同结构下构造同入口无新证据反转阳性对照。"])


async def _sc_wait_48s_other_entry(tmp_dir: Path, win: dict[str, Any], *, near_s: float) -> dict[str, Any]:
    anchor, bvid, txt = win["anchor_ts"], "BV00DEMO7001", "海带烘干前要先用淡水冲掉表面盐霜"
    with _offline_env(tmp_dir / "closeout") as ec, _offline_env(tmp_dir / "manual") as em, _offline_env(tmp_dir / "promote") as ep:
        for e, closeout_flag in ((ec, True), (em, False), (ep, False)):
            await e.dynamics.set_policy({"enabled": True, "auto_publish": False, "min_post_interval_seconds": 0, "max_posts_per_day": 0})
            _seed_video(e, bvid, "海带晒制全过程", [{"start": 20, "text": txt}], anchor - 300, for_closeout=closeout_flag)

        with _virtual_clock(anchor) as clock:
            ec.runtime.operation_responses = _ScriptedResponses([_editorial("wait", "等收尾再看")])
            await ec.dynamics.evaluate(manual=False)
            clock.advance(48.0)
            run = {"id": "closeout-48s", "account_id": ec.account_id, "character_id": ec.char["id"],
                   "character_version": ec.char["version"], "period_timezone": DEFAULT_WINDOW_TIMEZONE,
                   "period_start_at": anchor - 1800, "period_end_at": clock.get(), "dynamic_retry_at": 0}
            ec.runtime.operation_responses = _ScriptedResponses([
                _editorial("draft", "分享近期经历与互动", source_ids=[f"watch:{bvid}"], angle="海带烘干前先冲掉盐霜"),
                _draft("《海带晒制全过程》先用淡水冲掉盐霜这一步挺讲究。", [{"source_id": f"watch:{bvid}", "source_excerpt": "海带晒制全过程", "caption_excerpt": "海带晒制全过程"}]),
            ])
            assert await ec.dynamics.prepare_schedule_closeout(run, public_period_brief(ec.store, run), ec.char, guard=lambda: None)

        with _virtual_clock(anchor) as clock:
            em.runtime.operation_responses = _ScriptedResponses([_editorial("wait", "自动巡检暂缓")])
            await em.dynamics.evaluate(manual=False)
            clock.advance(48.0)
            em.runtime.operation_responses = _ScriptedResponses([
                _draft("手动起草聊聊海带烘干前先用淡水冲掉表面盐霜。", [{"source_id": f"video:{bvid}", "source_excerpt": txt, "caption_excerpt": "先用淡水冲掉表面盐霜"}])
            ])
            assert (await em.dynamics.evaluate(manual=True))["post_id"] is not None

        with _virtual_clock(anchor) as clock:
            obs = await BilibiliSightingsPlugin(ledger=ep.ledger, store=ep.store).collect(
                ObservationContext(character_id=ep.char["id"], account_id=ep.account_id, now_ts=anchor - 60)
            )
            ep.ledger.record_many(obs)
            ep.runtime.operation_responses = _ScriptedResponses([_editorial("wait", "自动评估暂缓")])
            await ep.dynamics.evaluate(manual=False)
            clock.advance(48.0)
            assert promote_observation_to_dynamic_draft(ep.dynamics, ep.store, observation_id=obs[0].id,
                                                        character_id=ep.char["id"], account_id=ep.account_id)["status"] == "pending_review"

        ans = [analyze_database(e.store, window_start=win["window_start"], window_end=win["window_end"], near_eligibility_seconds=near_s) for e in (ec, em, ep)]
        for an, target in zip(ans, ("schedule_closeout", "manual_evaluate", "observation_promote"), strict=True):
            tr = an["transitions"][0]
            assert tr["elapsed_seconds"] == 48.0 and (tr["prior_entry_point"], tr["next_entry_point"]) == ("auto_evaluate", target)
            assert tr["reversal_verdict"] == "different_entry_point" and tr["is_reversal"] is False
        return _pack("wait_then_48s_other_entry", [ec, em, ep], ans, evidence={"transitions": [a["transitions"][0] for a in ans]},
                     assumptions=["虚拟时钟推进 48 秒验证 auto_evaluate -> schedule_closeout / manual_evaluate / observation_promote 不判反悔。"])


async def _sc_unknown_entry(tmp_dir: Path, win: dict[str, Any], *, near_s: float) -> dict[str, Any]:
    anchor, bvid, txt = win["anchor_ts"], "BV00DEMO8001", "防波堤石缝里退潮后能找到小螃蟹"
    with _offline_env(tmp_dir) as env:
        with _virtual_clock(anchor) as clock:
            await env.dynamics.set_policy({"enabled": True, "auto_publish": False, "min_post_interval_seconds": 0, "max_posts_per_day": 0})
            _seed_video(env, bvid, "退潮防波堤实拍", [{"start": 8, "text": txt}], anchor - 300)
            env.store.execute(
                "INSERT INTO dynamic_decisions(character_id,character_version,model,manual,action,reason,content,source_ids,sources,"
                "next_evaluation_at,created_at,post_id,status,evaluation_account_id,generation_continuation_id) "
                "VALUES(?,?,'synthetic',NULL,'wait','先不发','','[]','[]',?,?,NULL,'wait',?,NULL)",
                (env.char["id"], env.char["version"], anchor + 1800, anchor, env.account_id),
            )
            clock.advance(48.0)
            env.runtime.operation_responses = _ScriptedResponses([
                _editorial("draft", "分享近期经历与互动", source_ids=[f"video:{bvid}"], angle="防波堤石缝里的小螃蟹"),
                _draft("退潮后防波堤石缝里藏着小螃蟹，好治愈。", [{"source_id": f"video:{bvid}", "source_excerpt": txt, "caption_excerpt": "防波堤石缝里"}]),
            ])
            await env.dynamics.evaluate(manual=False)

            clock.advance(600.0)
            _due(env.dynamics)
            env.runtime.operation_responses = _ScriptedResponses([_editorial("wait", "暂无新想法")])
            await env.dynamics.evaluate(manual=False)
            clock.advance(48.0)
            pid = env.store.execute(
                "INSERT INTO dynamic_posts(decision_id,character_id,character_version,model,content,reason,source_ids,sources,status,"
                "created_at,updated_at,content_hash,manual,account_id) VALUES(999,?,?,'synthetic','历史无入口稿','legacy',?,?,'pending_review',?,?,?,0,?)",
                (env.char["id"], env.char["version"], dump([f"video:{bvid}"]),
                 dump([{"id": f"video:{bvid}", "type": "watched_video", "video": {"bvid": bvid}}]),
                 clock.get(), clock.get(), content_hash("历史无入口稿"), env.account_id),
            ).lastrowid
            env.store.execute(
                "INSERT INTO dynamic_decisions(character_id,character_version,model,manual,action,reason,content,source_ids,sources,"
                "next_evaluation_at,created_at,post_id,status,evaluation_account_id,generation_continuation_id) "
                "VALUES(?,?,'synthetic',0,'post','legacy','历史无入口稿',?,?,?,?,?,'pending_review',?,NULL)",
                (env.char["id"], env.char["version"], dump([f"video:{bvid}"]),
                 dump([{"id": f"video:{bvid}", "type": "watched_video", "video": {"bvid": bvid}}]),
                 clock.get() + 1800, clock.get(), pid, env.account_id),
            )
        an = analyze_database(env.store, window_start=win["window_start"], window_end=win["window_end"], near_eligibility_seconds=near_s)
        assert len(an["transitions"]) == 2 and all(
            t["reversal_verdict"] == "indeterminate_unknown_entry" and t["is_reversal"] is False for t in an["transitions"]
        )
        return _pack("unknown_entry_no_reversal", [env], [an], evidence={"transitions": an["transitions"]},
                     assumptions=["任一侧入口未知（缺 manual 或缺 continuation）时强制判 indeterminate_unknown_entry 且 is_reversal=False。"])


async def _sc_reopen_new_evidence(tmp_dir: Path, win: dict[str, Any], *, near_s: float) -> dict[str, Any]:
    anchor, bvid = win["anchor_ts"], "BV00DEMO9001"
    v1, v2, c_txt = "港口浮标夜间会按固定节拍闪烁", "补读发现不同航道的闪光周期对应摩斯编号", "原来浮标闪光节拍还能对应海图编号"
    with _offline_env(tmp_dir / "comment") as ec, _offline_env(tmp_dir / "version") as ev:
        with _virtual_clock(anchor) as clock:
            await ec.dynamics.set_policy({"enabled": True, "auto_publish": False, "min_post_interval_seconds": 0, "max_posts_per_day": 0})
            _seed_video(ec, bvid, "夜间港口浮标信号", [{"start": 15, "text": v1}], anchor - 300)
            ec.runtime.operation_responses = _ScriptedResponses([_editorial("wait", "先看看评论区")])
            await ec.dynamics.evaluate(manual=False)
            clock.advance(1860.0)
            _due(ec.dynamics)
            cid = _seed_comment(ec, bvid, "99001", "60001", "海图迷", c_txt, clock.get() - 30)
            ec.runtime.operation_responses = _ScriptedResponses([
                _editorial("draft", "分享近期经历与互动", source_ids=[f"video:{bvid}", cid], angle="浮标节拍对应海图编号"),
                _draft("看到浮标节拍还能对应海图编号，一下子串起来了。", [
                    {"source_id": f"video:{bvid}", "source_excerpt": v1, "caption_excerpt": "浮标节拍"},
                    {"source_id": cid, "source_excerpt": c_txt, "caption_excerpt": "对应海图编号"},
                ]),
            ])
            await ec.dynamics.evaluate(manual=False)

        with _virtual_clock(anchor) as clock:
            await ev.dynamics.set_policy({"enabled": True, "auto_publish": False, "min_post_interval_seconds": 0, "max_posts_per_day": 0})
            _seed_video(ev, bvid, "夜间港口浮标信号", [{"start": 15, "text": v1}], anchor - 300, read_state="viewed")
            ev.runtime.operation_responses = _ScriptedResponses([_editorial("wait", "只读了前段，细节不够")])
            await ev.dynamics.evaluate(manual=False)
            clock.advance(1860.0)
            _due(ev.dynamics)
            _seed_video(ev, bvid, "夜间港口浮标信号", [{"start": 15, "text": v1}, {"start": 92, "text": v2}], clock.get() - 20)
            ev.runtime.operation_responses = _ScriptedResponses([
                _editorial("draft", "分享近期经历与互动", source_ids=[f"video:{bvid}"], angle="闪光周期对应摩斯编号"),
                _draft("补读完发现不同航道的闪光周期对应摩斯编号。", [{"source_id": f"video:{bvid}", "source_excerpt": v2, "caption_excerpt": "不同航道的闪光周期对应摩斯编号"}]),
            ])
            await ev.dynamics.evaluate(manual=False)

        an_c = analyze_database(ec.store, window_start=win["window_start"], window_end=win["window_end"], near_eligibility_seconds=near_s)
        an_v = analyze_database(ev.store, window_start=win["window_start"], window_end=win["window_end"], near_eligibility_seconds=near_s)
        tc, tv = an_c["transitions"][0], an_v["transitions"][0]
        assert tc["reversal_verdict"] == tv["reversal_verdict"] == "reopened_with_new_evidence"
        assert tc["is_reversal"] is False and tv["is_reversal"] is False
        assert f"comment:{bvid}:99001" in tc["evidence_diff"]["added_canonical_resources"]
        assert f"video:{bvid}" in tv["evidence_diff"]["updated_material_versions"]
        return _pack("reopen_with_new_evidence", [ec, ev], [an_c, an_v], evidence={"by_comment": tc, "by_version": tv},
                     assumptions=["同一 auto_evaluate 入口在主观等待后分别收到真实新评论与视频补读版本升级。"])


_SCENARIOS = {
    "single_video_vs_overlap": _sc_single_video_vs_overlap,
    "multi_material_window": _sc_multi_material,
    "zero_video_window": _sc_zero_video,
    "near_eligibility_interval": _sc_near_eligibility,
    "inspiration_dispositions": _sc_inspirations,
    "same_structure_counterfactual": _sc_same_structure,
    "wait_then_48s_other_entry": _sc_wait_48s_other_entry,
    "unknown_entry_no_reversal": _sc_unknown_entry,
    "reopen_with_new_evidence": _sc_reopen_new_evidence,
}


async def run_dynamic_intent_replay(
    *,
    scenarios: tuple[str, ...] | list[str] | None = None,
    near_eligibility_seconds: float = DEFAULT_NEAR_ELIGIBILITY_SECONDS,
) -> dict[str, Any]:
    """Execute controlled zero-write dynamic intent replay across all requested scenarios."""
    selected = tuple(scenarios) if scenarios else SCENARIO_ORDER
    if unknown := [name for name in selected if name not in _SCENARIOS]:
        raise ValueError(f"Unknown replay scenario(s): {', '.join(unknown)}")

    win, results = _window_reference(), {}
    with tempfile.TemporaryDirectory(prefix="dynamic-intent-replay-") as root_tmp:
        base = Path(root_tmp)
        for name in selected:
            results[name] = await _SCENARIOS[name](base / name, win, near_s=near_eligibility_seconds)

    decisions = [d for r in results.values() for d in r["decisions"]]
    transitions = [t for r in results.values() for t in r["transitions"]]
    zw = {
        "platform_adapter_calls": sum(r["zero_writes"]["platform_adapter_calls"] for r in results.values()),
        "account_writes": sum(r["zero_writes"]["account_writes"] for r in results.values()),
        "dynamic_write_attempts": sum(r["zero_writes"]["dynamic_write_attempts"] for r in results.values()),
    }
    zw["zero_writes_ok"] = all(zw[k] == 0 for k in ("platform_adapter_calls", "account_writes", "dynamic_write_attempts"))
    return {
        "window": win,
        "all_passed": all(r["passed"] for r in results.values()) and zw["zero_writes_ok"],
        "zero_write_verified": zw,
        "aggregate": {
            "scenario_count": len(results), "decision_count": len(decisions), "transition_count": len(transitions),
            "by_intent_category": dict(sorted(Counter(d["intent_category"] for d in decisions).items())),
            "by_entry_point": dict(sorted(Counter(d["entry_point"] for d in decisions).items())),
            "by_material_bucket": dict(sorted(Counter(d["material_bucket"] for d in decisions).items())),
            "by_reversal_verdict": dict(sorted(Counter(t["reversal_verdict"] for t in transitions).items())),
            "single_video_near_recovery_count": sum(bool(d["single_video_near_recovery"]) for d in decisions),
            "duplicate_obs_watch_overlap_decisions": sum(
                bool(d["selected_composition"]["has_public_observation_watched_video_overlap"])
                or bool((d["candidate_composition"] or {}).get("has_public_observation_watched_video_overlap"))
                for d in decisions
            ),
        },
        "scenarios": results,
        "assumptions_and_limits": {
            "verified_evidence_scope": [
                "全部 9 组场景经真实 Dynamics / rhythm / dedup / inspiration / BilibiliSightingsPlugin / ObservationLedger / Interests 代码路径执行。",
                "隔离临时 SQLite 与离线平台替身全程零平台写入（platform_adapter_calls / account_writes / dynamic_write_attempts 均为 0）。",
            ],
            "offline_assumptions": [
                "模型响应为确定性脚本夹具，时间窗口与间隔由虚拟时钟精确控制，不代表真实线上模型表达分布。",
            ],
            "unmeasured_external_metrics": [
                "未调用外部 Omni 推理网关，未测每百条实际 token、线上自发等待率、文案自然度盲评与真实 B 站回执。",
            ],
        },
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scenario", action="append", choices=SCENARIO_ORDER)
    parser.add_argument("--database", type=Path)
    parser.add_argument("--near-eligibility-seconds", type=float, default=DEFAULT_NEAR_ELIGIBILITY_SECONDS)
    args = parser.parse_args(argv)
    if args.database is not None:
        print(json.dumps(analyze_database(args.database, near_eligibility_seconds=args.near_eligibility_seconds), ensure_ascii=False, indent=2))
        return 0
    report = asyncio.run(run_dynamic_intent_replay(scenarios=args.scenario, near_eligibility_seconds=args.near_eligibility_seconds))
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["all_passed"] else 1


__all__ = [
    "DEFAULT_NEAR_ELIGIBILITY_SECONDS",
    "DEFAULT_SHORT_TRANSITION_SECONDS",
    "DEFAULT_WINDOW_TIMEZONE",
    "GENERIC_POST_REASONS",
    "SCENARIO_ORDER",
    "analyze_database",
    "analyze_decision_transitions",
    "analyze_source_composition",
    "canonical_source_ref",
    "classify_decision_record",
    "identify_entry_point",
    "main",
    "run_dynamic_intent_replay",
]

if __name__ == "__main__":
    raise SystemExit(main())
