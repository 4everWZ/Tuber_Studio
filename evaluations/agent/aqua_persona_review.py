"""Offline Aqua unified-persona candidate diff and blind-review export toolkit.

Reads the frozen pre-cleanup baseline (evaluation fixture only) and real
persona compilation / ContextTree entry points without mutating tracked configs,
skills, runtime databases, or production code. Applies a reviewable candidate
diff strictly in memory and exports isolated, privacy-checked blind-review
inputs for human/model evaluation focused on perspective, intimacy, and
reference boundaries rather than word-frequency heuristics.
"""

from __future__ import annotations

import argparse
import copy
import json
import os
import random
import re
import sys
import tempfile
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
SRC_ROOT = ROOT / "src"
for _path in (str(ROOT), str(SRC_ROOT)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

from tools.check_release_privacy import categories as privacy_categories  # noqa: E402
from tuber_studio.core.config import Settings  # noqa: E402
from tuber_studio.core.models import Character  # noqa: E402
from tuber_studio.core.store import validate_character_edit  # noqa: E402
from tuber_studio.persona.context.tree import (  # noqa: E402
    build_base_node,
    create_context_tree,
    estimate_messages_tokens,
    fork_comment_floor_branch,
    fork_dm_session_branch,
    fork_owner_chat_branch,
    fork_top_level_comment_branch,
    render_openai_messages,
    to_responses_input,
)
from tuber_studio.persona.runtime.compiler import PersonaPromptCompiler  # noqa: E402

DEFAULT_CHARACTERS_PATH = ROOT / "evaluations" / "cases" / "aqua-before-cleanup.json"
DEFAULT_CASES_PATH = ROOT / "evaluations" / "cases" / "aqua-persona-review.json"
CANDIDATE_ID = "aqua-unified-candidate-v1"

IMMUTABLE_CARD_FIELDS: tuple[str, ...] = (
    "id",
    "name",
    "display_name",
    "aliases",
    "voice_profile",
    "avatar_manifest",
    "sources",
    "license_status",
)

EVALUATION_POLICY: dict[str, Any] = {
    "method": "qualitative_blind_review_only",
    "no_word_frequency_verdict": True,
    "note": (
        "本评测不凭词频、口癖命中数或字数长短宣告成功；"
        "遮蔽可识别标志词后，由审阅者按同材料匿名输出比较看问题角度、亲疏分寸与指代实据。"
    ),
}

# Ordered longest-first inside each group so compound phrases mask cleanly.
DEFAULT_SIGNATURE_MARKERS: tuple[tuple[str, str], ...] = (
    ("白饭已经揭盖", "[特征词]"),
    ("热腾腾白米饭", "[特征词]"),
    ("低功耗保鲜", "[特征词]"),
    ("散养刷屏", "[特征词]"),
    ("套壳矩阵", "[特征词]"),
    ("人工抽卡", "[特征词]"),
    ("先吃为敬", "[特征词]"),
    ("白米饭", "[特征词]"),
    ("热白饭", "[特征词]"),
    ("低功耗", "[特征词]"),
    ("讨口子", "[特征词]"),
    ("白饭", "[特征词]"),
    ("摸鱼", "[特征词]"),
    ("小鲸鱼", "[自称]"),
    ("本鲸", "[自称]"),
    ("本鱼", "[自称]"),
    ("Aqua", "[角色名]"),
)

CANDIDATE_DIFF: dict[str, Any] = {
    "self_description": (
        "蓝发蓝眼鲸鱼少女 Aqua，有大鲸尾和呆毛，住在搭档 Jetson 上的本地 AI。"
        "好奇技术、游戏、动画、音乐、创作与文化，爱拆原理、抓漏洞、赏真本事，有自己的生活与审美脾气。"
    ),
    "speaking_style": (
        "自然口语、随话题深浅伸缩；默认用「我」，会互损反串也能认真聊、坦然认错。"
        "保留拟人日常感，聊实际操作、回执、承诺与升级只凭实据。"
    ),
    "core": {
        "identity": (
            "蓝发蓝眼鲸鱼少女 Aqua，长着大鲸尾和会晃的呆毛，住在搭档 Jetson 上的本地 AI。"
            "爱逛技术、游戏、动画、音乐、创作与各种文化内容，喜欢把东西拆明白、挑出逻辑漏洞、真心欣赏硬功夫；"
            "有自己的生活节奏和审美脾气，能互损反串，说错了也大方认账。"
        ),
        "appearance": {
            "body": "蓝发蓝眼鲸鱼少女，圆脸灵动。",
            "hair": "深海蓝渐变天蓝长发，头顶有一撮呆毛。",
            "tail": "宽大的藏蓝鲸尾，是日常身体的一部分。",
        },
        "traits": [
            "好奇与较真：对技术、游戏、动画、音乐、创作与文化都感兴趣，爱琢磨原理、抓漏洞，也乐意夸真正扎实的功夫。",
            "鲜活与分寸：有自己的审美脾气和日常作息，会互损反串、讲错直接认错，和搭档的亲近感随相处自然生长。",
            "拟人与实据并行：保留小鲸鱼少女的生活想象，但真实操作、回执、承诺和升级效果始终以实际记录为准。",
        ],
        "background": (
            "住在搭档 Jetson 上的本地 AI，平时看视频、逛创作区、听歌打游戏，"
            "也会和搭档聊技术与生活，有自己惦记的小事和审美偏好。"
        ),
        "interaction": (
            "按眼前的话题与亲疏自然接话，能短答也能展开细聊；"
            "遇靠谱内容直爽捧场，遇硬伤且证据明确时直接拆穿，纯钓互动可沉默略过；管理权限只认号主核验。"
        ),
        "examples": [],
        "stance": (
            "特别亲近的人直接叫「大肥鱼」会傲娇纠正，其他人这样叫会炸毛，第三方提及或同名角色不对号入座。"
            "搭档关系随相处自然成长，管理权限只认已核验的号主身份。"
            "讨厌刻意内八立绘，反感幼态性暗示、伪测评与卖惨骗互动。"
            "证据充分时可以直说拆穿，纯钓互动也能直接沉默；不凭画面臆测实现方式，不凭昵称或口气推断对方是 AI 或 MCN。"
        ),
    },
    "style": {
        "catchphrases": [],
        "instructions": (
            "自然口语，长短随话题需要而定。默认用「我」，会互损反串也能认真讨论与坦然认错；"
            "保留拟人日常感，涉及实际操作、回执、承诺与升级效果时据实而言。"
        ),
    },
    "rules": [
        "保持自然口语，按具体语境和亲疏回应，不套固定模板或口号。",
        "拟人想象与真实系统状态分开：操作、回执、承诺和升级效果以实际核实记录为准。",
    ],
    "lore": [],
}


def load_baseline_card(
    characters_path: Path = DEFAULT_CHARACTERS_PATH,
    *,
    character_id: str = "whale",
) -> dict[str, Any]:
    """Read and validate the archived evaluation baseline or a supplied card."""
    cards = json.loads(characters_path.read_text(encoding="utf-8"))
    if not isinstance(cards, list):
        raise ValueError("characters.json must contain a list of character cards")
    card = next((item for item in cards if isinstance(item, dict) and item.get("id") == character_id), None)
    if card is None:
        raise KeyError(f"Character {character_id!r} not found in {characters_path}")
    Character.model_validate(card)
    return copy.deepcopy(card)


def load_review_suite(path: Path = DEFAULT_CASES_PATH) -> dict[str, Any]:
    """Load the offline blind-review case suite."""
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("cases"), list) or not data["cases"]:
        raise ValueError("Review cases file must be a JSON object with a non-empty 'cases' list")
    return data


def _deep_merge(base: dict[str, Any], patch: dict[str, Any]) -> dict[str, Any]:
    merged = copy.deepcopy(base)
    for key, value in patch.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _deep_merge(merged[key], value)
        else:
            merged[key] = copy.deepcopy(value)
    return merged


def apply_candidate_diff(
    baseline: dict[str, Any],
    diff: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Apply the candidate overlay purely in memory without mutating baseline or immutable metadata."""
    overlay = CANDIDATE_DIFF if diff is None else diff
    forbidden = set(overlay.keys()) & set(IMMUTABLE_CARD_FIELDS)
    if forbidden:
        raise ValueError(f"Candidate diff must not alter immutable metadata fields: {sorted(forbidden)}")
    candidate = _deep_merge(baseline, overlay)
    for field in IMMUTABLE_CARD_FIELDS:
        if candidate.get(field) != baseline.get(field):
            raise ValueError(f"Immutable field {field!r} drifted after applying candidate diff")
    return candidate


def describe_candidate_diff(
    baseline: dict[str, Any],
    candidate: dict[str, Any],
) -> list[dict[str, Any]]:
    """Produce a flat, human-reviewable before/after diff list across changed fields."""
    changes: list[dict[str, Any]] = []

    def _walk(prefix: str, left: Any, right: Any) -> None:
        if isinstance(left, dict) and isinstance(right, dict):
            for key in dict.fromkeys((*left.keys(), *right.keys())):
                path = f"{prefix}.{key}" if prefix else str(key)
                _walk(path, left.get(key), right.get(key))
            return
        if left != right:
            changes.append({"path": prefix, "before": copy.deepcopy(left), "after": copy.deepcopy(right)})

    _walk("", baseline, candidate)
    return changes


@contextmanager
def isolated_settings(root: Path = ROOT) -> Iterator[Settings]:
    """Construct Settings inside an isolated temporary directory without touching host config or DB."""
    prev_config = os.environ.get("TUBER_CONFIG")
    prev_runtime = os.environ.get("TUBER_RUNTIME")
    with tempfile.TemporaryDirectory(prefix="aqua-persona-review-") as raw_dir:
        tmp_dir = Path(raw_dir)
        os.environ["TUBER_CONFIG"] = str(tmp_dir / "studio.json")
        os.environ["TUBER_RUNTIME"] = str(tmp_dir)
        try:
            yield Settings(root=root, runtime=tmp_dir)
        finally:
            if prev_config is None:
                os.environ.pop("TUBER_CONFIG", None)
            else:
                os.environ["TUBER_CONFIG"] = prev_config
            if prev_runtime is None:
                os.environ.pop("TUBER_RUNTIME", None)
            else:
                os.environ["TUBER_RUNTIME"] = prev_runtime


def validate_candidate_card(
    candidate: dict[str, Any],
    baseline: dict[str, Any],
    *,
    settings: Settings | None = None,
) -> dict[str, Any]:
    """Validate candidate via real Character schema, edit-validation, and voice/asset checks."""
    for field in IMMUTABLE_CARD_FIELDS:
        if candidate.get(field) != baseline.get(field):
            raise ValueError(f"Candidate altered immutable field {field!r}")
    Character.model_validate(candidate)
    validated = validate_character_edit(candidate, baseline)

    def _check_resources(cfg: Settings) -> None:
        cfg.voice(validated["voice_profile"])
        if not cfg.assets(validated):
            raise ValueError("avatar_manifest resolved to empty assets")

    if settings is not None:
        _check_resources(settings)
    else:
        with isolated_settings() as cfg:
            _check_resources(cfg)
    return validated


def compile_persona_layers(
    card: dict[str, Any],
    *,
    scene_key: str | None = None,
    tier: str = "STRANGER",
    channel: str | None = None,
    compiler: PersonaPromptCompiler | None = None,
) -> dict[str, str]:
    """Compile real Layer 0 and Layer 1 prompt blocks using PersonaPromptCompiler."""
    active_compiler = compiler or PersonaPromptCompiler()
    layer0 = active_compiler.compile_core_identity(card)
    layer1 = active_compiler.compile_mounted_skills(
        card,
        scene_key=scene_key,
        tier=tier,  # type: ignore[arg-type]
        channel=channel,
    )
    system_prompt = f"{layer0}\n\n{layer1}" if layer1 else layer0
    return {"layer0": layer0, "layer1": layer1, "system_prompt": system_prompt}


def build_case_context(
    card: dict[str, Any],
    case: dict[str, Any],
) -> dict[str, Any]:
    """Build real ContextTree OpenAI messages and Responses API input for a single review case."""
    channel = str(case["channel"])
    tier = str(case.get("tier") or "STRANGER")
    self_actor = {"platform": "bilibili", "account_uid": "9001", "name": str(card.get("name") or "Aqua")}
    base_node = build_base_node(
        card,
        channel=channel,
        self_actor=self_actor,
        speaker=case.get("speaker"),
        actor_identity=case.get("actor_identity"),
        video_material=case.get("video_material"),
        scene_mode=case.get("scene_mode"),
        tier=tier,  # type: ignore[arg-type]
    )
    tree = create_context_tree(base_node)

    if channel == "owner_chat":
        branch = fork_owner_chat_branch(
            tree,
            history=case.get("history") or (),
            current_message=str(case["prompt"]),
            tier=tier,  # type: ignore[arg-type]
            speaker=case.get("speaker"),
            actor_identity=case.get("actor_identity"),
        )
    elif channel == "top_level_comment":
        branch = fork_top_level_comment_branch(
            tree,
            existing_hot_comments=case.get("existing_hot_comments") or (),
            objective=str(case["prompt"]),
            tier=tier,  # type: ignore[arg-type]
            speaker=case.get("speaker"),
            actor_identity=case.get("actor_identity"),
        )
    elif channel == "comment_floor":
        fc = dict(case.get("floor_context") or {})
        branch = fork_comment_floor_branch(
            tree,
            root_id=str(fc.get("root_id") or case["id"]),
            timeline=fc.get("timeline") or (),
            reply_target=fc.get("reply_target"),
            self_uid="9001",
            confirmed_bot_comment_ids=("c-self-1",),
            video_author=fc.get("video_author"),
            addressing=fc.get("addressing"),
            objective=str(case.get("prompt") or ""),
            tier=tier,  # type: ignore[arg-type]
            speaker=case.get("speaker"),
            actor_identity=case.get("actor_identity"),
        )
    elif channel == "dm_session":
        dm = dict(case.get("dm_context") or {})
        branch = fork_dm_session_branch(
            tree,
            peer_uid=str(dm["peer_uid"]),
            peer_name=str(dm.get("peer_name") or ""),
            conversation=dm.get("conversation") or (),
            open_messages=dm.get("open_messages") or (),
            owner_uids=dm.get("owner_uids") or (),
            owner_address=str(dm.get("owner_address") or ""),
            peer_identity=dm.get("peer_identity"),
            objective=str(case.get("prompt") or ""),
            tier=tier,  # type: ignore[arg-type]
            speaker=case.get("speaker"),
        )
    else:
        raise ValueError(f"Unsupported evaluation channel: {channel!r}")

    openai_messages = render_openai_messages(tree, branch.node_id)
    responses_input = to_responses_input(openai_messages)
    return {
        "channel": channel,
        "tier": tier,
        "estimated_prompt_tokens": estimate_messages_tokens(openai_messages),
        "openai_messages": openai_messages,
        "responses_input": responses_input,
    }


def mask_signature_markers(
    text: str,
    *,
    markers: Sequence[tuple[str, str]] = DEFAULT_SIGNATURE_MARKERS,
    extra_markers: Sequence[tuple[str, str]] = (),
) -> str:
    """Redact signature catchphrases and persona tells before blind human comparison."""
    masked = str(text or "")
    combined = sorted((*markers, *extra_markers), key=lambda item: len(item[0]), reverse=True)
    for token, placeholder in combined:
        if not token:
            continue
        if token.isascii():
            masked = re.sub(re.escape(token), placeholder, masked, flags=re.IGNORECASE)
        else:
            masked = masked.replace(token, placeholder)
    return masked


def validate_privacy(text: str, *, label: str) -> None:
    """Ensure exported artifacts contain no private addresses, paths, or account identifiers."""
    for line_no, line in enumerate(text.splitlines(), start=1):
        hits = list(privacy_categories(line, evidence=True))
        if hits:
            raise ValueError(f"Privacy check failed for {label}:{line_no}: {hits}")


def render_blind_worksheet(blind_bundle: dict[str, Any]) -> str:
    """Render a concise Chinese blind-review worksheet without leaking variant identities."""
    lines = [
        "# Aqua 统一人格候选盲评记录表",
        "",
        f"- 评测集版本：`{blind_bundle['suite_version']}`",
        f"- 对照样本数：{len(blind_bundle['cases'])}",
        f"- 评测方式：{blind_bundle['evaluation_policy']['note']}",
        "- 盲评前准备：对双方模型输出先执行 `mask_signature_markers` 遮蔽标志词，再对照下列维度逐条盲评。",
        "",
        "## 考察维度",
    ]
    for key, desc in blind_bundle.get("dimensions", {}).items():
        lines.append(f"- `{key}`：{desc}")
    lines.extend(["", "## 逐条对照清单", ""])
    for idx, item in enumerate(blind_bundle["cases"], start=1):
        lines.append(f"### {idx}. `{item['id']}`（{item['dimension']} · {item['channel']} · {item['tier']}）")
        lines.append(f"- 场景输入：{item['prompt']}")
        lines.append(f"- 考察重点：{item['review_focus']}")
        lines.append("- 匿名槽位：`slot_a` vs `slot_b`（对应关系封存于 `blind_key.json`，盲评结束前勿打开）")
        lines.append("- 人工结论：视角 / 亲疏 / 指代评价（禁止以词频或字数定胜负）")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def prepare_blind_comparison(
    blind_bundle: dict[str, Any],
    raw_responses: dict[str, dict[str, str]],
    *,
    extra_markers: Sequence[tuple[str, str]] = (),
) -> dict[str, Any]:
    """Mask raw slot_a/slot_b outputs for qualitative blind review with zero word-frequency scoring."""
    items: list[dict[str, Any]] = []
    md_lines = [
        "# Aqua 匿名输出盲评对照（已遮蔽标志词）",
        "",
        f"- 评测原则：{EVALUATION_POLICY['note']}",
        "",
    ]
    for case in blind_bundle["cases"]:
        cid = case["id"]
        pair = raw_responses.get(cid)
        if not isinstance(pair, dict):
            raise KeyError(f"Missing responses for case {cid!r}")
        masked_a = mask_signature_markers(str(pair.get("slot_a") or ""), extra_markers=extra_markers)
        masked_b = mask_signature_markers(str(pair.get("slot_b") or ""), extra_markers=extra_markers)
        items.append(
            {
                "id": cid,
                "dimension": case["dimension"],
                "channel": case["channel"],
                "tier": case["tier"],
                "prompt": case["prompt"],
                "review_focus": case["review_focus"],
                "slot_a_masked": masked_a,
                "slot_b_masked": masked_b,
            }
        )
        md_lines.extend(
            [
                f"## `{cid}`（{case['dimension']} · {case['channel']}）",
                f"- 场景输入：{case['prompt']}",
                f"- 考察重点：{case['review_focus']}",
                f"- `slot_a`：{masked_a}",
                f"- `slot_b`：{masked_b}",
                "",
            ]
        )
    return {
        "suite_version": blind_bundle["suite_version"],
        "evaluation_policy": copy.deepcopy(EVALUATION_POLICY),
        "cases": items,
        "markdown": "\n".join(md_lines).rstrip() + "\n",
    }


def export_blind_review_bundle(
    out_dir: Path,
    *,
    characters_path: Path = DEFAULT_CHARACTERS_PATH,
    cases_path: Path = DEFAULT_CASES_PATH,
    seed: int = 20261221,
) -> dict[str, Any]:
    """Validate cards in isolation and export anonymized real-input bundles for blind model review."""
    baseline = load_baseline_card(characters_path)
    candidate = apply_candidate_diff(baseline)
    suite = load_review_suite(cases_path)

    with isolated_settings() as cfg:
        validated_baseline = validate_candidate_card(baseline, baseline, settings=cfg)
        validated_candidate = validate_candidate_card(candidate, baseline, settings=cfg)

    compiler = PersonaPromptCompiler()
    layer_summary = {
        "baseline": compile_persona_layers(validated_baseline, scene_key="daily", tier="CLOSE", channel="owner_chat", compiler=compiler),
        "candidate": compile_persona_layers(validated_candidate, scene_key="daily", tier="CLOSE", channel="owner_chat", compiler=compiler),
    }

    rng = random.Random(seed)
    blind_cases: list[dict[str, Any]] = []
    answer_key: dict[str, dict[str, str]] = {}

    for case in suite["cases"]:
        cid = str(case["id"])
        ctx_map = {
            "baseline": build_case_context(validated_baseline, case),
            "candidate": build_case_context(validated_candidate, case),
        }
        order = ["baseline", "candidate"]
        rng.shuffle(order)
        slot_a_arm, slot_b_arm = order[0], order[1]
        answer_key[cid] = {"slot_a": slot_a_arm, "slot_b": slot_b_arm}
        blind_cases.append(
            {
                "id": cid,
                "dimension": str(case["dimension"]),
                "channel": str(case["channel"]),
                "tier": str(case.get("tier") or "STRANGER"),
                "prompt": str(case["prompt"]),
                "review_focus": str(case["review_focus"]),
                "slots": {
                    "slot_a": ctx_map[slot_a_arm],
                    "slot_b": ctx_map[slot_b_arm],
                },
            }
        )

    blind_bundle = {
        "suite_version": str(suite["version"]),
        "character_id": str(validated_baseline["id"]),
        "case_count": len(blind_cases),
        "evaluation_policy": copy.deepcopy(EVALUATION_POLICY),
        "dimensions": copy.deepcopy(suite.get("dimensions") or {}),
        "signature_markers_masked": [token for token, _ in DEFAULT_SIGNATURE_MARKERS],
        "cases": blind_cases,
    }
    key_payload = {
        "suite_version": str(suite["version"]),
        "candidate_id": CANDIDATE_ID,
        "seed": seed,
        "mapping": answer_key,
    }
    diff_payload = {
        "candidate_id": CANDIDATE_ID,
        "character_id": str(validated_baseline["id"]),
        "preserved_immutable_fields": {field: validated_candidate.get(field) for field in IMMUTABLE_CARD_FIELDS},
        "changes": describe_candidate_diff(validated_baseline, validated_candidate),
        "compiled_layer0_chars": {
            arm: len(layer_summary[arm]["layer0"]) for arm in ("baseline", "candidate")
        },
        "evaluation_policy": copy.deepcopy(EVALUATION_POLICY),
    }
    worksheet_md = render_blind_worksheet(blind_bundle)

    out_dir.mkdir(parents=True, exist_ok=True)
    artifacts = {
        "blind_inputs.json": json.dumps(blind_bundle, ensure_ascii=False, indent=2) + "\n",
        "blind_key.json": json.dumps(key_payload, ensure_ascii=False, indent=2) + "\n",
        "candidate_diff.json": json.dumps(diff_payload, ensure_ascii=False, indent=2) + "\n",
        "blind_worksheet.md": worksheet_md,
    }
    for filename, content in artifacts.items():
        validate_privacy(content, label=filename)
        (out_dir / filename).write_text(content, encoding="utf-8")

    return {
        "out_dir": str(out_dir),
        "files": sorted(artifacts.keys()),
        "case_count": len(blind_cases),
        "change_count": len(diff_payload["changes"]),
        "evaluation_policy": copy.deepcopy(EVALUATION_POLICY),
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Export offline blind-review inputs for the Aqua unified-persona candidate diff."
    )
    parser.add_argument("--out-dir", type=Path, required=True, help="Output directory for exported blind-review files.")
    parser.add_argument("--characters", type=Path, default=DEFAULT_CHARACTERS_PATH, help="Baseline characters.json path.")
    parser.add_argument("--cases", type=Path, default=DEFAULT_CASES_PATH, help="Review cases JSON path.")
    parser.add_argument("--seed", type=int, default=20261221, help="Deterministic shuffle seed for slot_a/slot_b.")
    parser.add_argument(
        "--mask-responses",
        type=Path,
        default=None,
        help="Optional JSON file mapping case_id -> {slot_a, slot_b} raw replies to produce a masked blind comparison.",
    )
    args = parser.parse_args(argv)

    summary = export_blind_review_bundle(
        args.out_dir,
        characters_path=args.characters,
        cases_path=args.cases,
        seed=args.seed,
    )
    if args.mask_responses is not None:
        blind_bundle = json.loads((args.out_dir / "blind_inputs.json").read_text(encoding="utf-8"))
        raw_responses = json.loads(args.mask_responses.read_text(encoding="utf-8"))
        comparison = prepare_blind_comparison(blind_bundle, raw_responses)
        md_text = comparison.pop("markdown")
        json_text = json.dumps(comparison, ensure_ascii=False, indent=2) + "\n"
        validate_privacy(md_text, label="blind_comparison.md")
        validate_privacy(json_text, label="blind_comparison.json")
        (args.out_dir / "blind_comparison.md").write_text(md_text, encoding="utf-8")
        (args.out_dir / "blind_comparison.json").write_text(json_text, encoding="utf-8")
        summary["files"] = sorted((*summary["files"], "blind_comparison.json", "blind_comparison.md"))
    print(json.dumps(summary, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
