"""Three-layer persona prompt compiler (Core Identity / Mounted Skills / Ephemeral Directive)."""

from __future__ import annotations

import re
from collections.abc import Sequence
from copy import deepcopy
from pathlib import Path
from typing import Any

from ...core.models import resident_character_profile
from .models import AffectProjection, EpistemicBelief, FSMRules, RelationshipTier
from .rules_loader import load_fsm_rules, load_skill_markdown, resolve_scene_skill_name

_DIRECTIVE_BLOCK_RE = re.compile(r"\s*<runtime_directive>.*?</runtime_directive>\s*", re.DOTALL)
_FLOAT_TOKEN_RE = re.compile(r"(?<![:\d])-?\d+\.\d+(?![:\d])")


def _clean_line(text: Any) -> str:
    if not isinstance(text, str):
        return ""
    return " ".join(text.split())


def _truncate_clause(text: str, max_chars: int) -> str:
    cleaned = _clean_line(text)
    if len(cleaned) <= max_chars:
        return cleaned
    for sep in ("。", "；", "，", ",", ";"):
        idx = cleaned.rfind(sep, 0, max_chars)
        if idx >= max_chars // 2:
            return cleaned[: idx + 1]
    return cleaned[: max_chars - 1].rstrip() + "…"


def _strip_raw_floats(text: str) -> str:
    return _FLOAT_TOKEN_RE.sub("", text).strip()


def _is_broadcast_dynamic(resolved_scene: str, channel: str | None) -> bool:
    """Return True for audience-less public dynamic posts (excluding targeted dynamic replies)."""
    if resolved_scene != "dynamic":
        return False
    return _clean_line(channel or "").lower() != "dynamic_reply"


def match_active_lore(
    character_or_lore: dict[str, Any] | Sequence[dict[str, Any]] | None,
    text: str,
    *,
    limit: int = 2,
) -> list[str]:
    """Match up to `limit` lore entries against `text` (case-insensitive substring match)."""
    if limit <= 0 or not text or not isinstance(text, str):
        return []
    lore_entries = (
        character_or_lore.get("lore")
        if isinstance(character_or_lore, dict)
        else character_or_lore
    )
    if not isinstance(lore_entries, Sequence) or isinstance(lore_entries, (str, bytes)):
        return []
    lowered = text.lower()
    matched: list[str] = []
    seen: set[str] = set()
    for entry in lore_entries:
        if not isinstance(entry, dict):
            continue
        body = _clean_line(entry.get("text"))
        if not body or body in seen:
            continue
        keywords = entry.get("keywords")
        if not isinstance(keywords, Sequence) or isinstance(keywords, (str, bytes)):
            continue
        if any(isinstance(kw, str) and kw.strip() and kw.strip().lower() in lowered for kw in keywords):
            matched.append(body)
            seen.add(body)
            if len(matched) >= limit:
                break
    return matched


def _format_speaker_summary(
    speaker: dict[str, Any] | None,
    actor_identity: dict[str, Any] | None,
) -> str | None:
    resolved_ident = actor_identity or (
        speaker.get("actor_identity")
        if isinstance(speaker, dict) and isinstance(speaker.get("actor_identity"), dict)
        else None
    )
    parts: list[str] = []
    if isinstance(speaker, dict):
        name = _clean_line(speaker.get("name") or speaker.get("display_name") or "")
        role = _clean_line(speaker.get("role") or "")
        if name:
            parts.append(name)
        if role:
            parts.append(role)
    if isinstance(resolved_ident, dict) and resolved_ident.get("tier"):
        tier = _clean_line(str(resolved_ident["tier"]))
        if tier == "bound_owner":
            addr = _clean_line(str(resolved_ident.get("owner_address") or ""))
            parts.append(f"核验=绑定号主({addr})" if addr else "核验=绑定号主")
        else:
            parts.append(f"核验={tier}")
    return " | ".join(parts) if parts else None


def _format_operating_account(operating_account: dict[str, Any] | None) -> str | None:
    if not isinstance(operating_account, dict):
        return None
    state = _clean_line(str(operating_account.get("state") or ""))
    name = _clean_line(str(operating_account.get("name") or ""))
    if state and name:
        return f"{name}({state})"
    return state or name or None


class PersonaPromptCompiler:
    """Compile static Layer 0 identity, dynamic Layer 1 skills, and ephemeral Layer 2 directives."""

    def __init__(
        self,
        rules: FSMRules | None = None,
        *,
        skills_base_dir: Path | None = None,
    ) -> None:
        self.rules = rules or load_fsm_rules()
        self._skills_base_dir = skills_base_dir

    def compile_core_identity(self, character: dict[str, Any]) -> str:
        """Layer 0 (< 300 tokens): static cacheable identity + voice anchor + 3 concise boundaries."""
        profile = resident_character_profile(character)
        core = character.get("core") if isinstance(character.get("core"), dict) else {}
        style = character.get("style") if isinstance(character.get("style"), dict) else {}

        name = _clean_line(profile.get("name") or character.get("name") or "角色")
        aliases = [
            _clean_line(a) for a in (profile.get("aliases") or ()) if _clean_line(a) and _clean_line(a) != name
        ]
        identity_raw = profile.get("self_description") or core.get("identity") or ""
        identity_line = _truncate_clause(str(identity_raw), 110)

        voice_raw = profile.get("speaking_style") or style.get("instructions") or ""
        voice_line = _truncate_clause(str(voice_raw), 95)
        catchphrases: list[str] = []
        seen_phrases: set[str] = set()
        for raw_phrase in style.get("catchphrases") or ():
            phrase = _clean_line(raw_phrase)
            if phrase and phrase.casefold() not in seen_phrases:
                seen_phrases.add(phrase.casefold())
                catchphrases.append(phrase)
                if len(catchphrases) >= 3:
                    break

        header = f"角色：{name}" + (f"（别名：{'、'.join(aliases[:3])}）" if aliases else "")
        lines = [header]
        if identity_line:
            lines.append(f"定位：{identity_line}")
        if voice_line:
            voice_lower = voice_line.casefold()
            extra_catchphrases = [c for c in catchphrases if c.casefold() not in voice_lower]
            voice_suffix = f"（可按语境偶用：{'、'.join(extra_catchphrases)}）" if extra_catchphrases else ""
            lines.append(f"声线：{voice_line}{voice_suffix}")
        elif catchphrases:
            lines.append(f"声线：自然口语（可按语境偶用：{'、'.join(catchphrases)}）")

        lines.extend(
            [
                "硬边界：",
                "1. 分清本人视角与作品剧情或他人经历，仅凭可核实记录作答，未查到直说不知道。",
                "2. 仅输出自然纯文本，不混入 JSON、内部字段名或脏话，不把草稿当作已送达。",
                "3. 依当前场景自然接话，不编造未核实的近况、外观或外部承诺。",
            ]
        )
        return "\n".join(lines)

    def compile_mounted_skills(
        self,
        character: dict[str, Any],
        scene_key: str | None = None,
        tier: RelationshipTier | None = None,
        channel: str | None = None,
    ) -> str:
        """Mount the matched scene, optional relationship skill, and concise character stance."""
        char_id = _clean_line(str(character.get("id") or "")) or None
        resolved_scene = resolve_scene_skill_name(scene_key, channel, self.rules)
        scene_md = load_skill_markdown(
            "scenes",
            resolved_scene,
            character_id=char_id,
            base_dir=self._skills_base_dir,
        )
        effective_tier = tier
        if effective_tier is None and not _is_broadcast_dynamic(resolved_scene, channel):
            effective_tier = "STRANGER"
        tier_md = (
            load_skill_markdown(
                "tiers",
                effective_tier.lower(),
                character_id=char_id,
                base_dir=self._skills_base_dir,
            )
            if effective_tier is not None
            else ""
        )
        blocks = [block for block in (scene_md, tier_md) if block]
        if stance := _clean_line((character.get("core") or {}).get("stance")):
            blocks.append("角色立场：" + stance)
        return "\n\n".join(blocks)

    def compile_ephemeral_directive(
        self,
        *,
        tier: RelationshipTier | None = "STRANGER",
        affect_projection: AffectProjection | None = None,
        speaker: dict[str, Any] | None = None,
        actor_identity: dict[str, Any] | None = None,
        operating_account: dict[str, Any] | None = None,
        local_clock: str | None = None,
        activity_state: str | None = None,
        unreadable_media: bool = False,
        active_lore: Sequence[str] = (),
    ) -> str:
        """Layer 2 (~60-80 tokens): ephemeral per-turn runtime_directive with zero raw floats."""
        lines: list[str] = []
        if tier is not None:
            tier_rule = self.rules.tiers[tier]
            strategy = _strip_raw_floats(tier_rule.strategy_hint)
            lines.append(f"关系({tier_rule.label})：{strategy}")

        if affect_projection is not None:
            hint = _strip_raw_floats(_clean_line(affect_projection.tone_hint))
            if hint:
                tag = f"[{affect_projection.override_skill}]" if affect_projection.override_skill else ""
                lines.append(f"情绪{tag}：{hint}")
            elif affect_projection.override_skill:
                lines.append(f"覆盖：{affect_projection.override_skill}")

        meta_parts: list[str] = []
        if speaker_summary := _format_speaker_summary(speaker, actor_identity):
            meta_parts.append(f"对话方={speaker_summary}")
        if account_summary := _format_operating_account(operating_account):
            meta_parts.append(f"账号={account_summary}")
        if clock := _clean_line(local_clock or ""):
            meta_parts.append(f"时间={clock}")
        if activity := _clean_line(activity_state or ""):
            meta_parts.append(f"活动={activity}")
        if meta_parts:
            lines.append("；".join(meta_parts))

        if unreadable_media:
            lines.append("媒体不可读：仅依字幕/文本回应，勿臆测画面。")

        lore_count = 0
        for item in active_lore:
            cleaned_lore = _clean_line(item)
            if cleaned_lore:
                lines.append(f"背景观点：{cleaned_lore}")
                lore_count += 1
                if lore_count >= 2:
                    break

        if not lines:
            return ""
        return "<runtime_directive>\n" + "\n".join(lines) + "\n</runtime_directive>"

    @staticmethod
    def strip_runtime_directives(messages: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
        """Remove ephemeral <runtime_directive> blocks from prior/stored messages without mutating input."""
        cleaned: list[dict[str, Any]] = []
        for message in messages:
            if not isinstance(message, dict):
                continue
            item = deepcopy(message)
            content = item.get("content")
            if isinstance(content, str):
                stripped = _DIRECTIVE_BLOCK_RE.sub("\n", content).strip()
                if not stripped:
                    continue
                item["content"] = stripped
                cleaned.append(item)
            elif isinstance(content, list):
                new_parts: list[Any] = []
                for part in content:
                    if isinstance(part, dict) and part.get("type") in {"text", "input_text"} and isinstance(part.get("text"), str):
                        text = _DIRECTIVE_BLOCK_RE.sub("\n", part["text"]).strip()
                        if not text:
                            continue
                        new_parts.append({**part, "text": text})
                    else:
                        new_parts.append(part)
                if not new_parts:
                    continue
                item["content"] = new_parts
                cleaned.append(item)
            else:
                cleaned.append(item)
        return cleaned

    def compile_messages(
        self,
        character: dict[str, Any],
        history_messages: Sequence[dict[str, Any]],
        user_message: dict[str, Any] | str,
        *,
        scene_key: str | None = None,
        tier: RelationshipTier | None = None,
        channel: str | None = None,
        affect_projection: AffectProjection | None = None,
        speaker: dict[str, Any] | None = None,
        actor_identity: dict[str, Any] | None = None,
        operating_account: dict[str, Any] | None = None,
        local_clock: str | None = None,
        activity_state: str | None = None,
        unreadable_media: bool = False,
        active_lore: Sequence[str] = (),
    ) -> list[dict[str, Any]]:
        """Assemble cache-friendly messages with Layer 2 directive right before the latest user message."""
        resolved_scene = resolve_scene_skill_name(scene_key, channel, self.rules)
        effective_tier = tier
        if effective_tier is None and (
            speaker is not None
            or actor_identity is not None
            or not _is_broadcast_dynamic(resolved_scene, channel)
        ):
            effective_tier = "STRANGER"
        layer0 = self.compile_core_identity(character)
        layer1 = self.compile_mounted_skills(character, scene_key=scene_key, tier=effective_tier, channel=channel)
        system_content = f"{layer0}\n\n{layer1}" if layer1 else layer0

        prior = self.strip_runtime_directives(history_messages)
        latest_text = user_message if isinstance(user_message, str) else ""
        if not latest_text and isinstance(user_message, dict):
            c = user_message.get("content")
            latest_text = c if isinstance(c, str) else ""
        resolved_lore = list(active_lore) if active_lore else match_active_lore(character, latest_text, limit=2)
        directive = self.compile_ephemeral_directive(
            tier=effective_tier,
            affect_projection=affect_projection,
            speaker=speaker,
            actor_identity=actor_identity,
            operating_account=operating_account,
            local_clock=local_clock,
            activity_state=activity_state,
            unreadable_media=unreadable_media,
            active_lore=resolved_lore,
        )
        latest_msg = (
            {"role": "user", "content": user_message}
            if isinstance(user_message, str)
            else deepcopy(user_message)
        )
        assembled: list[dict[str, Any]] = [{"role": "system", "content": system_content}, *prior]
        if directive:
            assembled.append({"role": "system", "content": directive})
        assembled.append(latest_msg)
        return assembled

    def compile_voice_instructions(
        self,
        character: dict[str, Any],
        *,
        scene_key: str = "chat",
        tier: RelationshipTier = "ACQUAINTANCE",
        channel: str | None = "private_call",
        affect_projection: AffectProjection | None = None,
        local_clock: str | None = None,
        activity_state: str | None = None,
        verified_beliefs: Sequence[EpistemicBelief] = (),
        owner_address: str | None = None,
    ) -> str:
        """Compile concise realtime voice session instructions without raw floats or boilerplate."""
        core_block = self.compile_core_identity(character)
        mounted = self.compile_mounted_skills(
            character,
            scene_key=scene_key,
            tier=tier,
            channel=channel,
        )
        tier_rule = self.rules.tiers[tier]
        voice_lines = [
            core_block,
            "",
            mounted,
            "",
            f"语音通话补充：关系={tier_rule.label}（{_strip_raw_floats(tier_rule.strategy_hint)}）。口语短句自然接话。",
            "纯粹附和或告别可以安静听着，不必反复客套。还有未答的问题、约定或新的感受时再接话。",
        ]
        if owner_address:
            voice_lines.append(f"对方称呼：可自然称呼对方为「{_clean_line(owner_address)}」。")
        if affect_projection is not None and affect_projection.tone_hint:
            voice_lines.append(f"当下语气：{_strip_raw_floats(_clean_line(affect_projection.tone_hint))}")
        context_bits: list[str] = []
        if local_clock:
            context_bits.append(f"时间={_clean_line(local_clock)}")
        if activity_state:
            context_bits.append(f"状态={_clean_line(activity_state)}")
        if context_bits:
            voice_lines.append("现场：" + "；".join(context_bits))
        verified_claims = [
            _clean_line(b.claim)
            for b in verified_beliefs
            if getattr(b, "status", None) == "verified" and _clean_line(b.claim)
        ][:5]
        if verified_claims:
            voice_lines.append("已核实线索：" + "；".join(verified_claims))
        return "\n".join(line for line in voice_lines if line is not None).strip()
