"""Tests for the offline Aqua unified-persona candidate diff and blind-review suite."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from evaluations.agent.aqua_persona_review import (
    CANDIDATE_DIFF,
    CANDIDATE_ID,
    DEFAULT_CASES_PATH,
    DEFAULT_CHARACTERS_PATH,
    IMMUTABLE_CARD_FIELDS,
    apply_candidate_diff,
    build_case_context,
    compile_persona_layers,
    describe_candidate_diff,
    export_blind_review_bundle,
    load_baseline_card,
    load_review_suite,
    main,
    mask_signature_markers,
    prepare_blind_comparison,
    validate_candidate_card,
)
from tools.check_release_privacy import categories as privacy_categories
from tuber_studio.core.models import CHARACTER_STANCE_MAX_CHARS, Character
from tuber_studio.persona.context.tree import (
    build_base_node,
    create_context_tree,
    fork_owner_chat_branch,
    render_openai_messages,
)
from tuber_studio.persona.runtime.compiler import PersonaPromptCompiler

_FLOAT_RE = re.compile(r"(?<![:\d])-?\d+\.\d+(?![:\d])")


def _approx_tokens(text: str) -> int:
    cjk = sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff")
    other = max(0, len(text) - cjk)
    return cjk + (other + 2) // 3


def test_review_cases_structure_dimensions_channels_and_privacy_clean() -> None:
    suite = load_review_suite(DEFAULT_CASES_PATH)
    assert suite["version"] == "aqua-persona-review-v1"
    assert suite["character_id"] == "whale"
    assert suite["evaluation_policy"]["method"] == "qualitative_blind_review_only"
    assert suite["evaluation_policy"]["no_word_frequency_verdict"] is True

    cases = suite["cases"]
    assert 8 <= len(cases) <= 12
    ids = [case["id"] for case in cases]
    assert len(set(ids)) == len(cases)

    dimensions = {case["dimension"] for case in cases}
    assert dimensions == {"perspective", "intimacy", "reference"}

    channels = {case["channel"] for case in cases}
    assert channels == {"top_level_comment", "comment_floor", "dm_session", "owner_chat"}

    raw_text = DEFAULT_CASES_PATH.read_text(encoding="utf-8")
    for line_no, line in enumerate(raw_text.splitlines(), start=1):
        assert list(privacy_categories(line, evidence=True)) == [], f"Privacy hit on line {line_no}"


def test_candidate_diff_preserves_immutable_metadata_and_passes_real_validation() -> None:
    before_bytes = DEFAULT_CHARACTERS_PATH.read_bytes()
    baseline = load_baseline_card(DEFAULT_CHARACTERS_PATH)
    baseline_snapshot = json.dumps(baseline, ensure_ascii=False, sort_keys=True)

    candidate = apply_candidate_diff(baseline)
    assert json.dumps(baseline, ensure_ascii=False, sort_keys=True) == baseline_snapshot
    assert DEFAULT_CHARACTERS_PATH.read_bytes() == before_bytes

    for field in IMMUTABLE_CARD_FIELDS:
        assert candidate[field] == baseline[field], f"Immutable field {field!r} changed"

    validated = validate_candidate_card(candidate, baseline)
    parsed = Character.model_validate(validated)
    assert parsed.id == "whale"
    assert parsed.name == "Aqua"
    assert parsed.sources == baseline["sources"]
    assert parsed.license_status == baseline["license_status"]

    # Rejects any diff attempting to touch immutable identity/provenance/licensing fields
    with pytest.raises(ValueError, match="immutable"):
        apply_candidate_diff(baseline, {"id": "aqua_v2"})
    with pytest.raises(ValueError, match="immutable"):
        apply_candidate_diff(baseline, {"sources": []})
    with pytest.raises(ValueError, match="immutable"):
        apply_candidate_diff(baseline, {"license_status": "mit"})

    # Reviewable diff captures prose changes and never touches immutable paths
    changes = describe_candidate_diff(baseline, validated)
    changed_paths = {item["path"] for item in changes}
    assert "self_description" in changed_paths
    assert "speaking_style" in changed_paths
    assert "core.stance" in changed_paths
    assert "style.catchphrases" in changed_paths
    assert "lore" in changed_paths
    assert changed_paths.isdisjoint(set(IMMUTABLE_CARD_FIELDS))


def test_candidate_persona_content_and_real_compiler_contract() -> None:
    baseline = load_baseline_card()
    candidate = validate_candidate_card(apply_candidate_diff(baseline), baseline)

    # Fits compiler Layer 0 limits without truncation and schema limits without overflow
    assert len(candidate["self_description"]) <= 110
    assert len(candidate["speaking_style"]) <= 95
    assert len(candidate["core"]["stance"]) <= CHARACTER_STANCE_MAX_CHARS
    assert candidate["style"]["catchphrases"] == []
    assert candidate["core"]["examples"] == []
    assert candidate["lore"] == []

    # Drops old RP tropes, personality ratios, fixed sentence length, catchphrases, and matrix-account identity
    candidate_prose = json.dumps(CANDIDATE_DIFF, ensure_ascii=False)
    for retired in ("5 分", "白饭", "摸鱼", "低功耗", "1-2 句", "本鱼", "本鲸", "套壳矩阵", "人工抽卡", "讨口子"):
        assert retired not in candidate_prose

    # Retains key user-requested identity, curiosity, aesthetic, addressing, and grounding stances
    for required in ("Aqua", "大鲸尾", "呆毛", "Jetson", "内八", "幼态性暗示", "伪测评", "卖惨", "大肥鱼", "号主"):
        assert required in candidate_prose

    compiler = PersonaPromptCompiler()
    layers = compile_persona_layers(candidate, scene_key="daily", tier="CLOSE", channel="owner_chat", compiler=compiler)
    baseline_layers = compile_persona_layers(
        baseline, scene_key="daily", tier="CLOSE", channel="owner_chat", compiler=compiler
    )

    assert _approx_tokens(layers["layer0"]) < 300
    assert not _FLOAT_RE.search(layers["layer0"])
    assert "大肥鱼" not in layers["layer0"]
    assert "大肥鱼" in layers["layer1"]
    assert "常用词：" not in layers["layer0"]
    assert layers["layer0"] != baseline_layers["layer0"]
    assert layers["layer1"] != baseline_layers["layer1"]


def test_all_cases_compile_through_real_context_tree_and_core_stays_character_agnostic() -> None:
    baseline = load_baseline_card()
    candidate = validate_candidate_card(apply_candidate_diff(baseline), baseline)
    suite = load_review_suite()

    for case in suite["cases"]:
        base_ctx = build_case_context(baseline, case)
        cand_ctx = build_case_context(candidate, case)

        assert base_ctx["channel"] == case["channel"] == cand_ctx["channel"]
        assert base_ctx["estimated_prompt_tokens"] > 0
        assert cand_ctx["estimated_prompt_tokens"] > 0
        assert base_ctx["openai_messages"][0]["role"] == "system"
        assert cand_ctx["openai_messages"][0]["role"] == "system"
        assert base_ctx["openai_messages"][0]["content"] != cand_ctx["openai_messages"][0]["content"]
        assert len(cand_ctx["responses_input"]) >= 2

        # Candidate emits zero keyword-reflex lore injections into Layer 2 directives
        cand_directives = [
            msg["content"]
            for msg in cand_ctx["openai_messages"]
            if isinstance(msg.get("content"), str) and "<runtime_directive>" in msg["content"]
        ]
        assert len(cand_directives) == 1
        assert "背景观点：" not in cand_directives[0]

        # Same prompt/scenario tail is presented to both arms
        assert base_ctx["openai_messages"][-1] == cand_ctx["openai_messages"][-1]

    # Confirm generic compiler / ContextTree core remains character-agnostic
    custom_oc = {
        "id": "xingli",
        "name": "星璃",
        "aliases": ["小星"],
        "self_description": "天文台值班员星璃，温和好奇，爱看星图与手账。",
        "speaking_style": "自然口语，平时用「我」，不端架子。",
        "core": {"identity": "天文台值班员星璃", "stance": "守住观测记录边界，不编造天象。"},
        "style": {"language": "zh", "min_chars": 1, "max_chars": 120, "catchphrases": [], "instructions": "自然口语"},
        "rules": [],
        "lore": [],
        "voice_profile": "neutral_reference",
    }
    base_node = build_base_node(custom_oc, channel="owner_chat", scene_mode="daily", tier="CLOSE")
    tree = create_context_tree(base_node)
    branch = fork_owner_chat_branch(tree, current_message="今晚云多不多？", tier="CLOSE")
    rendered = json.dumps(render_openai_messages(tree, branch.node_id), ensure_ascii=False)
    assert "星璃" in rendered
    for aqua_token in ("Aqua", "大肥鱼", "鲸尾", "Jetson"):
        assert aqua_token not in rendered


def test_isolated_blind_export_masking_and_cli_without_word_frequency_verdict(tmp_path: Path) -> None:
    before_bytes = DEFAULT_CHARACTERS_PATH.read_bytes()
    out_dir = tmp_path / "blind-export"

    summary = export_blind_review_bundle(out_dir, seed=20261221)
    assert DEFAULT_CHARACTERS_PATH.read_bytes() == before_bytes
    assert summary["files"] == [
        "blind_inputs.json",
        "blind_key.json",
        "blind_worksheet.md",
        "candidate_diff.json",
    ]
    assert summary["evaluation_policy"]["no_word_frequency_verdict"] is True

    blind_inputs = json.loads((out_dir / "blind_inputs.json").read_text(encoding="utf-8"))
    blind_key = json.loads((out_dir / "blind_key.json").read_text(encoding="utf-8"))
    diff_doc = json.loads((out_dir / "candidate_diff.json").read_text(encoding="utf-8"))
    worksheet = (out_dir / "blind_worksheet.md").read_text(encoding="utf-8")

    assert blind_key["candidate_id"] == CANDIDATE_ID
    assert blind_inputs["case_count"] == len(blind_key["mapping"])
    assert diff_doc["preserved_immutable_fields"]["id"] == "whale"
    assert "禁止以词频或字数定胜负" in worksheet

    # Blind inputs never expose variant arm names inside cases
    cases_text = json.dumps(blind_inputs["cases"], ensure_ascii=False)
    assert "baseline" not in cases_text
    assert "candidate" not in cases_text

    # Every case pairs exactly one baseline and one candidate across slot_a / slot_b
    for case in blind_inputs["cases"]:
        cid = case["id"]
        assert set(case["slots"].keys()) == {"slot_a", "slot_b"}
        assert set(blind_key["mapping"][cid].values()) == {"baseline", "candidate"}

    # Masking removes lexical tells while preserving addressing & stance structure
    raw = "叫我 Aqua 啦，本鱼才没摸鱼，这叫低功耗保鲜，白饭已经揭盖了还怕套壳矩阵？别叫大肥鱼！"
    masked = mask_signature_markers(raw)
    for tell in ("Aqua", "本鱼", "摸鱼", "低功耗", "白饭", "套壳矩阵"):
        assert tell not in masked
    assert "[角色名]" in masked
    assert "[自称]" in masked
    assert "[特征词]" in masked
    assert "大肥鱼" in masked

    # CLI end-to-end with --mask-responses produces privacy-clean qualitative comparison only
    fake_replies = {
        case["id"]: {
            "slot_a": f"本鱼觉得这事挺清楚，Aqua 看完不乱猜。",
            "slot_b": f"先看实测数据再说，没见源码不替人瞎猜。",
        }
        for case in blind_inputs["cases"]
    }
    replies_path = tmp_path / "raw_replies.json"
    replies_path.write_text(json.dumps(fake_replies, ensure_ascii=False), encoding="utf-8")

    cli_out = tmp_path / "cli-export"
    assert main(["--out-dir", str(cli_out), "--seed", "7", "--mask-responses", str(replies_path)]) == 0
    comparison = json.loads((cli_out / "blind_comparison.json").read_text(encoding="utf-8"))
    assert comparison["evaluation_policy"]["no_word_frequency_verdict"] is True
    assert all("winner" not in item and "score" not in item for item in comparison["cases"])
    assert all("本鱼" not in item["slot_a_masked"] and "Aqua" not in item["slot_a_masked"] for item in comparison["cases"])

    # Every exported file passes release privacy checks
    for artifact in (*out_dir.iterdir(), *cli_out.iterdir()):
        text = artifact.read_text(encoding="utf-8")
        assert str(tmp_path) not in text
        for line_no, line in enumerate(text.splitlines(), start=1):
            assert list(privacy_categories(line, evidence=True)) == [], f"{artifact.name}:{line_no} leaked privacy"

    # Direct helper check matches CLI output contract
    direct = prepare_blind_comparison(blind_inputs, fake_replies)
    assert len(direct["cases"]) == blind_inputs["case_count"]
    assert "盲评对照" in direct["markdown"]
