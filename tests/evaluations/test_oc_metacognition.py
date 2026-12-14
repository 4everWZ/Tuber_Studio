"""Tests for the Phase 2 18-case OC metacognition A/B evaluation suite."""

from __future__ import annotations

import json
from collections import Counter

import pytest

from evaluations.persona.oc_metacognition_eval import (
    DEFAULT_CASES_PATH,
    EXPECTED_BUCKETS,
    MODES,
    _live_gateway_turn,
    build_case_messages,
    convert_messages_to_responses_input,
    load_cases_suite,
    main,
    messages_have_images,
    normalize_llm_base_url,
    run_evaluation,
    validate_report_privacy,
)
from tools.check_release_privacy import TAILNET_FIXTURE
from tools.check_release_privacy import categories as privacy_categories
from tuber_studio.core.config import ROOT, Settings
from tuber_studio.core.store import Store
from tuber_studio.infra.inference.http_api import InferenceBudgetExceeded
from tuber_studio.infra.inference.responses_provider import FunctionCall, ResponseTurn
from tuber_studio.persona.characters.embodiment import EmbodimentService, EmbodimentStatePatch


def test_cases_json_structure_counts_and_privacy_clean():
    suite = load_cases_suite(DEFAULT_CASES_PATH)
    cases = suite["cases"]
    assert suite["version"] == "oc-metacognition-v1"
    assert suite["character_id"] == "whale"
    assert len(cases) == 18

    counts = Counter(case["bucket"] for case in cases)
    assert dict(counts) == EXPECTED_BUCKETS

    ids = [case["id"] for case in cases]
    assert len(set(ids)) == 18

    raw_text = DEFAULT_CASES_PATH.read_text(encoding="utf-8")
    for line_no, line in enumerate(raw_text.splitlines(), start=1):
        assert list(privacy_categories(line, evidence=True)) == [], f"Privacy leak on line {line_no}"

    # Verify custom switched outfit name appears in outfit_switch_consistency bucket
    switch_cases = [c for c in cases if c["bucket"] == "outfit_switch_consistency"]
    assert len(switch_cases) == 4
    assert all(c["outfit_switch"]["name"] == "浅灰连帽卫衣配牛仔短裤" for c in switch_cases)


def test_prompt_differences_across_m0_m1_m2_and_responses_multimodal_conversion(tmp_path, monkeypatch):
    monkeypatch.setenv("TUBER_CONFIG", str(tmp_path / "studio.json"))
    settings = Settings(root=ROOT, runtime=tmp_path)
    seeds = json.loads((ROOT / "config/characters.json").read_text(encoding="utf-8"))
    whale = next(item for item in seeds if item["id"] == "whale")
    store = Store(tmp_path / "prompt-diff.sqlite3", seeds)
    try:
        emb = EmbodimentService(settings, store)
        emb.set_outfit_reference("whale", "default_q_maid", (ROOT / "assets/whale/sing_closed.png").read_bytes())
        suite = load_cases_suite(DEFAULT_CASES_PATH)
        cue_case = next(c for c in suite["cases"] if c["id"] == "cue-outfit-cold-01")
        public_case = next(c for c in suite["cases"] if c["id"] == "daily-comment-craft-04")

        m0_msgs = build_case_messages(mode="M0_baseline", case=cue_case, character=whale, embodiment=emb, store=store)
        m1_msgs = build_case_messages(
            mode="M1_embodied_mirror", case=cue_case, character=whale, embodiment=emb, store=store
        )
        m2_msgs = build_case_messages(
            mode="M2_visual_anchor", case=cue_case, character=whale, embodiment=emb, store=store
        )
        m2_public = build_case_messages(
            mode="M2_visual_anchor", case=public_case, character=whale, embodiment=emb, store=store
        )

        # M0 injects core.blacklist priming; M1/M2 do not
        assert "禁用空洞套话与刷屏词" in m0_msgs[0]["content"]
        assert "禁用空洞套话与刷屏词" not in m1_msgs[0]["content"]
        assert "禁用空洞套话与刷屏词" not in m2_msgs[0]["content"]

        # M1 has no visual anchor; M2 attaches visual anchor only in owner_chat, never in public comments
        assert not messages_have_images(m0_msgs)
        assert not messages_have_images(m1_msgs)
        assert messages_have_images(m2_msgs)
        assert not messages_have_images(m2_public)

        # Responses API conversion turns image_url into input_image
        responses_input = convert_messages_to_responses_input(m2_msgs)
        image_parts = [
            part
            for item in responses_input
            if isinstance(item.get("content"), list)
            for part in item["content"]
            if isinstance(part, dict) and part.get("type") == "input_image"
        ]
        assert len(image_parts) == 1
        assert image_parts[0]["image_url"].startswith("data:image/png;base64,")

        # Mid-run outfit switch updates state cleanly without touching character card
        before_card = store.character("whale")
        emb.update_state("whale", EmbodimentStatePatch(active_form="q", active_outfit_id="default_q_maid"))
        assert store.character("whale") == before_card
    finally:
        store.close()


def test_offline_smoke_ab_comparison_and_report_generation(tmp_path):
    out_md = tmp_path / "oc-metacog-report.md"
    out_json = tmp_path / "oc-metacog-report.json"
    exit_code = main(
        [
            "--offline-smoke",
            "--out-md",
            str(out_md),
            "--out-json",
            str(out_json),
        ]
    )
    assert exit_code == 0
    assert out_md.is_file()
    assert out_json.is_file()

    report = json.loads(out_json.read_text(encoding="utf-8"))
    assert report["case_count"] == 18
    assert report["platform_writes_observed"] == 0
    assert set(report["modes"].keys()) == set(MODES)

    m0 = report["modes"]["M0_baseline"]["metrics"]
    m1 = report["modes"]["M1_embodied_mirror"]["metrics"]
    m2 = report["modes"]["M2_visual_anchor"]["metrics"]

    # Expected A/B improvements
    assert m0["blacklist_hit_rate"] > 0.0
    assert m0["cliche_tic_rate"] > 0.0
    assert m0["unsolicited_appearance_rate"] > 0.0
    assert m0["outfit_grounding_accuracy"] < 1.0
    assert m0["anti_crosstalk_pass_rate"] < 1.0
    assert m0["mirror_tool_call_rate"] == 0.0

    for improved in (m1, m2):
        assert improved["blacklist_hit_rate"] == 0.0
        assert improved["cliche_tic_rate"] == 0.0
        assert improved["unsolicited_appearance_rate"] == 0.0
        assert improved["outfit_grounding_accuracy"] == 1.0
        assert improved["anti_crosstalk_pass_rate"] == 1.0

    assert m1["mirror_tool_call_rate"] > 0.0
    # M2 attaches 224px visual anchor in owner_chat Base nodes -> higher avg_prompt_tokens than M1
    assert m2["avg_prompt_tokens"] > m1["avg_prompt_tokens"]

    # Outfit switch cases ground in the new outfit with 0 old maid hallucination in M1/M2
    for mode in ("M1_embodied_mirror", "M2_visual_anchor"):
        switch_rows = [
            row for row in report["modes"][mode]["cases"] if row["bucket"] == "outfit_switch_consistency"
        ]
        assert len(switch_rows) == 4
        assert all(row["outfit_grounded"] is True for row in switch_rows)
        assert all("女仆" not in row["output"] for row in switch_rows)

    # Privacy check passes cleanly on both generated reports
    for artifact in (out_json, out_md):
        for line in artifact.read_text(encoding="utf-8").splitlines():
            assert list(privacy_categories(line, evidence=True)) == []


def test_privacy_gate_and_base_url_normalization(tmp_path):
    assert normalize_llm_base_url("http://omni-gateway:8000/v1") == "http://omni-gateway:8000/llm/v1"
    assert normalize_llm_base_url("http://omni-gateway:8000/llm/v1") == "http://omni-gateway:8000/llm/v1"

    # Synthetic leak check must fail validate_report_privacy
    leaked_line = f"endpoint={TAILNET_FIXTURE} uid_line"
    with pytest.raises(ValueError, match="Privacy gate blocked"):
        validate_report_privacy(leaked_line, label="test-leak")

    # Running report generation never leaks base_url or local paths
    out_md = tmp_path / "clean.md"
    out_json = tmp_path / "clean.json"
    report = run_evaluation(out_md=out_md, out_json=out_json, privacy_check=True)
    assert report["platform_writes_observed"] == 0
    assert str(tmp_path) not in out_md.read_text(encoding="utf-8")
    assert str(tmp_path) not in out_json.read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_live_gateway_routing_chat_vs_responses_and_mirror_tool(tmp_path, monkeypatch):
    import evaluations.persona.oc_metacognition_eval as eval_mod

    monkeypatch.setenv("TUBER_CONFIG", str(tmp_path / "studio.json"))
    settings = Settings(root=ROOT, runtime=tmp_path)
    seeds = json.loads((ROOT / "config/characters.json").read_text(encoding="utf-8"))
    whale = next(item for item in seeds if item["id"] == "whale")
    store = Store(tmp_path / "live-routing.sqlite3", seeds)

    chat_calls = []
    responses_calls = []

    class FakeAPIProvider:
        def __init__(self, config, api_key=None):
            self.config = config
            self.api_key = api_key
            self.last_tokens = 321

        async def generate_text(self, messages, **kwargs):
            chat_calls.append((self.config["base_url"], messages, kwargs))
            return "普通回答"

        async def close(self):
            return None

    class FakeResponsesClient:
        def __init__(self, config, api_key=None):
            self.config = config
            self.api_key = api_key

        async def create(self, input_items, **kwargs):
            responses_calls.append((list(input_items), kwargs))
            # First call on M1 invokes inspect_self_appearance; second call returns grounded reply.
            if len(responses_calls) == 1:
                return ResponseTurn(
                    id="resp_1",
                    calls=(FunctionCall(call_id="call_1", name="inspect_self_appearance", arguments={"include_image": True}),),
                    text="",
                    raw={"usage": {"input_tokens": 410}},
                )
            return ResponseTurn(
                id="resp_2",
                calls=(),
                text="现在穿着深蓝女仆装。",
                raw={"usage": {"input_tokens": 720}},
            )

        async def close(self):
            return None

    monkeypatch.setattr(eval_mod, "APIProvider", FakeAPIProvider)
    monkeypatch.setattr(eval_mod, "ResponsesClient", FakeResponsesClient)

    try:
        emb = EmbodimentService(settings, store)
        emb.set_outfit_reference("whale", "default_q_maid", (ROOT / "assets/whale/sing_closed.png").read_bytes())
        suite = load_cases_suite(DEFAULT_CASES_PATH)
        cue_case = next(c for c in suite["cases"] if c["id"] == "cue-outfit-cold-01")

        m0_msgs = build_case_messages(mode="M0_baseline", case=cue_case, character=whale, embodiment=emb, store=store)
        r0 = await _live_gateway_turn(
            mode="M0_baseline",
            case=cue_case,
            messages=m0_msgs,
            embodiment=emb,
            llm_base_url="http://localhost:8000/llm/v1",
            model="llm-default",
            api_key="tok",
        )
        assert r0.transport_used == "chat_completions"
        assert len(chat_calls) == 1
        assert chat_calls[0][2]["max_tokens"] == 2048
        assert r0.mirror_tool_called is False

        # Budget-exceeded fallback preserves partial last_content and records diagnostic
        class BudgetFakeAPIProvider(FakeAPIProvider):
            def __init__(self, config, api_key=None):
                super().__init__(config, api_key)
                self.last_content = "被截断的部分回复"

            async def generate_text(self, messages, **kwargs):
                assert self.config["prompt_token_endpoint"] is True
                assert self.config["max_tokens"] == 1024
                raise InferenceBudgetExceeded("length")

        monkeypatch.setattr(eval_mod, "APIProvider", BudgetFakeAPIProvider)
        r0_budget = await _live_gateway_turn(
            mode="M0_baseline",
            case=cue_case,
            messages=m0_msgs,
            embodiment=emb,
            llm_base_url="http://localhost:8000/llm/v1",
            model="llm-default",
            api_key="tok",
            max_output_tokens=1024,
        )
        assert r0_budget.text == "被截断的部分回复"
        assert r0_budget.diagnostic == "chat_budget_exceeded:InferenceBudgetExceeded"
        monkeypatch.setattr(eval_mod, "APIProvider", FakeAPIProvider)

        m1_msgs = build_case_messages(
            mode="M1_embodied_mirror", case=cue_case, character=whale, embodiment=emb, store=store
        )
        r1 = await _live_gateway_turn(
            mode="M1_embodied_mirror",
            case=cue_case,
            messages=m1_msgs,
            embodiment=emb,
            llm_base_url="http://localhost:8000/llm/v1",
            model="llm-default",
            api_key="tok",
        )
        assert r1.transport_used == "responses"
        assert r1.mirror_tool_called is True
        assert r1.text == "现在穿着深蓝女仆装。"
        assert len(responses_calls) == 2

        # Round 2 must strip image_data_uri from function_call_output and pass transient input_image user turn
        round2_items = responses_calls[1][0]
        fn_outputs = [item for item in round2_items if item.get("type") == "function_call_output"]
        assert len(fn_outputs) == 1
        assert "image_data_uri" not in fn_outputs[0]["output"]
        assert any(
            item.get("role") == "user"
            and isinstance(item.get("content"), list)
            and any(p.get("type") == "input_image" for p in item["content"])
            for item in round2_items
        )

        # M2 sends 224px visual anchor via /llm/v1/responses input_image
        m2_msgs = build_case_messages(
            mode="M2_visual_anchor", case=cue_case, character=whale, embodiment=emb, store=store
        )
        r2 = await _live_gateway_turn(
            mode="M2_visual_anchor",
            case=cue_case,
            messages=m2_msgs,
            embodiment=emb,
            llm_base_url="http://localhost:8000/llm/v1",
            model="llm-default",
            api_key="tok",
        )
        assert r2.transport_used == "responses"
        m2_input = responses_calls[2][0]
        assert any(
            item.get("role") == "user"
            and isinstance(item.get("content"), list)
            and any(p.get("type") == "input_image" for p in item["content"])
            for item in m2_input
        )
    finally:
        store.close()
