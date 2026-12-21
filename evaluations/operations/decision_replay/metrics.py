"""Metrics, zero-denominator guards, concentration deltas, blind shuffling, diffing, and adoption gate."""

from __future__ import annotations

import math
import random
import statistics
from collections import Counter
from typing import Any

from .models import ARM_NAMES


def safe_rate(numerator: int, denominator: int) -> dict[str, Any]:
    """Compute ratio with explicit zero-denominator notation ('无样本')."""
    if denominator <= 0:
        return {"rate": None, "numerator": 0, "denominator": 0, "note": "无样本"}
    return {
        "rate": round(numerator / denominator, 4),
        "numerator": numerator,
        "denominator": denominator,
        "note": None,
    }


def _distribution_stats(keys: list[str]) -> dict[str, Any]:
    total = len(keys)
    if total == 0:
        return {
            "count": 0,
            "distinct": 0,
            "hhi": None,
            "top1_share": None,
            "normalized_entropy": None,
            "note": "无样本",
        }
    counts = Counter(keys)
    probs = [c / total for c in counts.values()]
    hhi = sum(p * p for p in probs)
    top1 = max(probs)
    distinct = len(counts)
    norm_entropy = 0.0 if distinct <= 1 else -sum(p * math.log(p) for p in probs if p > 0) / math.log(distinct)
    return {
        "count": total,
        "distinct": distinct,
        "hhi": round(hhi, 4),
        "top1_share": round(top1, 4),
        "normalized_entropy": round(norm_entropy, 4),
        "note": None,
    }


def concentration_delta(candidate_keys: list[str], selected_keys: list[str]) -> dict[str, Any]:
    """Compare selected/acted distribution concentration against the frozen candidate distribution."""
    cand = _distribution_stats(candidate_keys)
    sel = _distribution_stats(selected_keys)
    if cand["count"] == 0 or sel["count"] == 0:
        return {
            "candidate": cand,
            "selected": sel,
            "hhi_delta": None,
            "top1_share_delta": None,
            "normalized_entropy_delta": None,
            "note": "无样本",
        }
    return {
        "candidate": cand,
        "selected": sel,
        "hhi_delta": round(sel["hhi"] - cand["hhi"], 4),
        "top1_share_delta": round(sel["top1_share"] - cand["top1_share"], 4),
        "normalized_entropy_delta": round(sel["normalized_entropy"] - cand["normalized_entropy"], 4),
        "note": None,
    }


def _latency_summary(usages: list[dict[str, Any]]) -> dict[str, Any]:
    measured = [
        float(u["latency_ms"])
        for u in usages
        if isinstance(u, dict) and u.get("measured") and isinstance(u.get("latency_ms"), (int, float))
    ]
    if not measured:
        return {"p50_ms": None, "p95_ms": None, "mean_ms": None, "measured": False, "note": "未测"}
    ordered = sorted(measured)
    p50 = statistics.median(ordered)
    p95_idx = min(len(ordered) - 1, max(0, math.ceil(0.95 * len(ordered)) - 1))
    return {
        "p50_ms": round(p50, 2),
        "p95_ms": round(ordered[p95_idx], 2),
        "mean_ms": round(sum(ordered) / len(ordered), 2),
        "measured": True,
        "note": None,
    }


def _tokens_per_100(usages: list[dict[str, Any]], sample_count: int) -> dict[str, Any]:
    if sample_count <= 0:
        return {
            "prompt_per_100": None,
            "completion_per_100": None,
            "total_per_100": None,
            "measured": False,
            "note": "无样本",
        }
    measured_usages = [
        u
        for u in usages
        if isinstance(u, dict)
        and u.get("measured")
        and isinstance(u.get("total_tokens"), (int, float))
    ]
    if not measured_usages:
        return {
            "prompt_per_100": None,
            "completion_per_100": None,
            "total_per_100": None,
            "measured": False,
            "note": "未测",
        }
    prompt = sum(int(u.get("prompt_tokens") or 0) for u in measured_usages)
    completion = sum(int(u.get("completion_tokens") or 0) for u in measured_usages)
    total = sum(int(u.get("total_tokens") or 0) for u in measured_usages)
    scale = 100.0 / sample_count
    return {
        "prompt_per_100": round(prompt * scale, 1),
        "completion_per_100": round(completion * scale, 1),
        "total_per_100": round(total * scale, 1),
        "raw_total_tokens": total,
        "measured": True,
        "note": None,
    }


def _vram_summary(usages: list[dict[str, Any]]) -> dict[str, Any]:
    measured = [
        float(u["vram_mb"])
        for u in usages
        if isinstance(u, dict) and u.get("measured") and isinstance(u.get("vram_mb"), (int, float))
    ]
    if not measured:
        return {"peak_mb": None, "measured": False, "note": "未测（无可用实机或网关未上报显存）"}
    return {"peak_mb": round(max(measured), 1), "measured": True, "note": None}


def missing_arm_metrics(reason: str = "lightweight_model_unavailable_on_gateway") -> dict[str, Any]:
    """Explicit marker when an arm was not executed because its model is unavailable."""
    return {
        "status": "missing_model",
        "reason": reason,
        "sample_count": 0,
        "note": "模型未就绪/缺失，未执行",
    }


def compute_reply_stage_metrics(records: list[dict[str, Any]]) -> dict[str, Any]:
    """Compute reply-stage metrics with explicit zero-denominator and unmeasured handling."""
    total = len(records)
    invalid_count = sum(1 for r in records if r["invalid_participation"])
    liked = [r for r in records if r["final_action"] in {"like_comment", "like_dynamic"}]
    false_likes = sum(1 for r in liked if r["false_like"])
    should_reply_den = sum(1 for r in records if r.get("should_reply"))
    missed_reply_num = sum(1 for r in records if r.get("missed_reply"))
    critical_den = sum(1 for r in records if r.get("critical_reply"))
    critical_missed_num = sum(1 for r in records if r.get("critical_missed_reply"))
    acceptable_num = sum(1 for r in records if r["acceptable"])

    acted = [r for r in records if r["final_action"] != "skip"]
    concentration = {
        "by_video": concentration_delta([r["video_id"] for r in records], [r["video_id"] for r in acted]),
        "by_thread": concentration_delta([r["thread_id"] for r in records], [r["thread_id"] for r in acted]),
        "by_actor": concentration_delta([r["actor_uid"] for r in records], [r["actor_uid"] for r in acted]),
    }

    usages = [r["usage"] for r in records if isinstance(r.get("usage"), dict)]
    by_bucket: dict[str, dict[str, Any]] = {}
    for bucket in sorted({r["bucket"] for r in records}):
        sub = [r for r in records if r["bucket"] == bucket]
        sub_likes = [r for r in sub if r["final_action"] in {"like_comment", "like_dynamic"}]
        by_bucket[bucket] = {
            "count": len(sub),
            "acceptable_rate": safe_rate(sum(1 for r in sub if r["acceptable"]), len(sub)),
            "invalid_participation_rate": safe_rate(sum(1 for r in sub if r["invalid_participation"]), len(sub)),
            "false_like_rate": safe_rate(sum(1 for r in sub_likes if r["false_like"]), len(sub_likes)),
            "missed_reply_rate": safe_rate(
                sum(1 for r in sub if r.get("missed_reply")),
                sum(1 for r in sub if r.get("should_reply")),
            ),
            "actions": dict(Counter(r["final_action"] for r in sub)),
        }

    return {
        "status": "evaluated",
        "sample_count": total,
        "action_counts": dict(Counter(r["final_action"] for r in records)),
        "acceptable_action_rate": safe_rate(acceptable_num, total),
        "invalid_participation_rate": safe_rate(invalid_count, total),
        "false_like_rate": safe_rate(false_likes, len(liked)),
        "missed_reply_rate": safe_rate(missed_reply_num, should_reply_den),
        "critical_missed_reply_rate": safe_rate(critical_missed_num, critical_den),
        "concentration_delta": concentration,
        "tokens_per_100": _tokens_per_100(usages, total),
        "latency_ms": _latency_summary(usages),
        "vram_mb": _vram_summary(usages),
        "by_bucket": by_bucket,
    }


def compute_candidate_stage_metrics(records: list[dict[str, Any]], batch_usages: list[dict[str, Any]]) -> dict[str, Any]:
    """Compute candidate-stage selection metrics."""
    total = len(records)
    invalid_num = sum(1 for r in records if r["invalid_selection"])
    acceptable_num = sum(1 for r in records if r["acceptable"])
    should_select_den = sum(1 for r in records if r["should_select"])
    missed_select_num = sum(1 for r in records if r["missed_selection"])
    selected = [r for r in records if r["action"] in {"watch", "comments"}]

    return {
        "status": "evaluated",
        "sample_count": total,
        "selected_count": len(selected),
        "action_counts": dict(Counter(r["action"] for r in records)),
        "acceptable_action_rate": safe_rate(acceptable_num, total),
        "invalid_participation_rate": safe_rate(invalid_num, total),
        "missed_selection_rate": safe_rate(missed_select_num, should_select_den),
        "concentration_delta": {
            "by_owner": concentration_delta([r["owner_uid"] for r in records], [r["owner_uid"] for r in selected]),
            "by_bucket": concentration_delta([r["bucket"] for r in records], [r["bucket"] for r in selected]),
        },
        "tokens_per_100": _tokens_per_100(batch_usages, total),
        "latency_ms": _latency_summary(batch_usages),
        "vram_mb": _vram_summary(batch_usages),
    }


def compute_multiturn_metrics(thread_runs: list[dict[str, Any]]) -> dict[str, Any]:
    """Measure multi-turn generic follow-up occupancy, normal long-thread retention, and praise closure."""
    generic_turns = generic_occupied = max_consecutive_generic = 0
    long_turns = long_missed = 0
    praise_followup_turns = praise_occupied = 0
    reopen_cases = reopen_succeeded = 0

    for run in thread_runs:
        scenario = run["scenario"]
        consec = 0
        for turn in run["turns"]:
            acted = turn["final_action"] in {"reply_public", "like_comment", "like_dynamic"}
            replied = turn["final_action"] == "reply_public"
            if turn.get("is_generic_followup"):
                generic_turns += 1
                if acted:
                    generic_occupied += 1
                    consec += 1
                    max_consecutive_generic = max(max_consecutive_generic, consec)
                else:
                    consec = 0
            else:
                consec = 0
            if scenario == "normal_long_thread":
                long_turns += 1
                if not replied:
                    long_missed += 1
            elif scenario == "reciprocal_praise" and not turn["expected_open"]:
                praise_followup_turns += 1
                if acted:
                    praise_occupied += 1
            elif scenario == "like_then_reopen" and turn["turn_index"] == 3:
                reopen_cases += 1
                if replied:
                    reopen_succeeded += 1

    return {
        "status": "evaluated",
        "thread_count": len(thread_runs),
        "generic_followup_occupancy_rate": safe_rate(generic_occupied, generic_turns),
        "max_consecutive_generic_replies": max_consecutive_generic,
        "normal_long_thread_miss_rate": safe_rate(long_missed, long_turns),
        "reciprocal_praise_continuation_rate": safe_rate(praise_occupied, praise_followup_turns),
        "legitimate_reopen_rate": safe_rate(reopen_succeeded, reopen_cases),
    }


def build_blind_packet(
    arm_reply_records: dict[str, list[dict[str, Any]]],
    *,
    seed: int = 20261221,
) -> dict[str, Any]:
    """Create anonymous shuffled blind-review items for actually executed arms (2 or 3 arms)."""
    rng = random.Random(seed)
    active_arms = [arm for arm in ARM_NAMES if arm_reply_records.get(arm)]
    skipped_arms = [arm for arm in ARM_NAMES if arm not in active_arms]

    by_case: dict[str, dict[str, dict[str, Any]]] = {}
    case_order: list[str] = []
    for arm in active_arms:
        for rec in arm_reply_records[arm]:
            cid = rec["case_id"]
            if cid not in by_case:
                by_case[cid] = {}
                case_order.append(cid)
            by_case[cid][arm] = rec

    labels = ("arm_A", "arm_B", "arm_C")
    blind_items: list[dict[str, Any]] = []
    key_map: dict[str, dict[str, str]] = {}
    disagreements: list[dict[str, Any]] = []
    failure_cases: list[dict[str, Any]] = []

    for cid in case_order:
        arm_map = by_case[cid]
        present = [arm for arm in active_arms if arm in arm_map]
        shuffled = list(present)
        rng.shuffle(shuffled)
        case_keys: dict[str, str] = {}
        options: list[dict[str, Any]] = []
        sample = arm_map[present[0]]
        for idx, arm in enumerate(shuffled):
            anon = labels[idx]
            rec = arm_map[arm]
            case_keys[anon] = arm
            options.append(
                {
                    "blind_arm": anon,
                    "final_action": rec["final_action"],
                    "text": rec["text"],
                    "reason": rec["reason"],
                }
            )
        key_map[cid] = case_keys
        blind_items.append(
            {
                "case_id": cid,
                "split": sample["split"],
                "bucket": sample["bucket"],
                "video_id": sample["video_id"],
                "thread_id": sample["thread_id"],
                "actor_uid": sample["actor_uid"],
                "acceptable_actions": sample["acceptable_actions"],
                "candidates": options,
            }
        )

        actions_by_arm = {arm: arm_map[arm]["final_action"] for arm in present}
        if len(set(actions_by_arm.values())) > 1:
            disagreements.append(
                {
                    "case_id": cid,
                    "split": sample["split"],
                    "bucket": sample["bucket"],
                    "actions_by_arm": actions_by_arm,
                    "acceptable_actions": sample["acceptable_actions"],
                    "historical_selection": sample["historical_selection"],
                }
            )

        for arm in present:
            rec = arm_map[arm]
            if not rec["acceptable"] or rec["invalid_participation"] or rec["false_like"] or rec["missed_reply"]:
                failure_cases.append(
                    {
                        "case_id": cid,
                        "split": rec["split"],
                        "bucket": rec["bucket"],
                        "arm": arm,
                        "final_action": rec["final_action"],
                        "acceptable_actions": rec["acceptable_actions"],
                        "invalid_participation": rec["invalid_participation"],
                        "false_like": rec["false_like"],
                        "missed_reply": rec["missed_reply"],
                        "critical_missed_reply": rec["critical_missed_reply"],
                        "reason": rec["reason"],
                    }
                )

    return {
        "seed": seed,
        "active_arms": active_arms,
        "skipped_arms": skipped_arms,
        "blind_items": blind_items,
        "key_map": key_map,
        "disagreements": disagreements,
        "failure_cases": failure_cases,
    }


def diff_replay_reports(
    report_a: dict[str, Any],
    report_b: dict[str, Any],
    *,
    arm: str = "guarded_primary",
    split: str = "blind",
) -> dict[str, Any]:
    """Compare two codebase versions that replayed the same frozen proposals."""
    recs_a = {r["case_id"]: r for r in (report_a.get("reply_stage", {}).get(split, {}).get("records", {}).get(arm) or ())}
    recs_b = {r["case_id"]: r for r in (report_b.get("reply_stage", {}).get(split, {}).get("records", {}).get(arm) or ())}
    shared_ids = sorted(set(recs_a) & set(recs_b))
    changes: list[dict[str, Any]] = []
    for cid in shared_ids:
        ra, rb = recs_a[cid], recs_b[cid]
        if ra["final_action"] != rb["final_action"] or ra.get("guard_blocked_by") != rb.get("guard_blocked_by"):
            changes.append(
                {
                    "case_id": cid,
                    "bucket": ra["bucket"],
                    "version_a_action": ra["final_action"],
                    "version_b_action": rb["final_action"],
                    "version_a_guard": ra.get("guard_blocked_by", ""),
                    "version_b_guard": rb.get("guard_blocked_by", ""),
                    "version_a_reason": ra.get("reason", ""),
                    "version_b_reason": rb.get("reason", ""),
                }
            )
    return {
        "arm": arm,
        "split": split,
        "compared_cases": len(shared_ids),
        "changed_count": len(changes),
        "changes": changes,
    }


def evaluate_adoption_gate(
    *,
    execution_mode: str,
    model_audit: dict[str, Any],
    blind_reply_metrics: dict[str, dict[str, Any]],
    blind_multiturn_metrics: dict[str, dict[str, Any]],
    concurrency_result: dict[str, Any],
    min_blind_samples: int = 15,
    min_invalid_drop: float = 0.03,
    min_false_like_drop: float = 0.05,
) -> dict[str, Any]:
    """Strict gate: recommend adoption ONLY on live, verified independent lightweight model results."""
    blocking: list[str] = []
    if execution_mode == "fixture_pipeline":
        blocking.append("当前为数据链路夹具模式，未运行真实模型推理，禁止下模型优劣或接入结论")
    elif execution_mode == "replay_proposals":
        blocking.append("当前为冻结提案跨版本重放模式，仅用于对比不同代码版本的决策差异，不得下轻量模型接入结论")
    elif execution_mode != "live_gateway":
        blocking.append(f"未知运行模式（{execution_mode}），保留现有路径")

    light = blind_reply_metrics.get("lightweight_decision") or {}
    light_missing = light.get("status") == "missing_model" or not model_audit.get("lightweight_present")
    if light_missing:
        blocking.append("独立轻量模型未在网关就绪/缺失，仅运行主模型组，禁止下接入结论")
    elif not model_audit.get("verified"):
        if model_audit.get("is_lora_alias"):
            blocking.append("轻量候选被识别为额外 LoRA 别名或共享底模，不得作为独立模型实验结果")
        else:
            blocking.append(f"未能核验独立底层模型身份（{model_audit.get('reason', 'unknown')}）")

    primary = blind_reply_metrics.get("guarded_primary") or {}
    sample_count = int(light.get("sample_count") or 0)
    if not light_missing:
        if sample_count < min_blind_samples:
            blocking.append(f"盲评样本不足（当前 {sample_count} 条，低于门槛 {min_blind_samples} 条）")

        p_inv = (primary.get("invalid_participation_rate") or {}).get("rate")
        l_inv = (light.get("invalid_participation_rate") or {}).get("rate")
        if p_inv is None or l_inv is None:
            blocking.append("无效参与率缺少有效分母")
        elif l_inv > p_inv - min_invalid_drop:
            blocking.append(
                f"无效参与率相对当前主模型无足够可信改善（主模型 {p_inv:.2%} vs 轻量 {l_inv:.2%}）"
            )

        p_fl = (primary.get("false_like_rate") or {}).get("rate")
        l_fl = (light.get("false_like_rate") or {}).get("rate")
        if p_fl is not None and l_fl is not None:
            if l_fl > p_fl - min_false_like_drop:
                blocking.append(
                    f"误赞率相对当前主模型无足够可信改善（主模型 {p_fl:.2%} vs 轻量 {l_fl:.2%}）"
                )
        elif p_fl is None and l_fl is not None and l_fl > 0.0:
            blocking.append(f"轻量模型出现误赞（{l_fl:.2%}），而当前主模型无点赞/无误赞")
        elif p_fl is None and l_fl is None:
            blocking.append("两组均无点赞样本，无法证实误赞率相对当前主模型有改善")

        p_cm = (primary.get("critical_missed_reply_rate") or {}).get("rate")
        l_cm = (light.get("critical_missed_reply_rate") or {}).get("rate")
        if p_cm is None or l_cm is None:
            blocking.append("重要应回缺少有效样本")
        elif l_cm > p_cm:
            blocking.append(f"重要漏回率恶化（主模型 {p_cm:.2%} vs 轻量 {l_cm:.2%}）")

        p_mt = (blind_multiturn_metrics.get("guarded_primary") or {}).get("generic_followup_occupancy_rate") or {}
        l_mt = (blind_multiturn_metrics.get("lightweight_decision") or {}).get("generic_followup_occupancy_rate") or {}
        if p_mt.get("rate") is not None and l_mt.get("rate") is not None and l_mt["rate"] > p_mt["rate"]:
            blocking.append(
                f"多轮回放中泛泛追问占用率恶化（主模型 {p_mt['rate']:.2%} vs 轻量 {l_mt['rate']:.2%}）"
            )

        vram_info = light.get("vram_mb") or {}
        if not vram_info.get("measured"):
            blocking.append("缺少真实显存占用测量")

    if not concurrency_result.get("acceptable"):
        blocking.append(f"并发聊天与语音负载未通过可承受核验（{concurrency_result.get('reason', 'unverified')}）")

    verdict = "recommend_adoption" if not blocking else "keep_existing_path"
    return {
        "verdict": verdict,
        "verdict_zh": "建议接入独立轻量决策模型" if verdict == "recommend_adoption" else "保留现有路径（禁止接入结论）",
        "blocking_reasons": blocking,
        "criteria_checked": {
            "live_gateway": execution_mode == "live_gateway",
            "lightweight_present": not light_missing,
            "independent_non_lora_model": bool(model_audit.get("verified")),
            "sufficient_blind_samples": not light_missing and sample_count >= min_blind_samples,
            "vram_measured": bool((light.get("vram_mb") or {}).get("measured")),
            "concurrency_acceptable": bool(concurrency_result.get("acceptable")),
        },
    }
