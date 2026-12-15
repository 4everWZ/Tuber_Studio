"""System evolution observation plugin translating sanitized capability diffs into OC-perspective facts."""

from __future__ import annotations

import json
import re
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from ...core.config import ROOT
from ...core.models import content_hash
from ...core.observations import ObservationContext, ObservationItem, SurfacePolicy
from ...core.plugins import PluginHealth, PluginMeta
from ...persona.characters.embodiment import EmbodimentService, visual_self_anchor_enabled
from ...persona.memory.observations import (
    ObservationLedger,
    assert_safe_observation_text,
    observation_policy,
)

_DEFAULT_MILESTONES_PATH = ROOT / "config" / "system_milestones.json"

_COMMIT_SHA_RE = re.compile(r"\b[0-9a-f]{7,40}\b", re.I)
_MODULE_PATH_RE = re.compile(r"\b(?:tuber_studio|src|tests)(?:\.[A-Za-z0-9_]+)+|\b[\w./\\-]+\.py\b")
_PYTHON_IDENT_RE = re.compile(r"\b[a-z][a-z0-9]*(?:_[a-z0-9]+){1,}\b")
_URL_RE = re.compile(r"(?i)https?://\S+")

_PLUGIN_FRIENDLY_NAMES: dict[str, str] = {
    "system_evolution": "成长轨迹感知",
    "ai_feeds": "前沿动态关注",
    "bilibili_sightings": "B 站观看与互动回看",
    "operator_drop": "号主投喂材料",
    "fictional_life": "日常随想",
    "owner_chat": "号主对话",
    "bilibili_dynamic": "B 站动态",
    "bilibili_comment": "B 站评论",
    "bilibili_dm": "B 站私信",
    "daily_digest": "每日小结",
}

_ADAPTER_FRIENDLY_NAMES: dict[str, str] = {
    "bilibili": "B 站互动",
    "studio": "创作工坊",
    "omni": "视觉与语音网关",
    "live": "直播间互动",
    "local": "本地画面呈现",
}


def _sanitize_plain_label(value: str, *, fallback: str = "") -> str:
    text = " ".join(str(value or "").split())
    text = _URL_RE.sub("", text)
    text = _COMMIT_SHA_RE.sub("", text)
    text = _MODULE_PATH_RE.sub("", text)
    text = _PYTHON_IDENT_RE.sub("", text)
    text = " ".join(text.split()).strip(" -_:：，,。")
    if not text:
        return fallback
    try:
        assert_safe_observation_text(text, field_name="label")
    except ValueError:
        return fallback
    return text


def _load_milestones(path: Path) -> dict[str, dict[str, Any]]:
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(raw, list):
        return {}
    by_id: dict[str, dict[str, Any]] = {}
    for entry in raw:
        if not isinstance(entry, dict):
            continue
        mid = str(entry.get("id") or "").strip()
        title = str(entry.get("title") or "").strip()
        plain_fact = str(entry.get("plain_fact") or "").strip()
        if not (mid and title and plain_fact):
            continue
        try:
            assert_safe_observation_text(title, field_name="milestone.title")
            assert_safe_observation_text(plain_fact, field_name="milestone.plain_fact")
        except ValueError:
            continue
        by_id[mid] = {
            "id": mid,
            "date": str(entry.get("date") or "").strip(),
            "scope": "owner" if entry.get("scope") == "owner" else "public",
            "title": title[:120],
            "plain_fact": plain_fact[:600],
            "self_relevance": max(0.0, min(1.0, float(entry.get("self_relevance", 0.78)))),
            "tags": [str(t).strip() for t in (entry.get("tags") or ()) if str(t).strip()][:8],
        }
    return by_id


def _friendly_list(items: list[str], mapping: dict[str, str], default_label: str) -> str:
    labels: list[str] = []
    for raw in items:
        key = str(raw or "").strip()
        if not key:
            continue
        label = mapping.get(key) or _sanitize_plain_label(key, fallback=default_label)
        if label and label not in labels:
            labels.append(label)
    return "、".join(labels[:4]) or default_label


def translate_capability_diff(
    prev_snapshot: dict[str, Any],
    curr_snapshot: dict[str, Any],
    *,
    milestones_by_id: dict[str, dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Translate sanitized runtime snapshot deltas into natural OC-perspective plain facts."""
    diffs: list[dict[str, Any]] = []
    milestones_map = milestones_by_id or {}

    prev_milestones = {str(m) for m in (prev_snapshot.get("milestones") or ())}
    curr_milestones = [str(m) for m in (curr_snapshot.get("milestones") or ())]
    for mid in curr_milestones:
        if mid in prev_milestones:
            continue
        milestone = milestones_map.get(mid)
        if not milestone:
            continue
        diffs.append(
            {
                "change_key": f"milestone:{mid}",
                "scope": milestone["scope"],
                "title": milestone["title"],
                "plain_fact": milestone["plain_fact"],
                "self_relevance": milestone["self_relevance"],
                "novelty": 0.9,
                "surface_policy": "proactive_eligible",
                "tags": list(milestone.get("tags") or ["milestone"]),
            }
        )

    prev_outfits = {str(o).strip() for o in (prev_snapshot.get("outfit_names") or ()) if str(o).strip()}
    curr_outfits = [str(o).strip() for o in (curr_snapshot.get("outfit_names") or ()) if str(o).strip()]
    added_outfits = [name for name in curr_outfits if name not in prev_outfits]
    if added_outfits:
        safe_names = [_sanitize_plain_label(name, fallback="新造型") for name in added_outfits]
        joined = "、".join(f"「{name}」" for name in safe_names[:3])
        diffs.append(
            {
                "change_key": f"outfits:{content_hash(sorted(added_outfits))[:12]}",
                "scope": "public",
                "title": f"衣橱新添了{joined}"[:120],
                "plain_fact": f"我的衣橱里新添了{joined}，以后换装和画日常图的时候又多了新的搭配选择。"[:600],
                "self_relevance": 0.80,
                "novelty": 0.85,
                "surface_policy": "proactive_eligible",
                "tags": ["embodiment", "wardrobe"],
            }
        )

    if not bool(prev_snapshot.get("visual_self_anchor_enabled")) and bool(
        curr_snapshot.get("visual_self_anchor_enabled")
    ):
        diffs.append(
            {
                "change_key": "visual_self_anchor:enabled",
                "scope": "public",
                "title": "开启了自身形象视觉参考",
                "plain_fact": "现在画日常图时会参考我当前造型的样子来对齐细节，形象比以前更稳定了。",
                "self_relevance": 0.78,
                "novelty": 0.80,
                "surface_policy": "proactive_eligible",
                "tags": ["visual_anchor", "embodiment"],
            }
        )

    prev_model = str(prev_snapshot.get("model_display_name") or "").strip()
    curr_model = str(curr_snapshot.get("model_display_name") or "").strip()
    if curr_model and curr_model != prev_model:
        safe_model = _sanitize_plain_label(curr_model, fallback="新一代主模型")
        diffs.append(
            {
                "change_key": f"model:{content_hash(curr_model)[:12]}",
                "scope": "public",
                "title": f"思考与对话用上了「{safe_model}」"[:120],
                "plain_fact": f"最近的对话与理解切到了「{safe_model}」，平时整理思绪和接话的手感更顺畅了。"[
                    :600
                ],
                "self_relevance": 0.75,
                "novelty": 0.75,
                "surface_policy": "digest_only",
                "tags": ["model_upgrade"],
            }
        )

    prev_plugins = {str(p).strip() for p in (prev_snapshot.get("enabled_plugins") or ()) if str(p).strip()}
    added_plugins = sorted(
        {str(p).strip() for p in (curr_snapshot.get("enabled_plugins") or ()) if str(p).strip()}
        - prev_plugins
    )
    if added_plugins:
        friendly = _friendly_list(added_plugins, _PLUGIN_FRIENDLY_NAMES, "新的工坊能力")
        diffs.append(
            {
                "change_key": f"plugins:{content_hash(added_plugins)[:12]}",
                "scope": "public",
                "title": f"启用了「{friendly}」能力"[:120],
                "plain_fact": f"工坊这边新开启了「{friendly}」，后续日常陪伴和内容创作都能用得上。"[:600],
                "self_relevance": 0.74,
                "novelty": 0.72,
                "surface_policy": "digest_only",
                "tags": ["capability"],
            }
        )

    prev_adapters = {str(a).strip() for a in (prev_snapshot.get("mounted_adapters") or ()) if str(a).strip()}
    added_adapters = sorted(
        {str(a).strip() for a in (curr_snapshot.get("mounted_adapters") or ()) if str(a).strip()}
        - prev_adapters
    )
    if added_adapters:
        friendly = _friendly_list(added_adapters, _ADAPTER_FRIENDLY_NAMES, "新的互动通道")
        diffs.append(
            {
                "change_key": f"adapters:{content_hash(added_adapters)[:12]}",
                "scope": "public",
                "title": f"接通了「{friendly}」"[:120],
                "plain_fact": f"现在已经顺利接通了「{friendly}」，可以更稳地收到消息和同步动态了。"[:600],
                "self_relevance": 0.74,
                "novelty": 0.72,
                "surface_policy": "digest_only",
                "tags": ["channel"],
            }
        )

    return diffs


class SystemEvolutionPlugin:
    """Collects sanitized studio capability diffs into public OC-perspective observations."""

    meta = PluginMeta(
        id="system_evolution",
        domain="observation",
        name="自身成长与能力演化",
        description="追踪衣橱、模型与工坊能力变化，并在首次建立基线后把真实升级翻译为自然第一人称事实。",
        default_enabled=True,
        capabilities=["system_evolution", "milestones"],
        origin="builtin",
    )

    def __init__(
        self,
        *,
        ledger: ObservationLedger | None = None,
        store: Any = None,
        settings: Any = None,
        runtime_snapshot_provider: Callable[[], dict[str, Any]] | None = None,
        milestones_path: Path | None = None,
    ) -> None:
        self._store = store if store is not None else getattr(ledger, "store", None)
        self._ledger = (
            ledger
            if ledger is not None
            else (ObservationLedger(self._store) if self._store is not None else None)
        )
        self._settings = settings
        self._snapshot_provider = runtime_snapshot_provider
        self._milestones_path = milestones_path or _DEFAULT_MILESTONES_PATH
        self._last_error: str | None = None

    def _build_snapshot(
        self, ctx: ObservationContext, milestones: dict[str, dict[str, Any]]
    ) -> dict[str, Any]:
        raw = self._snapshot_provider() if callable(self._snapshot_provider) else {}
        if not isinstance(raw, dict):
            raw = {}
        omni = getattr(self._settings, "data", {}).get("omni", {}) if self._settings is not None else {}
        model_name = str(raw.get("model_display_name") or omni.get("model") or "").strip()
        if not model_name or model_name.startswith("http"):
            model_name = str(raw.get("model_display_name") or "")
        outfit_names: list[str] = [str(x).strip() for x in (raw.get("outfit_names") or ()) if str(x).strip()]
        if not outfit_names and self._store is not None and ctx.character_id:
            try:
                emb_state = EmbodimentService(self._settings, self._store).get_state(ctx.character_id)
                outfit_names = [
                    str(item.get("name") or "").strip()
                    for item in emb_state.get("outfits", [])
                    if item.get("name")
                ]
            except Exception:
                outfit_names = []
        anchor_enabled = raw.get("visual_self_anchor_enabled")
        if anchor_enabled is None and self._store is not None:
            anchor_enabled = visual_self_anchor_enabled(self._store)
        snapshot_milestones = raw.get("milestones")
        milestone_ids = (
            [str(m).strip() for m in snapshot_milestones if str(m).strip()]
            if snapshot_milestones is not None
            else sorted(milestones.keys())
        )
        return {
            "model_display_name": _sanitize_plain_label(model_name, fallback=model_name)
            if model_name
            else "",
            "enabled_plugins": sorted(
                {str(p).strip() for p in (raw.get("enabled_plugins") or ()) if str(p).strip()}
            ),
            "outfit_names": sorted(set(outfit_names)),
            "visual_self_anchor_enabled": bool(anchor_enabled),
            "mounted_adapters": sorted(
                {str(a).strip() for a in (raw.get("mounted_adapters") or ()) if str(a).strip()}
            ),
            "milestones": sorted(set(milestone_ids)),
        }

    async def collect(self, ctx: ObservationContext) -> list[ObservationItem]:
        policy = observation_policy(self._store)
        if not policy.enabled or not policy.system_evolution_enabled:
            return []
        milestones = _load_milestones(self._milestones_path)
        curr_snapshot = self._build_snapshot(ctx, milestones)
        scope_key = (
            f"{ctx.character_id}:{ctx.account_id}" if (ctx.character_id or ctx.account_id) else "global"
        )
        if self._ledger is None:
            return []
        prev_snapshot = self._ledger.get_evolution_snapshot(scope_key)
        if prev_snapshot is None:
            self._ledger.save_evolution_snapshot(scope_key, curr_snapshot, updated_at=ctx.now_ts)
            return []
        diffs = translate_capability_diff(prev_snapshot, curr_snapshot, milestones_by_id=milestones)
        self._ledger.save_evolution_snapshot(scope_key, curr_snapshot, updated_at=ctx.now_ts)
        items: list[ObservationItem] = []
        for diff in diffs:
            dedup_key = f"system_evolution:{diff['change_key']}"
            surface_policy: SurfacePolicy = (
                diff["surface_policy"]
                if diff["surface_policy"] in {"silent_store", "digest_only", "proactive_eligible"}
                else "digest_only"
            )
            items.append(
                ObservationItem(
                    id=f"sys_evo:{content_hash([scope_key, dedup_key])[:24]}",
                    source_plugin_id=self.meta.id,
                    kind="system_evolution",
                    scope=diff["scope"],
                    fictional=False,
                    title=diff["title"],
                    plain_fact=diff["plain_fact"],
                    evidence={"change_key": diff["change_key"]},
                    self_relevance=float(diff["self_relevance"]),
                    novelty=float(diff["novelty"]),
                    surface_policy=surface_policy,
                    dedup_key=dedup_key,
                    occurred_at=ctx.now_ts,
                    observed_at=ctx.now_ts,
                    character_id=ctx.character_id,
                    account_id=ctx.account_id,
                    tags=list(diff.get("tags") or []),
                )
            )
        self._last_error = None
        return items

    def health(self) -> PluginHealth:
        return PluginHealth(
            plugin_id=self.meta.id,
            domain="observation",
            enabled=True,
            status="degraded" if self._last_error else "ready",
            reason="collect_warning" if self._last_error else "",
            last_error=self._last_error,
            checked_at=time.time(),
        )
