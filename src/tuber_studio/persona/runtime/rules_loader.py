"""Load and validate persona runtime FSM rules and modular Markdown skills."""

from __future__ import annotations

import json
import re
from pathlib import Path

from ...core.config import ROOT
from ...core.validation import linked
from .models import FSMRules, normalize_scene_mode

_DEFAULT_RUNTIME_DIR = ROOT / "config" / "persona_runtime"
_SAFE_SEGMENT_RE = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")


def _validate_segment(segment: str, *, label: str) -> str:
    cleaned = str(segment or "").strip()
    if not _SAFE_SEGMENT_RE.fullmatch(cleaned):
        raise ValueError(f"非法的{label}名称: {segment!r}")
    return cleaned


def load_fsm_rules(path: Path | None = None, *, base_dir: Path | None = None) -> FSMRules:
    """Load and strictly validate config/persona_runtime/fsm_rules.json using stdlib json."""
    target = path if path is not None else (base_dir or _DEFAULT_RUNTIME_DIR) / "fsm_rules.json"
    if linked(target):
        raise ValueError(f"拒绝读取符号链接规则文件: {target}")
    raw = json.loads(target.read_text(encoding="utf-8"))
    return FSMRules.model_validate(raw)


def resolve_skill_path(
    category: str,
    name: str,
    *,
    character_id: str | None = None,
    base_dir: Path | None = None,
) -> Path | None:
    """Resolve skill Markdown path, checking per-character overrides before shared skills."""
    root_dir = (base_dir or _DEFAULT_RUNTIME_DIR).resolve()
    safe_category = _validate_segment(category, label="技能分类")
    safe_name = _validate_segment(name, label="技能名称")

    candidates: list[Path] = []
    if character_id is not None and str(character_id).strip():
        safe_char = _validate_segment(character_id, label="角色ID")
        candidates.append(root_dir / "characters" / safe_char / "skills" / safe_category / f"{safe_name}.md")
    candidates.append(root_dir / "skills" / safe_category / f"{safe_name}.md")

    for candidate in candidates:
        if linked(candidate):
            continue
        if candidate.is_file():
            return candidate
    return None


def load_skill_markdown(
    category: str,
    name: str,
    *,
    character_id: str | None = None,
    base_dir: Path | None = None,
) -> str:
    """Load trimmed skill Markdown content, returning empty string if missing."""
    path = resolve_skill_path(category, name, character_id=character_id, base_dir=base_dir)
    if path is None:
        return ""
    return path.read_text(encoding="utf-8").strip()


def resolve_scene_skill_name(
    scene_mode: str | None,
    channel: str | None,
    rules: FSMRules,
) -> str:
    """Resolve the active scene skill key from channel and scene_mode aliases."""
    if isinstance(channel, str):
        chan_key = channel.strip().lower()
        if chan_key in rules.public_channel_scenes:
            mapped = rules.public_channel_scenes[chan_key]
            if mapped != "chat":
                return mapped
    if isinstance(scene_mode, str):
        raw_scene = scene_mode.strip().lower()
        if raw_scene in rules.scene_aliases:
            return rules.scene_aliases[raw_scene]
        if raw_scene in set(rules.public_channel_scenes.values()):
            return raw_scene
    return normalize_scene_mode(scene_mode)
