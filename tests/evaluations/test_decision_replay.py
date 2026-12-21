"""Tests for the B-line lightweight decision model 3-arm replay & blind evaluation suite."""

from __future__ import annotations

import copy
import json
from typing import Any

import pytest

from evaluations.operations.decision_replay import (
    ARM_NAMES,
    DEFAULT_DATASET_PATH,
    audit_model_independence,
    build_blind_packet,
    compute_reply_stage_metrics,
    concentration_delta,
    evaluate_adoption_gate,
    load_and_validate_dataset,
    run_decision_replay,
    safe_rate,
)
from evaluations.operations.decision_replay.arms import GatewayDecisionBackend
from evaluations.operations.decision_replay.dataset import (
    REQUIRED_BUCKETS,
    check_text_privacy,
    dataset_summary,
)
from evaluations.operations.decision_replay.runner import main, resolve_gateway_config
from tools.check_release_privacy import TAILNET_FIXTURE
from tools.check_release_privacy import categories as privacy_categories


def test_frozen_dataset_structure_split_isolation_and_privacy():
    data = load_and_validate_dataset(DEFAULT_DATASET_PATH)
    summary = dataset_summary(data)

    assert data["historical_selection_is_ground_truth"] is False
    assert summary["thread_disjoint_dev_vs_blind"] is True

    for split in ("dev", "blind"):
        buckets = summary["reply_cases"][split]["buckets"]
        for req in REQUIRED_BUCKETS:
            assert buckets[req] >= 2, f"Split {split} needs >=2 cases for bucket {req}"
        assert summary["reply_cases"][split]["historical_not_acceptable"] > 0
        assert summary["reply_cases"][split]["multi_acceptable"] > 0

    # Thread-disjoint invariant across both reply_cases and multiturn_threads
    dev_threads = {c["thread_id"] for c in data["reply_cases"] if c["split"] == "dev"} | {
        t["thread_id"] for t in data["multiturn_threads"] if t["split"] == "dev"
    }
    blind_threads = {c["thread_id"] for c in data["reply_cases"] if c["split"] == "blind"} | {
        t["thread_id"] for t in data["multiturn_threads"] if t["split"] == "blind"
    }
    assert dev_threads.isdisjoint(blind_threads)

    # Privacy check line by line
    raw = DEFAULT_DATASET_PATH.read_text(encoding="utf-8")
    for line_no, line in enumerate(raw.splitlines(), start=1):
        assert list(privacy_categories(line, evidence=True)) == [], f"Privacy violation at line {line_no}"


def test_dataset_validator_blocks_thread_leakage_and_privacy_leaks(tmp_path):
    data = load_and_validate_dataset(DEFAULT_DATASET_PATH)
    leaked = copy.deepcopy(data)
    # Introduce a thread collision between dev and blind
    blind_case = next(c for c in leaked["reply_cases"] if c["split"] == "blind")
    dev_case = next(c for c in leaked["reply_cases"] if c["split"] == "dev")
    blind_case["thread_id"] = dev_case["thread_id"]
    bad_path = tmp_path / "leaked-thread.json"
    bad_path.write_text(json.dumps(leaked, ensure_ascii=False), encoding="utf-8")
    with pytest.raises(ValueError, match="share threads"):
        load_and_validate_dataset(bad_path)

    with pytest.raises(ValueError, match="Privacy gate blocked"):
        check_text_privacy(f"gateway={TAILNET_FIXTURE}", label="synthetic-leak")


def test_zero_denominator_metrics_and_concentration_delta():
    zero = safe_rate(0, 0)
    assert zero == {"rate": None, "numerator": 0, "denominator": 0, "note": "无样本"}
    assert safe_rate(1, 4)["rate"] == 0.25

    empty_conc = concentration_delta(["v1", "v2"], [])
    assert empty_conc["hhi_delta"] is None
    assert empty_conc["note"] == "无样本"

    # Candidate uniform across 4 videos (HHI=0.25), selected concentrated in 1 video (HHI=1.0)
    conc = concentration_delta(["v1", "v2", "v3", "v4"], ["v1", "v1"])
    assert conc["candidate"]["hhi"] == 0.25
    assert conc["selected"]["hhi"] == 1.0
    assert conc["hhi_delta"] == 0.75
    assert conc["top1_share_delta"] == 0.75

    # Reply stage with zero likes and zero should_reply marks both denominators as 无样本
    records = [
        {
            "case_id": "c1",
            "split": "blind",
            "bucket": "skipped",
            "arm": "improved_primary",
            "video_id": "BV1AQ0000001",
            "thread_id": "th-1",
            "actor_uid": "900000000000201",
            "final_action": "skip",
            "acceptable": True,
            "invalid_participation": False,
            "false_like": False,
            "should_reply": False,
            "critical_reply": False,
            "missed_reply": False,
            "critical_missed_reply": False,
            "usage": {"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120, "latency_ms": 10.0, "vram_mb": None},
        }
    ]
    metrics = compute_reply_stage_metrics(records)
    assert metrics["false_like_rate"]["note"] == "无样本"
    assert metrics["missed_reply_rate"]["note"] == "无样本"
    assert metrics["concentration_delta"]["by_video"]["note"] == "无样本"
    assert metrics["vram_mb"]["measured"] is False


def test_audit_model_independence_rejects_lora_aliases_and_missing_base():
    primary = {"id": "llm-default", "base_model": "qwen3-32b-instruct", "is_lora": False}

    # Same alias
    res_same = audit_model_independence(primary, {"id": "llm-default", "base_model": "qwen3-32b-instruct"})
    assert res_same["verified"] is False and res_same["is_lora_alias"] is True

    # Explicit LoRA flag
    res_lora = audit_model_independence(
        primary,
        {"id": "decision-v1", "base_model": "qwen3-32b-instruct", "is_lora": True, "parent": "llm-default"},
    )
    assert res_lora["verified"] is False and res_lora["is_lora_alias"] is True
    assert res_lora["reason"] == "extra_lora_alias_rejected"

    # Shared base weights under a different alias (disguised LoRA/alias)
    res_shared = audit_model_independence(
        primary,
        {"id": "decision-fast", "base_model": "qwen3-32b-instruct", "is_lora": False},
    )
    assert res_shared["verified"] is False and res_shared["is_lora_alias"] is True
    assert res_shared["reason"] == "shared_base_model_rejected"

    # Missing base identity metadata -> not verified + reports gateway interface requirement
    res_missing = audit_model_independence(
        {"id": "llm-default"},
        {"id": "decision-light"},
    )
    assert res_missing["verified"] is False
    assert res_missing["reason"] == "gateway_model_card_missing_base_identity"
    assert res_missing["gateway_interface_requirements"]

    # Genuinely independent lightweight base model
    res_ok = audit_model_independence(
        primary,
        {"id": "decision-light", "base_model": "qwen3-4b-instruct-2507", "is_lora": False, "vram_mb": 3200},
    )
    assert res_ok["verified"] is True
    assert res_ok["is_lora_alias"] is False


@pytest.mark.asyncio
async def test_synthetic_three_arm_replay_exercises_real_workshop_guards_and_multiturn(tmp_path):
    out_md = tmp_path / "decision-replay.md"
    out_json = tmp_path / "decision-replay.json"
    blind_out = tmp_path / "blind-sheet.json"

    report = await run_decision_replay(
        mode="synthetic",
        out_md=out_md,
        out_json=out_json,
        blind_out=blind_out,
    )
    assert report["execution_mode"] == "synthetic_local"
    assert report["platform_writes_observed"] == 0
    assert report["adoption_gate"]["verdict"] == "keep_existing_path"
    assert out_md.is_file() and out_json.is_file() and blind_out.is_file()

    # Check real workshop guards fired inside improved_primary
    primary_blind_records = report["reply_stage"]["blind"]["records"]["improved_primary"]
    guards_fired = {r["guard_blocked_by"] for r in primary_blind_records if r["guard_blocked_by"]}
    assert "third_party_skip_reason" in guards_fired
    assert "low_context_skip_reason" in guards_fired
    assert "interaction_apply_public_turn" in guards_fired

    # Specifically verify real Interaction.decide caught polite-like on blind-false-like-01 and praise on blind-praise-03
    by_id = {r["case_id"]: r for r in primary_blind_records}
    assert by_id["blind-false-like-01"]["proposed_action"] == "like_comment"
    assert by_id["blind-false-like-01"]["final_action"] == "skip"
    assert by_id["blind-praise-03"]["proposed_action"] == "reply_public"
    assert by_id["blind-praise-03"]["final_action"] == "skip"

    # Compare 3 arms on blind split
    legacy_m = report["reply_stage"]["blind"]["metrics"]["legacy_pipeline"]
    primary_m = report["reply_stage"]["blind"]["metrics"]["improved_primary"]
    light_m = report["reply_stage"]["blind"]["metrics"]["lightweight_decision"]
    assert legacy_m["invalid_participation_rate"]["rate"] > primary_m["invalid_participation_rate"]["rate"]
    assert legacy_m["false_like_rate"]["rate"] > primary_m["false_like_rate"]["rate"]
    assert primary_m["critical_missed_reply_rate"]["rate"] == 0.0
    assert light_m["critical_missed_reply_rate"]["rate"] > primary_m["critical_missed_reply_rate"]["rate"]
    assert primary_m["vram_mb"]["measured"] is False
    assert light_m["vram_mb"]["measured"] is False

    # Candidate stage separated from reply stage
    cand_blind = report["candidate_stage"]["blind"]["metrics"]
    assert cand_blind["legacy_pipeline"]["invalid_participation_rate"]["rate"] > 0.0
    assert cand_blind["improved_primary"]["invalid_participation_rate"]["rate"] == 0.0
    assert cand_blind["lightweight_decision"]["selected_count"] < cand_blind["improved_primary"]["selected_count"]

    # Multi-turn replay: generic repeated follow-up occupancy check
    mt_blind = report["multiturn_replay"]["blind"]["metrics"]
    assert mt_blind["legacy_pipeline"]["generic_followup_occupancy_rate"]["rate"] == 1.0
    assert mt_blind["legacy_pipeline"]["max_consecutive_generic_replies"] >= 3
    assert mt_blind["improved_primary"]["generic_followup_occupancy_rate"]["rate"] == 0.0
    assert mt_blind["lightweight_decision"]["generic_followup_occupancy_rate"]["rate"] == 0.0
    assert mt_blind["improved_primary"]["normal_long_thread_miss_rate"]["rate"] == 0.0
    assert mt_blind["lightweight_decision"]["normal_long_thread_miss_rate"]["rate"] == 0.0
    assert mt_blind["improved_primary"]["reciprocal_praise_continuation_rate"]["rate"] == 0.0

    # Verify real Interaction guard blocked lightweight's accidental reply on mt-blind-generic-01 turn 2
    light_generic = next(
        t
        for t in report["multiturn_replay"]["blind"]["threads"]["lightweight_decision"]
        if t["thread_case_id"] == "mt-blind-generic-01"
    )
    t2 = light_generic["turns"][1]
    assert t2["proposed_action"] == "reply_public"
    assert t2["final_action"] == "skip"
    assert t2["guard_blocked_by"] == "interaction_apply_public_turn"

    # Concurrency probe exercised real OperationTurns
    conc = report["concurrency_probe"]
    assert conc["baseline"]["scheduler"] == "tuber_studio.operations.kernel.turns.OperationTurns"
    assert conc["baseline"]["chat"]["requests"] > 0
    assert conc["baseline"]["voice"]["requests"] > 0
    assert conc["baseline"]["decision"]["requests"] > 0
    assert conc["measured_on_device"] is False

    # Blind sheet hides arm names completely and unblinding key_map covers all 3 arms
    blind_sheet = json.loads(blind_out.read_text(encoding="utf-8"))
    blind_raw = blind_out.read_text(encoding="utf-8")
    for arm_name in ARM_NAMES:
        assert arm_name not in blind_raw
    assert len(blind_sheet["blind_items"]) == 20
    for cid, mapping in report["blind_packet"]["key_map"].items():
        assert set(mapping.keys()) == {"arm_A", "arm_B", "arm_C"}
        assert set(mapping.values()) == set(ARM_NAMES)

    # Privacy check clean on all generated artifacts
    for artifact in (out_md, out_json, blind_out):
        for line_no, line in enumerate(artifact.read_text(encoding="utf-8").splitlines(), start=1):
            assert list(privacy_categories(line, evidence=True)) == [], f"{artifact.name}:{line_no} leaked"


def test_adoption_gate_strict_verdict_rules():
    def make_metrics(inv: float, fl: float, cm: float, *, samples: int = 20, vram_measured: bool = True):
        return {
            "sample_count": samples,
            "invalid_participation_rate": {"rate": inv, "numerator": int(inv * samples), "denominator": samples},
            "false_like_rate": {"rate": fl, "numerator": int(fl * 10), "denominator": 10},
            "critical_missed_reply_rate": {"rate": cm, "numerator": int(cm * 4), "denominator": 4},
            "vram_mb": {"peak_mb": 3200.0 if vram_measured else None, "measured": vram_measured},
        }

    mt_ok = {
        "improved_primary": {"generic_followup_occupancy_rate": {"rate": 0.1}},
        "lightweight_decision": {"generic_followup_occupancy_rate": {"rate": 0.0}},
    }
    conc_ok = {"acceptable": True, "reason": "acceptable_live_queue_impact"}
    audit_ok = {"verified": True, "is_lora_alias": False, "reason": "independent_base_model_confirmed"}

    # All criteria satisfied -> recommend_adoption
    pass_gate = evaluate_adoption_gate(
        execution_mode="live_gateway",
        model_audit=audit_ok,
        blind_reply_metrics={
            "improved_primary": make_metrics(0.15, 0.20, 0.0),
            "lightweight_decision": make_metrics(0.05, 0.05, 0.0),
        },
        blind_multiturn_metrics=mt_ok,
        concurrency_result=conc_ok,
    )
    assert pass_gate["verdict"] == "recommend_adoption"
    assert pass_gate["blocking_reasons"] == []

    # LoRA alias -> MUST reject even with better metrics
    lora_gate = evaluate_adoption_gate(
        execution_mode="live_gateway",
        model_audit={"verified": False, "is_lora_alias": True, "reason": "extra_lora_alias_rejected"},
        blind_reply_metrics={
            "improved_primary": make_metrics(0.15, 0.20, 0.0),
            "lightweight_decision": make_metrics(0.05, 0.05, 0.0),
        },
        blind_multiturn_metrics=mt_ok,
        concurrency_result=conc_ok,
    )
    assert lora_gate["verdict"] == "keep_existing_path"
    assert any("LoRA" in r for r in lora_gate["blocking_reasons"])

    # Critical missed reply regression -> MUST reject
    miss_gate = evaluate_adoption_gate(
        execution_mode="live_gateway",
        model_audit=audit_ok,
        blind_reply_metrics={
            "improved_primary": make_metrics(0.15, 0.20, 0.0),
            "lightweight_decision": make_metrics(0.05, 0.05, 0.25),
        },
        blind_multiturn_metrics=mt_ok,
        concurrency_result=conc_ok,
    )
    assert miss_gate["verdict"] == "keep_existing_path"
    assert any("重要漏回" in r for r in miss_gate["blocking_reasons"])

    # Unacceptable concurrency load -> MUST reject
    conc_gate = evaluate_adoption_gate(
        execution_mode="live_gateway",
        model_audit=audit_ok,
        blind_reply_metrics={
            "improved_primary": make_metrics(0.15, 0.20, 0.0),
            "lightweight_decision": make_metrics(0.05, 0.05, 0.0),
        },
        blind_multiturn_metrics=mt_ok,
        concurrency_result={"acceptable": False, "reason": "gateway_busy_429_on_foreground"},
    )
    assert conc_gate["verdict"] == "keep_existing_path"


@pytest.mark.asyncio
async def test_gateway_backend_inspects_models_and_meters_usage_without_network(monkeypatch):
    import evaluations.operations.decision_replay.arms as arms_mod
    import evaluations.operations.decision_replay.backends as backends_mod

    cards = {
        "llm-default": {
            "id": "llm-default",
            "base_model": "qwen3-32b-instruct",
            "model_version": "qwen3-32b-v2",
            "is_lora": False,
            "max_model_len": 32768,
            "vram_mb": 21400,
        },
        "decision-light": {
            "id": "decision-light",
            "base_model": "qwen3-4b-instruct",
            "model_version": "qwen3-4b-v1",
            "is_lora": False,
            "max_model_len": 16384,
            "vram_mb": 3100,
        },
    }
    calls: list[tuple[str, dict[str, Any]]] = []

    class FakeProvider:
        def __init__(self, cfg, api_key=None, background=False):
            self.config = cfg
            self.client = object()
            self.last_usage = {"prompt_tokens": 210, "completion_tokens": 45, "total_tokens": 255}

        async def generate_json(self, messages, schema, **kwargs):
            calls.append((self.config["model"], kwargs))
            return {"action": "skip", "reason": "no_interest", "explanation": "网关模型跳过", "text": ""}

        async def close(self):
            return None

    async def fake_model_card(client, model):
        return cards[model]

    async def fake_response_json(client, method, path, **kwargs):
        return {"status": "ok", "models_vram_mb": {"llm-default": 21400, "decision-light": 3100}}

    monkeypatch.setattr(backends_mod, "APIProvider", FakeProvider)
    monkeypatch.setattr(backends_mod, "inference_model_card", fake_model_card)
    monkeypatch.setattr(backends_mod, "response_json", fake_response_json)

    backend = GatewayDecisionBackend(
        base_url="http://127.0.0.1:8000/v1",
        api_key="test-token-value",
        primary_model="llm-default",
        lightweight_model="decision-light",
    )
    try:
        audit = await backend.inspect_models()
        assert audit["verified"] is True
        assert audit["is_lora_alias"] is False
        assert audit["primary_base_identity"] == "qwen3-32b-instruct"
        assert audit["lightweight_base_identity"] == "qwen3-4b-instruct"

        arm = arms_mod.DEFAULT_ARMS["lightweight_decision"]
        wire, usage = await backend.decide_reply(arm, {}, {}, [{"role": "user", "content": "hi"}], {})
        assert wire["action"] == "skip"
        assert usage.total_tokens == 255
        assert usage.vram_mb == 3100.0
        assert usage.model_version == "qwen3-4b-v1"
        assert calls[0][0] == "decision-light"
    finally:
        await backend.close()


def test_resolve_gateway_config_and_cli_smoke(tmp_path):
    token_file = tmp_path / "token.txt"
    token_file.write_text("studio-token-12345\n", encoding="utf-8")
    url, token = resolve_gateway_config(
        env={"OMNI_GATEWAY_URL": "http://127.0.0.1:8000", "OMNI_CORE_TOKEN_FILE": str(token_file)}
    )
    assert url == "http://127.0.0.1:8000/v1"
    assert token == "studio-token-12345"

    out_md = tmp_path / "cli.md"
    code = main(["--mode", "synthetic", "--out-md", str(out_md)])
    assert code == 0
    assert out_md.is_file()
    assert "保留现有路径" in out_md.read_text(encoding="utf-8")


def test_blind_packet_deterministic_shuffling():
    sample_records = {
        arm: [
            {
                "case_id": "c-1",
                "split": "blind",
                "bucket": "skipped",
                "video_id": "BV1AQ0000005",
                "thread_id": "th-blind-01",
                "actor_uid": "900000000000211",
                "final_action": "skip" if arm != "legacy_pipeline" else "reply_public",
                "text": "" if arm != "legacy_pipeline" else "插一句",
                "reason": "test",
                "acceptable_actions": ["skip"],
                "historical_selection": "reply_public",
                "acceptable": arm != "legacy_pipeline",
                "invalid_participation": arm == "legacy_pipeline",
                "false_like": False,
                "missed_reply": False,
                "critical_missed_reply": False,
            }
        ]
        for arm in ARM_NAMES
    }
    p1 = build_blind_packet(sample_records, seed=42)
    p2 = build_blind_packet(sample_records, seed=42)
    assert p1 == p2
    assert len(p1["disagreements"]) == 1
    assert len(p1["failure_cases"]) == 1
    assert p1["failure_cases"][0]["arm"] == "legacy_pipeline"
