"""Unit tests for 3-layer PersonaPromptCompiler, skill overrides, and cleaned character card."""

from __future__ import annotations

import json
import re
from pathlib import Path

from tuber_studio.core.config import ROOT
from tuber_studio.core.models import Character
from tuber_studio.persona.runtime import (
    AffectProjection,
    EpistemicBelief,
    PersonaPromptCompiler,
    load_fsm_rules,
)

_FLOAT_RE = re.compile(r"(?<![:\d])-?\d+\.\d+(?![:\d])")


def _approx_tokens(text: str) -> int:
    # Conservative upper-bound token estimate for mixed CJK/ASCII text.
    cjk = sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff")
    other = max(0, len(text) - cjk)
    return cjk + (other + 2) // 3


def _load_aqua_card() -> dict:
    cards = json.loads((ROOT / "config" / "characters.json").read_text(encoding="utf-8"))
    return cards[0]


def test_characters_json_cleaned_and_schema_valid() -> None:
    cards = json.loads((ROOT / "config" / "characters.json").read_text(encoding="utf-8"))
    assert len(cards) >= 1
    aqua = cards[0]
    validated = Character.model_validate(aqua)
    assert validated.id == "whale"
    assert validated.name == "Aqua"
    assert "blacklist" not in aqua["core"]
    assert "variants" not in aqua["core"]
    assert "好感度" not in aqua["core"]["identity"]
    assert all("好感度" not in rule for rule in aqua["rules"])
    assert all("好感度" not in entry.get("text", "") for entry in aqua["lore"])


def test_all_skill_markdown_files_exist_and_within_token_budget() -> None:
    skills_dir = ROOT / "config" / "persona_runtime" / "skills"
    expected = {
        "scenes": [
            "chat",
            "game",
            "radio",
            "work",
            "public_comment",
            "public_reply",
            "dm",
            "dynamic",
            "live",
        ],
        "tiers": ["hostile", "wary", "stranger", "acquaintance", "familiar", "close"],
        "overrides": ["user_fatigue", "troll_defense", "barge_in_recovery"],
    }
    for category, names in expected.items():
        for name in names:
            path = skills_dir / category / f"{name}.md"
            assert path.is_file(), f"Missing skill file: {path}"
            text = path.read_text(encoding="utf-8").strip()
            assert text
            assert _approx_tokens(text) <= 200, f"Skill {path} exceeded 200 token budget"
            assert not _FLOAT_RE.search(text), f"Skill {path} leaked raw float"


def test_layer0_core_identity_static_compact_and_agnostic() -> None:
    compiler = PersonaPromptCompiler()
    aqua = _load_aqua_card()

    layer0 = compiler.compile_core_identity(aqua)
    assert _approx_tokens(layer0) < 300
    assert "Aqua" in layer0
    assert "大肥鱼" not in layer0
    assert "大肥鱼" in aqua["core"]["stance"]
    assert "常用词" not in layer0
    voice_line = next(line for line in layer0.splitlines() if line.startswith("声线："))
    assert voice_line == "声线：" + aqua["speaking_style"]
    assert aqua["style"]["catchphrases"] == []
    # Zero dynamic variables, clocks, speakers, blacklist, or defensive boilerplate.
    for forbidden in ("local_clock", "UID", "白饭已经揭盖", "讨白饭", "认知主权", "苦情剧本"):
        assert forbidden not in layer0
    assert layer0 == compiler.compile_core_identity(aqua)

    custom_oc = {
        "id": "oc-xingli",
        "name": "星璃",
        "aliases": ["小星"],
        "self_description": "我是天文台实习观测员星璃，温和好奇，喜欢用星空打比方。",
        "speaking_style": "语气清澈从容，偶尔带一句「星璃」，不端架子。",
        "core": {"identity": "天文台实习观测员"},
        "style": {"instructions": "清澈从容", "catchphrases": ["星璃", "收工啦"], "min_chars": 1, "max_chars": 120},
        "rules": [],
        "lore": [],
        "voice_profile": "neutral_reference",
    }
    oc_layer0 = compiler.compile_core_identity(custom_oc)
    assert _approx_tokens(oc_layer0) < 300
    assert "星璃" in oc_layer0
    assert "Aqua" not in oc_layer0 and "大肥鱼" not in oc_layer0
    assert "常用词" not in oc_layer0
    oc_voice = next(line for line in oc_layer0.splitlines() if line.startswith("声线："))
    assert oc_voice.count("星璃") == 1
    assert "可按语境偶用：收工啦" in oc_voice

    phrase_only_oc = {
        "id": "oc-miao",
        "name": "橘团",
        "core": {"identity": "阳台晒太阳的小猫"},
        "style": {"catchphrases": ["喵呜", "喵呜"]},
        "rules": [],
        "lore": [],
    }
    phrase_only_layer0 = compiler.compile_core_identity(phrase_only_oc)
    assert "常用词" not in phrase_only_layer0
    assert "可按语境偶用：喵呜" in phrase_only_layer0
    assert phrase_only_layer0.count("喵呜") == 1


def test_layer1_mounted_skills_and_per_character_override(tmp_path: Path) -> None:
    aqua = _load_aqua_card()
    compiler = PersonaPromptCompiler()

    mounted = compiler.compile_mounted_skills(aqua, scene_key="gaming", tier="FAMILIAR", channel="owner_chat")
    assert "游戏开黑" in mounted
    assert "熟悉" in mounted
    assert "深夜电台" not in mounted
    assert "宿敌" not in mounted

    public_mounted = compiler.compile_mounted_skills(
        aqua, scene_key="daily", tier="STRANGER", channel="video_comment"
    )
    assert "视频主评" in public_mounted
    assert "陌生" in public_mounted
    assert aqua["core"]["stance"] in public_mounted
    assert "Jetson" in compiler.compile_core_identity(aqua)

    # Verify per-character override directory takes precedence over shared skills.
    rules = load_fsm_rules()
    (tmp_path / "skills" / "scenes").mkdir(parents=True)
    (tmp_path / "skills" / "tiers").mkdir(parents=True)
    (tmp_path / "characters" / "oc_custom" / "skills" / "scenes").mkdir(parents=True)
    (tmp_path / "skills" / "scenes" / "chat.md").write_text("SHARED_CHAT_SKILL", encoding="utf-8")
    (tmp_path / "skills" / "tiers" / "stranger.md").write_text("SHARED_STRANGER_SKILL", encoding="utf-8")
    (tmp_path / "characters" / "oc_custom" / "skills" / "scenes" / "chat.md").write_text(
        "CUSTOM_OC_CHAT_SKILL", encoding="utf-8"
    )

    override_compiler = PersonaPromptCompiler(rules=rules, skills_base_dir=tmp_path)
    custom_mounted = override_compiler.compile_mounted_skills(
        {"id": "oc_custom"}, scene_key="daily", tier="STRANGER"
    )
    assert "CUSTOM_OC_CHAT_SKILL" in custom_mounted
    assert "SHARED_CHAT_SKILL" not in custom_mounted
    assert "SHARED_STRANGER_SKILL" in custom_mounted


def test_layer2_ephemeral_directive_placement_and_stripping() -> None:
    compiler = PersonaPromptCompiler()
    aqua = _load_aqua_card()

    directive = compiler.compile_ephemeral_directive(
        tier="FAMILIAR",
        affect_projection=AffectProjection(
            tone_hint="对方疲惫，收起调侃放柔，简短陪伴。",
            override_skill="user_fatigue",
            avatar_emotion="shy",
            avatar_animation="talk",
        ),
        speaker={"name": "搭档", "role": "owner"},
        actor_identity={"tier": "bound_owner", "owner_address": "老板"},
        operating_account={"name": "主号", "state": "online"},
        local_clock="22:40",
        activity_state="深夜休息",
        unreadable_media=True,
    )
    assert directive.startswith("<runtime_directive>")
    assert directive.endswith("</runtime_directive>")
    assert not _FLOAT_RE.search(directive)
    assert "user_fatigue" in directive
    assert "绑定号主(老板)" in directive
    assert "主号(online)" in directive
    assert "22:40" in directive
    assert "媒体不可读" in directive
    assert _approx_tokens(directive) <= 120

    # unreadable_media cue omitted when False.
    clean_directive = compiler.compile_ephemeral_directive(tier="STRANGER", unreadable_media=False)
    assert "媒体不可读" not in clean_directive
    assert _approx_tokens(clean_directive) <= 80

    history = [
        {"role": "system", "content": "<runtime_directive>\n旧指令\n</runtime_directive>"},
        {"role": "user", "content": "早安\n<runtime_directive>\n残留\n</runtime_directive>"},
        {"role": "assistant", "content": "早呀"},
    ]
    history_snapshot = json.dumps(history, ensure_ascii=False)
    compiled = compiler.compile_messages(
        aqua,
        history,
        "今晚好累啊",
        scene_key="radio",
        tier="FAMILIAR",
        local_clock="22:40",
    )
    assert json.dumps(history, ensure_ascii=False) == history_snapshot
    assert compiled[0]["role"] == "system"
    assert compiled[-2]["role"] == "system"
    assert compiled[-2]["content"].startswith("<runtime_directive>")
    assert compiled[-1] == {"role": "user", "content": "今晚好累啊"}
    # Prior directive-only system message dropped and inline directive stripped.
    prior_contents = [m["content"] for m in compiled[1:-2]]
    assert prior_contents == ["早安", "早呀"]


def test_compile_voice_instructions_filters_unverified_beliefs() -> None:
    compiler = PersonaPromptCompiler()
    aqua = _load_aqua_card()
    beliefs = [
        EpistemicBelief(
            belief_id="b1",
            subject="owner",
            claim="喜欢热白饭",
            status="verified",
            confidence=0.95,
            evidence_count=2,
            first_seen_at=100.0,
            last_seen_at=200.0,
        ),
        EpistemicBelief(
            belief_id="b2",
            subject="owner",
            claim="可能换了键盘",
            status="candidate",
            confidence=0.6,
            evidence_count=1,
            first_seen_at=100.0,
            last_seen_at=100.0,
            expires_at=9999.0,
        ),
    ]
    voice = compiler.compile_voice_instructions(
        aqua,
        scene_key="chat",
        tier="CLOSE",
        owner_address="老板",
        local_clock="21:15",
        verified_beliefs=beliefs,
    )
    assert "Aqua" in voice
    assert "喜欢热白饭" in voice
    assert "可能换了键盘" not in voice
    assert not _FLOAT_RE.search(voice)


def test_match_active_lore_and_layer2_branch_injection() -> None:
    from tuber_studio.persona.context.tree import (
        build_base_node,
        create_context_tree,
        fork_top_level_comment_branch,
    )
    from tuber_studio.persona.runtime import match_active_lore

    aqua = _load_aqua_card()
    assert aqua["lore"] == []
    aqua["lore"] = json.loads((ROOT / "evaluations/cases/aqua-before-cleanup.json").read_text(encoding="utf8"))[0]["lore"]
    assert match_active_lore(aqua, "今天吃什么热菜", limit=2) == []
    hits = match_active_lore(aqua, "这期 mcn 矩阵号又靠脚本爬字幕刷屏，真全自动早就语义漂移了", limit=2)
    assert len(hits) == 1
    assert "MCN" in hits[0] and "语义漂移" in hits[0]

    base = build_base_node(aqua, channel="video_browsing", scene_mode="public_comment")
    tree = create_context_tree(base)

    plain_branch = fork_top_level_comment_branch(
        tree,
        objective="写个手工视频短评",
    )
    plain_text = "\n".join(str(m.get("content") or "") for m in plain_branch.messages)
    assert "背景观点：" not in plain_text

    triggered_branch = fork_top_level_comment_branch(
        tree,
        objective="这个所谓全自动 Agent 矩阵号用脚本刷屏讨口子，简介和动态驴唇不对马嘴",
    )
    triggered_text = "\n".join(str(m.get("content") or "") for m in triggered_branch.messages)
    assert "背景观点：" in triggered_text
    assert "语义漂移" in triggered_text
    # Layer 0 + Layer 1 system base remains identical across both branches; Layer 2 strips cleanly.
    root_node = tree.get(tree.root_id)
    assert root_node is not None and root_node.messages == base.messages
    assert PersonaPromptCompiler.strip_runtime_directives(triggered_branch.messages) == [
        m for m in triggered_branch.messages if "<runtime_directive>" not in str(m.get("content") or "")
    ]


def test_dynamic_skill_has_no_isomorphic_exemplars_and_skips_stranger_qa_without_audience() -> None:
    from tuber_studio.persona.self_model import build_self_model_system_message

    compiler = PersonaPromptCompiler()
    aqua = _load_aqua_card()

    dynamic_md = (ROOT / "config" / "persona_runtime" / "skills" / "scenes" / "dynamic.md").read_text(encoding="utf-8")
    for boilerplate in ("示例：", "问：", "答：", "刚刷到个", "刷到个"):
        assert boilerplate not in dynamic_md
    assert "起因和后续" in dynamic_md
    assert "固定开头和结构" in dynamic_md

    # Audience-less public dynamic does not mount stranger Q&A tier skill or stranger directive.
    for channel in ("dynamic", "dynamic_post"):
        mounted = compiler.compile_mounted_skills(aqua, channel=channel)
        assert "公开动态" in mounted
        assert "关系阶段技能" not in mounted
        assert "初次见面" not in mounted
        assert aqua["core"]["stance"] in mounted

        compiled = compiler.compile_messages(
            aqua,
            [],
            "想随手记一条动态",
            channel=channel,
            local_clock="16:30",
            activity_state="近期直播：昨天，已播 6 轮",
        )
        assert "关系阶段技能" not in compiled[0]["content"]
        assert "关系(陌生)" not in compiled[-2]["content"]
        assert "16:30" in compiled[-2]["content"]
        assert "近期直播" in compiled[-2]["content"]

        self_msg = build_self_model_system_message(aqua, channel=channel)
        assert "公开动态" in self_msg["content"]
        assert "关系阶段技能" not in self_msg["content"]

    # Targeted audience keeps relationship skill and directive expression.
    targeted_dynamic = compiler.compile_mounted_skills(aqua, channel="dynamic_post", tier="FAMILIAR")
    assert "公开动态" in targeted_dynamic
    assert "关系阶段技能：熟悉" in targeted_dynamic

    targeted_reply = compiler.compile_mounted_skills(aqua, channel="dynamic_reply")
    assert "公开动态" in targeted_reply
    assert "关系阶段技能：陌生" in targeted_reply

    targeted_self_msg = build_self_model_system_message(
        aqua,
        channel="dynamic_post",
        speaker={"name": "老友", "relationship": {"tier": "FAMILIAR"}},
    )
    assert "关系阶段技能：熟悉" in targeted_self_msg["content"]
