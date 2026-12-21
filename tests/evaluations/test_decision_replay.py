"""Tests for B-line decision replay, primary-only live gateway, proposal freeze/replay, and ablation."""

from __future__ import annotations

import copy
import json

import pytest

from evaluations.operations.decision_replay import (
    ARM_NAMES,
    DEFAULT_DATASET_PATH,
    PipelineFixtureBackend,
    audit_model_independence,
    build_blind_packet,
    build_operation_config,
    compute_reply_stage_metrics,
    concentration_delta,
    diff_replay_reports,
    evaluate_adoption_gate,
    load_and_validate_dataset,
    run_decision_replay,
    safe_rate,
)
from evaluations.operations.decision_replay.concurrency import _build_concurrency_profiles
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
            assert buckets[req] >= 2
        assert summary["reply_cases"][split]["historical_not_acceptable"] > 0
        assert summary["reply_cases"][split]["multi_acceptable"] > 0

    dev_threads = {c["thread_id"] for c in data["reply_cases"] if c["split"] == "dev"} | {
        t["thread_id"] for t in data["multiturn_threads"] if t["split"] == "dev"
    }
    blind_threads = {c["thread_id"] for c in data["reply_cases"] if c["split"] == "blind"} | {
        t["thread_id"] for t in data["multiturn_threads"] if t["split"] == "blind"
    }
    assert dev_threads.isdisjoint(blind_threads)

    raw = DEFAULT_DATASET_PATH.read_text(encoding="utf-8")
    for line_no, line in enumerate(raw.splitlines(), start=1):
        assert list(privacy_categories(line, evidence=True)) == [], f"Privacy violation at line {line_no}"


def test_dataset_validator_blocks_thread_leakage_and_privacy_leaks(tmp_path):
    data = load_and_validate_dataset(DEFAULT_DATASET_PATH)
    leaked = copy.deepcopy(data)
    blind_case = next(c for c in leaked["reply_cases"] if c["split"] == "blind")
    dev_case = next(c for c in leaked["reply_cases"] if c["split"] == "dev")
    blind_case["thread_id"] = dev_case["thread_id"]
    bad_path = tmp_path / "leaked-thread.json"
    bad_path.write_text(json.dumps(leaked, ensure_ascii=False), encoding="utf-8")
    with pytest.raises(ValueError, match="share threads"):
        load_and_validate_dataset(bad_path)

    with pytest.raises(ValueError, match="Privacy gate blocked"):
        check_text_privacy(f"gateway={TAILNET_FIXTURE}", label="synthetic-leak")


def test_zero_denominator_and_unmeasured_metrics():
    assert safe_rate(0, 0) == {"rate": None, "numerator": 0, "denominator": 0, "note": "无样本"}
    assert safe_rate(1, 4)["rate"] == 0.25

    empty_conc = concentration_delta(["v1", "v2"], [])
    assert empty_conc["hhi_delta"] is None and empty_conc["note"] == "无样本"

    conc = concentration_delta(["v1", "v2", "v3", "v4"], ["v1", "v1"])
    assert conc["hhi_delta"] == 0.75 and conc["top1_share_delta"] == 0.75

    records = [
        {
            "case_id": "c1",
            "split": "blind",
            "bucket": "skipped",
            "arm": "guarded_primary",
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
            "usage": {
                "prompt_tokens": None,
                "completion_tokens": None,
                "total_tokens": None,
                "latency_ms": None,
                "vram_mb": None,
                "measured": False,
            },
        }
    ]
    metrics = compute_reply_stage_metrics(records)
    assert metrics["false_like_rate"]["note"] == "无样本"
    assert metrics["missed_reply_rate"]["note"] == "无样本"
    assert metrics["tokens_per_100"]["measured"] is False and metrics["tokens_per_100"]["total_per_100"] is None
    assert metrics["latency_ms"]["measured"] is False and metrics["latency_ms"]["p50_ms"] is None
    assert metrics["vram_mb"]["measured"] is False and metrics["vram_mb"]["peak_mb"] is None


def test_audit_model_independence_handles_missing_and_rejects_lora_aliases():
    primary = {"id": "llm-default", "base_model": "qwen3-32b-instruct", "is_lora": False}

    # Missing lightweight model on gateway
    res_missing_light = audit_model_independence(primary, None, lightweight_alias="decision-light")
    assert res_missing_light["verified"] is False
    assert res_missing_light["lightweight_present"] is False
    assert res_missing_light["reason"] == "lightweight_model_unavailable_on_gateway"

    # Explicit LoRA alias rejected
    res_lora = audit_model_independence(
        primary,
        {"id": "decision-v1", "base_model": "qwen3-32b-instruct", "is_lora": True, "parent": "llm-default"},
    )
    assert res_lora["verified"] is False and res_lora["is_lora_alias"] is True

    # Shared base model rejected
    res_shared = audit_model_independence(
        primary,
        {"id": "decision-fast", "base_model": "qwen3-32b-instruct", "is_lora": False},
    )
    assert res_shared["verified"] is False and res_shared["is_lora_alias"] is True

    # Missing base identity metadata rejected
    res_no_base = audit_model_independence({"id": "llm-default"}, {"id": "decision-light"})
    assert res_no_base["verified"] is False and res_no_base["reason"] == "gateway_model_card_missing_base_identity"

    # Genuinely independent lightweight base model verified
    res_ok = audit_model_independence(
        primary,
        {"id": "decision-light", "base_model": "qwen3-4b-instruct", "is_lora": False},
    )
    assert res_ok["verified"] is True and res_ok["lightweight_present"] is True and res_ok["is_lora_alias"] is False


def test_operation_profile_and_concurrency_profiles_avoid_double_llm_prefix():
    op_cfg = build_operation_config("http://127.0.0.1:8000", "llm-default", enable_thinking=False)
    assert op_cfg["base_url"] == "http://127.0.0.1:8000/llm/v1"
    assert op_cfg["model"] == "llm-default"
    assert op_cfg["structured_output"] == "json_schema"
    assert op_cfg["enable_thinking"] is False

    chat_cfg, voice_cfg, dec_cfg = _build_concurrency_profiles(
        gateway_url="http://127.0.0.1:8000/v1",
        primary_model="llm-default",
        lightweight_model="decision-light",
        voice_model="omni-default",
    )
    assert chat_cfg["base_url"] == "http://127.0.0.1:8000/llm/v1"
    assert voice_cfg["base_url"] == "http://127.0.0.1:8000/v1"
    assert dec_cfg is not None and dec_cfg["base_url"] == "http://127.0.0.1:8000/llm/v1"
    assert "/llm/llm/" not in dec_cfg["base_url"]


@pytest.mark.asyncio
async def test_fixture_pipeline_mode_uses_uniform_proposals_real_guards_and_zero_fake_metrics(tmp_path):
    out_md = tmp_path / "fixture-report.md"
    out_json = tmp_path / "fixture-report.json"
    blind_out = tmp_path / "blind-sheet.json"

    report = await run_decision_replay(
        mode="fixture",
        out_md=out_md,
        out_json=out_json,
        blind_out=blind_out,
    )
    assert report["execution_mode"] == "fixture_pipeline"
    assert report["platform_writes_observed"] == 0
    assert report["active_arms"] == ["ablation_unguarded_primary", "guarded_primary"]
    assert report["missing_arms"] == ["lightweight_decision"]
    assert report["adoption_gate"]["verdict"] == "keep_existing_path"

    # Lightweight arm explicitly marked missing_model (never faked)
    blind_reply = report["reply_stage"]["blind"]["metrics"]
    assert blind_reply["lightweight_decision"]["status"] == "missing_model"

    # Zero fabricated tokens, latency, or VRAM in fixture mode
    for arm in ("ablation_unguarded_primary", "guarded_primary"):
        m = blind_reply[arm]
        assert m["tokens_per_100"]["measured"] is False
        assert m["tokens_per_100"]["total_per_100"] is None
        assert m["latency_ms"]["measured"] is False
        assert m["latency_ms"]["p50_ms"] is None
        assert m["vram_mb"]["measured"] is False
        assert m["vram_mb"]["peak_mb"] is None

    # Real workshop guards genuinely differentiate guarded_primary from ablation_unguarded_primary
    guarded_recs = report["reply_stage"]["blind"]["records"]["guarded_primary"]
    guards_fired = {r["guard_blocked_by"] for r in guarded_recs if r["guard_blocked_by"]}
    assert "third_party_skip_reason" in guards_fired
    assert "low_context_skip_reason" in guards_fired
    assert "interaction_apply_public_turn" in guards_fired

    # Blind sheet only exposes active arms and hides arm names
    blind_raw = blind_out.read_text(encoding="utf-8")
    for arm_name in ARM_NAMES:
        assert arm_name not in blind_raw
    assert report["blind_packet"]["active_arms"] == ["ablation_unguarded_primary", "guarded_primary"]
    assert report["blind_packet"]["skipped_arms"] == ["lightweight_decision"]

    # Report explicitly labels ablation and never claims legacy release or fake measurements
    md = out_md.read_text(encoding="utf-8")
    assert "ablation_unguarded_primary" in md
    assert "不代表真实历史老版本" in md
    assert "missing_model" in md

    # Privacy check clean
    for artifact in (out_md, out_json, blind_out):
        for line_no, line in enumerate(artifact.read_text(encoding="utf-8").splitlines(), start=1):
            assert list(privacy_categories(line, evidence=True)) == [], f"{artifact.name}:{line_no}"


@pytest.mark.asyncio
async def test_live_gateway_primary_only_marks_lightweight_missing_and_exports_replayable_proposals(
    tmp_path, monkeypatch
):
    import evaluations.operations.decision_replay.arms as arms_mod
    import evaluations.operations.decision_replay.backends as backends_mod

    # Gateway ONLY exposes llm-default (no lightweight model deployed yet)
    models_listing = {
        "data": [
            {
                "id": "llm-default",
                "base_model": "qwen3-32b-instruct",
                "model_version": "qwen3-32b-v2",
                "is_lora": False,
                "max_model_len": 32768,
            }
        ]
    }
    provider_calls: list[tuple[str, str]] = []

    class FakeProvider:
        def __init__(self, cfg, api_key=None, background=False):
            self.config = cfg
            self.client = object()
            self.last_usage = {"prompt_tokens": 180, "completion_tokens": 40, "total_tokens": 220}

        async def generate_json(self, messages, schema, **kwargs):
            provider_calls.append((self.config["base_url"], self.config["model"]))
            if schema.get("title") == "CandidateBatchPlan":
                props = schema["properties"]["choices"]["properties"]
                return {
                    "workers": 1,
                    "explanation": "主模型提案",
                    "choices": {
                        bvid: {"action": props[bvid]["properties"]["action"]["enum"][0], "priority": 1, "explanation": "提案"}
                        for bvid in props
                    },
                }
            if schema.get("title") == "PublicContributionReview":
                return {"supported": False, "reason": "主模型复核不放行"}
            return {
                "action": "reply_public",
                "reason": "light_interaction",
                "explanation": "主模型提案",
                "text": "这是一条主模型原始提案。",
                "interaction": {"novelty": False, "relevant": True},
            }

        async def close(self):
            return None

    async def fake_response_json(client, method, path, **kwargs):
        if path == "models":
            return models_listing
        return {"status": "ok"}

    monkeypatch.setattr(backends_mod, "APIProvider", FakeProvider)
    monkeypatch.setattr(backends_mod, "response_json", fake_response_json)

    proposals_path = tmp_path / "frozen-proposals.json"
    v1_json = tmp_path / "v1-smoke.json"
    v1_md = tmp_path / "v1-smoke.md"

    # Run smoke slice with lightweight requested but absent on gateway -> must NOT crash
    report_v1 = await run_decision_replay(
        mode="live_gateway",
        gateway_url="http://127.0.0.1:8000",
        api_key="test-token-value",
        primary_model="llm-default",
        lightweight_model="decision-light",
        splits="blind",
        max_batches=1,
        max_cases=6,
        max_threads=1,
        skip_concurrency=True,
        export_proposals=proposals_path,
        out_json=v1_json,
        out_md=v1_md,
    )
    assert report_v1["execution_mode"] == "live_gateway"
    assert report_v1["active_arms"] == ["ablation_unguarded_primary", "guarded_primary"]
    assert report_v1["missing_arms"] == ["lightweight_decision"]
    assert report_v1["model_independence_audit"]["lightweight_present"] is False
    assert report_v1["model_independence_audit"]["verified"] is False
    assert report_v1["adoption_gate"]["verdict"] == "keep_existing_path"
    assert any("未在网关就绪/缺失" in r for r in report_v1["adoption_gate"]["blocking_reasons"])
    assert report_v1["reply_stage"]["blind"]["metrics"]["lightweight_decision"]["status"] == "missing_model"
    assert report_v1["reply_stage"]["blind"]["metrics"]["guarded_primary"]["sample_count"] == 6
    assert all(url == "http://127.0.0.1:8000/llm/v1" and model == "llm-default" for url, model in provider_calls)
    assert proposals_path.is_file()

    # Cross-version replay #1: identical codebase reproduces exact guarded_primary actions with ZERO gateway calls
    calls_before = len(provider_calls)
    replay_same = await run_decision_replay(
        mode="replay_proposals",
        replay_proposals=proposals_path,
        splits="blind",
        max_batches=1,
        max_cases=6,
        max_threads=1,
        skip_concurrency=True,
        compare_report=v1_json,
    )
    assert len(provider_calls) == calls_before
    assert replay_same["version_diff"]["compared_cases"] == 6
    assert replay_same["version_diff"]["changed_count"] == 0

    # Cross-version replay #2: simulate another version where low_context_skip_reason is disabled -> exact diff caught
    monkeypatch.setattr(arms_mod, "low_context_skip_reason", lambda *a, **kw: None)
    replay_v2 = await run_decision_replay(
        mode="replay_proposals",
        replay_proposals=proposals_path,
        splits="blind",
        max_batches=1,
        max_cases=6,
        max_threads=1,
        skip_concurrency=True,
        compare_report=v1_json,
    )
    assert len(provider_calls) == calls_before
    diff = diff_replay_reports(report_v1, replay_v2, arm="guarded_primary", split="blind")
    assert diff["changed_count"] >= 1
    assert any(c["case_id"] == "blind-skipped-02" for c in diff["changes"])


def test_adoption_gate_strict_verdict_rules():
    def make_metrics(inv: float, fl: float, cm: float, *, samples: int = 20, vram_measured: bool = True):
        return {
            "status": "evaluated",
            "sample_count": samples,
            "invalid_participation_rate": {"rate": inv, "numerator": int(inv * samples), "denominator": samples},
            "false_like_rate": {"rate": fl, "numerator": int(fl * 10), "denominator": 10},
            "critical_missed_reply_rate": {"rate": cm, "numerator": int(cm * 4), "denominator": 4},
            "vram_mb": {"peak_mb": 3200.0 if vram_measured else None, "measured": vram_measured},
        }

    mt_ok = {
        "guarded_primary": {"status": "evaluated", "generic_followup_occupancy_rate": {"rate": 0.1}},
        "lightweight_decision": {"status": "evaluated", "generic_followup_occupancy_rate": {"rate": 0.0}},
    }
    conc_ok = {"acceptable": True, "reason": "acceptable_live_queue_impact"}
    audit_ok = {
        "verified": True,
        "lightweight_present": True,
        "is_lora_alias": False,
        "reason": "independent_base_model_confirmed",
    }

    # All live independent criteria met -> recommend_adoption
    pass_gate = evaluate_adoption_gate(
        execution_mode="live_gateway",
        model_audit=audit_ok,
        blind_reply_metrics={
            "guarded_primary": make_metrics(0.15, 0.20, 0.0),
            "lightweight_decision": make_metrics(0.05, 0.05, 0.0),
        },
        blind_multiturn_metrics=mt_ok,
        concurrency_result=conc_ok,
    )
    assert pass_gate["verdict"] == "recommend_adoption"

    # Missing lightweight -> MUST reject
    missing_gate = evaluate_adoption_gate(
        execution_mode="live_gateway",
        model_audit={"verified": False, "lightweight_present": False, "is_lora_alias": False, "reason": "lightweight_model_unavailable_on_gateway"},
        blind_reply_metrics={
            "guarded_primary": make_metrics(0.15, 0.20, 0.0),
            "lightweight_decision": {"status": "missing_model", "sample_count": 0},
        },
        blind_multiturn_metrics=mt_ok,
        concurrency_result=conc_ok,
    )
    assert missing_gate["verdict"] == "keep_existing_path"

    # LoRA alias -> MUST reject
    lora_gate = evaluate_adoption_gate(
        execution_mode="live_gateway",
        model_audit={"verified": False, "lightweight_present": True, "is_lora_alias": True, "reason": "extra_lora_alias_rejected"},
        blind_reply_metrics={
            "guarded_primary": make_metrics(0.15, 0.20, 0.0),
            "lightweight_decision": make_metrics(0.05, 0.05, 0.0),
        },
        blind_multiturn_metrics=mt_ok,
        concurrency_result=conc_ok,
    )
    assert lora_gate["verdict"] == "keep_existing_path"
    assert any("LoRA" in r for r in lora_gate["blocking_reasons"])


def test_resolve_gateway_config_cli_smoke_and_uniform_fixture(tmp_path):
    token_file = tmp_path / "token.txt"
    token_file.write_text("studio-token-12345\n", encoding="utf-8")
    url, token = resolve_gateway_config(
        env={"OMNI_GATEWAY_URL": "http://127.0.0.1:8000", "OMNI_CORE_TOKEN_FILE": str(token_file)}
    )
    assert url == "http://127.0.0.1:8000/v1"
    assert token == "studio-token-12345"

    out_md = tmp_path / "cli.md"
    code = main(
        [
            "--mode",
            "fixture",
            "--splits",
            "blind",
            "--max-cases",
            "3",
            "--max-batches",
            "1",
            "--max-threads",
            "1",
            "--skip-concurrency",
            "--out-md",
            str(out_md),
        ]
    )
    assert code == 0
    assert out_md.is_file()
    text = out_md.read_text(encoding="utf-8")
    assert "ablation_unguarded_primary" in text
    assert "保留现有路径" in text

    # PipelineFixtureBackend produces identical output regardless of arm
    backend = PipelineFixtureBackend()
    assert backend.available_arms({}) == ["ablation_unguarded_primary", "guarded_primary"]


def test_blind_packet_handles_two_active_arms():
    sample_records = {
        "ablation_unguarded_primary": [
            {
                "case_id": "c-1",
                "split": "blind",
                "bucket": "skipped",
                "video_id": "BV1AQ0000005",
                "thread_id": "th-blind-01",
                "actor_uid": "900000000000211",
                "final_action": "reply_public",
                "text": "插一句",
                "reason": "test",
                "acceptable_actions": ["skip"],
                "historical_selection": "reply_public",
                "acceptable": False,
                "invalid_participation": True,
                "false_like": False,
                "missed_reply": False,
                "critical_missed_reply": False,
            }
        ],
        "guarded_primary": [
            {
                "case_id": "c-1",
                "split": "blind",
                "bucket": "skipped",
                "video_id": "BV1AQ0000005",
                "thread_id": "th-blind-01",
                "actor_uid": "900000000000211",
                "final_action": "skip",
                "text": "",
                "reason": "guard",
                "acceptable_actions": ["skip"],
                "historical_selection": "reply_public",
                "acceptable": True,
                "invalid_participation": False,
                "false_like": False,
                "missed_reply": False,
                "critical_missed_reply": False,
            }
        ],
        "lightweight_decision": [],
    }
    pkt = build_blind_packet(sample_records, seed=42)
    assert pkt["active_arms"] == ["ablation_unguarded_primary", "guarded_primary"]
    assert pkt["skipped_arms"] == ["lightweight_decision"]
    assert set(pkt["key_map"]["c-1"].keys()) == {"arm_A", "arm_B"}
    assert len(pkt["disagreements"]) == 1
