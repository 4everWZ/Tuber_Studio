"""Metrics, zero-denominator guards, concentration deltas, blind shuffling, and adoption gate."""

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
        return {
            "rate": None,
            "numerator": 0,
            "denominator": 0,
            "note": "无样本",
        }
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
    if distinct <= 1:
        norm_entropy = 0.0
    else:
        entropy = -sum(p * math.log(p) for p in probs if p > 0)
        norm_entropy = entropy / math.log(distinct)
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


def _latency_summary(latencies_ms: list[float]) -> dict[str, Any]:
    if not latencies_ms:
        return {"p50_ms": None, "p95_ms": None, "mean_ms": None, "note": "无样本"}
    ordered = sorted(float(v) for v in latencies_ms)
    p50 = statistics.median(ordered)
    p95_idx = min(len(ordered) - 1, max(0, math.ceil(0.95 * len(ordered)) - 1))
    p95 = ordered[p95_idx]
    return {
        "p50_ms": round(p50, 2),
        "p95_ms": round(p95, 2),
        "mean_ms": round(sum(ordered) / len(ordered), 2),
        "note": None,
    }


def _tokens_per_100(usages: list[dict[str, Any]], sample_count: int) -> dict[str, Any]:
    if sample_count <= 0:
        return {
            "prompt_per_100": None,
            "completion_per_100": None,
            "total_per_100": None,
            "note": "无样本",
        }
    prompt = sum(int(u.get("prompt_tokens") or 0) for u in usages)
    completion = sum(int(u.get("completion_tokens") or 0) for u in usages)
    total = sum(int(u.get("total_tokens") or (int(u.get("prompt_tokens") or 0) + int(u.get("completion_tokens") or 0))) for u in usages)
    scale = 100.0 / sample_count
    return {
        "prompt_per_100": round(prompt * scale, 1),
        "completion_per_100": round(completion * scale, 1),
        "total_per_100": round(total * scale, 1),
        "raw_total_tokens": total,
        "note": None,
    }


def _vram_summary(usages: list[dict[str, Any]]) -> dict[str, Any]:
    measured = [float(u["vram_mb"]) for u in usages if isinstance(u.get("vram_mb"), (int, float))]
    if not measured:
        return {"peak_mb": None, "measured": False, "note": "未实测（无可用实机或网关未上报显存）"}
    return {"peak_mb": round(max(measured), 1), "measured": True, "note": None}


def compute_reply_stage_metrics(records: list[dict[str, Any]]) -> dict[str, Any]:
    """Compute all required reply-stage metrics with explicit zero-denominator handling."""
    total = len(records)
    invalid_count = sum(1 for r in records if r["invalid_participation"])
    liked = [r for r in records if r["final_action"] in {"like_comment", "like_dynamic"}]
    false_likes = sum(1 for r in liked if r["false_like"])
    should_reply_rows = [r for r in records if r.get("missed_reply") or r["final_action"] == "reply_public" and r["case_id"] in {x["case_id"] for x in records if x.get("_should_reply")}]
    # Use explicit flags stored on records when available
    should_reply_den = sum(1 for r in records if r.get("should_reply"))
    missed_reply_num = sum(1 for r in records if r.get("missed_reply"))
    critical_den = sum(1 for r in records if r.get("critical_reply"))
    critical_missed_num = sum(1 for r in records if r.get("critical_missed_reply"))
    acceptable_num = sum(1 for r in records if r["acceptable"])

    acted = [r for r in records if r["final_action"] != "skip"]
    concentration = {
        "by_video": concentration_delta(
            [r["video_id"] for r in records],
            [r["video_id"] for r in acted],
        ),
        "by_thread": concentration_delta(
            [r["thread_id"] for r in records],
            [r["thread_id"] for r in acted],
        ),
        "by_actor": concentration_delta(
            [r["actor_uid"] for r in records],
            [r["actor_uid"] for r in acted],
        ),
    }

    usages = [r["usage"] for r in records]
    latencies = [float(r["usage"]["latency_ms"]) for r in records if r.get("usage")]
    action_counts = dict(Counter(r["final_action"] for r in records))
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

    del should_reply_rows  # unused local cleaned
    return {
        "sample_count": total,
        "action_counts": action_counts,
        "acceptable_action_rate": safe_rate(acceptable_num, total),
        "invalid_participation_rate": safe_rate(invalid_count, total),
        "false_like_rate": safe_rate(false_likes, len(liked)),
        "missed_reply_rate": safe_rate(missed_reply_num, should_reply_den),
        "critical_missed_reply_rate": safe_rate(critical_missed_num, critical_den),
        "concentration_delta": concentration,
        "tokens_per_100": _tokens_per_100(usages, total),
        "latency_ms": _latency_summary(latencies),
        "vram_mb": _vram_summary(usages),
        "by_bucket": by_bucket,
    }


def compute_candidate_stage_metrics(records: list[dict[str, Any]], batch_usages: list[dict[str, Any]]) -> dict[str, Any]:
    """Compute candidate-stage selection preference and concentration metrics."""
    total = len(records)
    invalid_num = sum(1 for r in records if r["invalid_selection"])
    acceptable_num = sum(1 for r in records if r["acceptable"])
    should_select_den = sum(1 for r in records if r["should_select"])
    missed_select_num = sum(1 for r in records if r["missed_selection"])
    selected = [r for r in records if r["action"] in {"watch", "comments"}]

    return {
        "sample_count": total,
        "selected_count": len(selected),
        "action_counts": dict(Counter(r["action"] for r in records)),
        "acceptable_action_rate": safe_rate(acceptable_num, total),
        "invalid_participation_rate": safe_rate(invalid_num, total),
        "missed_selection_rate": safe_rate(missed_select_num, should_select_den),
        "concentration_delta": {
            "by_owner": concentration_delta(
                [r["owner_uid"] for r in records],
                [r["owner_uid"] for r in selected],
            ),
            "by_bucket": concentration_delta(
                [r["bucket"] for r in records],
                [r["bucket"] for r in selected],
            ),
        },
        "tokens_per_100": _tokens_per_100(batch_usages, total),
        "latency_ms": _latency_summary([float(u["latency_ms"]) for u in batch_usages]),
        "vram_mb": _vram_summary(batch_usages),
    }


def compute_multiturn_metrics(thread_runs: list[dict[str, Any]]) -> dict[str, Any]:
    """Measure multi-turn generic follow-up occupancy, normal long-thread retention, and praise closure."""
    generic_turns = 0
    generic_occupied = 0
    max_consecutive_generic = 0
    long_turns = 0
    long_missed = 0
    praise_followup_turns = 0
    praise_occupied = 0
    reopen_cases = 0
    reopen_succeeded = 0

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
    """Create anonymous shuffled blind-review items and a separate unblinding key map."""
    rng = random.Random(seed)
    by_case: dict[str, dict[str, dict[str, Any]]] = {}
    case_order: list[str] = []
    for arm in ARM_NAMES:
        for rec in arm_reply_records.get(arm, ()):
            cid = rec["case_id"]
            if cid not in by_case:
                by_case[cid] = {}
                case_order.append(cid)
            by_case[cid][arm] = rec

    blind_items: list[dict[str, Any]] = []
    key_map: dict[str, dict[str, str]] = {}
    disagreements: list[dict[str, Any]] = []
    failure_cases: list[dict[str, Any]] = []

    labels = ("arm_A", "arm_B", "arm_C")
    for cid in case_order:
        arm_map = by_case[cid]
        arms_present = [arm for arm in ARM_NAMES if arm in arm_map]
        shuffled = list(arms_present)
        rng.shuffle(shuffled)
        case_keys: dict[str, str] = {}
        options: list[dict[str, Any]] = []
        sample = arm_map[arms_present[0]]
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

        actions_by_arm = {arm: arm_map[arm]["final_action"] for arm in arms_present}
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

        for arm in arms_present:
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
        "blind_items": blind_items,
        "key_map": key_map,
        "disagreements": disagreements,
        "failure_cases": failure_cases,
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
    """Strict gate: recommend adoption ONLY on credible live independent improvements with acceptable load."""
    blocking: list[str] = []
    if execution_mode != "live_gateway":
        blocking.append("当前为本地合成对照，无真实设备/实机模型测量，必须保留现有路径")

    if not model_audit.get("verified"):
        if model_audit.get("is_lora_alias"):
            blocking.append("轻量候选被识别为额外 LoRA 别名或共享底模，不得作为独立模型实验结果")
        else:
            blocking.append(f"未能核验独立底层模型身份（{model_audit.get('reason', 'unknown')}）")

    primary = blind_reply_metrics.get("improved_primary") or {}
    light = blind_reply_metrics.get("lightweight_decision") or {}
    sample_count = int(light.get("sample_count") or 0)
    if sample_count < min_blind_samples:
        blocking.append(f"盲评样本不足（当前 {sample_count} 条，低于门槛 {min_blind_samples} 条）")

    p_inv = (primary.get("invalid_participation_rate") or {}).get("rate")
    l_inv = (light.get("invalid_participation_rate") or {}).get("rate")
    if p_inv is None or l_inv is None:
        blocking.append("无效参与率缺少有效分母")
    elif l_inv > p_inv - min_invalid_drop:
        blocking.append(
            f"无效参与率相对改进后主模型无足够可信改善（主模型 {p_inv:.2%} vs 轻量 {l_inv:.2%}）"
        )

    p_fl = (primary.get("false_like_rate") or {}).get("rate")
    l_fl = (light.get("false_like_rate") or {}).get("rate")
    if p_fl is not None and l_fl is not None:
        if l_fl > p_fl - min_false_like_drop:
            blocking.append(
                f"误赞率相对改进后主模型无足够可信改善（主模型 {p_fl:.2%} vs 轻量 {l_fl:.2%}）"
            )
    elif p_fl is None and l_fl is not None and l_fl > 0.0:
        blocking.append(f"轻量模型出现误赞（{l_fl:.2%}），而改进后主模型无点赞/无误赞")
    elif p_fl is None and l_fl is None:
        blocking.append("两组均无点赞样本，无法证实误赞率相对改进后主模型有改善")

    p_cm = (primary.get("critical_missed_reply_rate") or {}).get("rate")
    l_cm = (light.get("critical_missed_reply_rate") or {}).get("rate")
    if p_cm is None or l_cm is None:
        blocking.append("重要应回缺少有效样本")
    elif l_cm > p_cm:
        blocking.append(
            f"重要漏回率恶化（主模型 {p_cm:.2%} vs 轻量 {l_cm:.2%}）"
        )

    p_mt = (blind_multiturn_metrics.get("improved_primary") or {}).get("generic_followup_occupancy_rate") or {}
    l_mt = (blind_multiturn_metrics.get("lightweight_decision") or {}).get("generic_followup_occupancy_rate") or {}
    if p_mt.get("rate") is not None and l_mt.get("rate") is not None and l_mt["rate"] > p_mt["rate"]:
        blocking.append(
            f"多轮回放中泛泛追问占用率恶化（主模型 {p_mt['rate']:.2%} vs 轻量 {l_mt['rate']:.2%}）"
        )

    vram_info = light.get("vram_mb") or {}
    if not vram_info.get("measured"):
        blocking.append("缺少真实显存占用测量")

    if not concurrency_result.get("acceptable"):
        blocking.append(
            f"并发聊天与语音负载下排队退化不可承受（{concurrency_result.get('reason', 'queue_degraded')}）"
        )

    verdict = "recommend_adoption" if not blocking else "keep_existing_path"
    return {
        "verdict": verdict,
        "verdict_zh": "建议接入独立轻量决策模型" if verdict == "recommend_adoption" else "保留现有路径",
        "blocking_reasons": blocking,
        "criteria_checked": {
            "live_gateway": execution_mode == "live_gateway",
            "independent_non_lora_model": bool(model_audit.get("verified")),
            "sufficient_blind_samples": sample_count >= min_blind_samples,
            "vram_measured": bool(vram_info.get("measured")),
            "concurrency_acceptable": bool(concurrency_result.get("acceptable")),
        },
    }
