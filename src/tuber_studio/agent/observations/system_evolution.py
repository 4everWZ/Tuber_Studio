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
from ...core.observations import ObservationContext, ObservationItem, OwnerExperience, SurfacePolicy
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
        label = mapping.get(key, default_label)
        if label and label not in labels:
            labels.append(label)
    return "、".join(labels[:4]) or default_label


_MODEL_LANES = {"foreground": "前台推理", "text": "对话和后台文本"}


def _model_states(snapshot):
    if "models" in snapshot:
        return snapshot["models"]
    # Migrate the old single display name without retaining it in the next snapshot.
    name = str(snapshot.get("model_display_name") or "").strip()
    return {"foreground": {"fingerprint": content_hash(name)}} if name else {}


def _deployment(omni) -> str:
    return content_hash(str(omni.get("base_url") or "").strip().rstrip("/"))


def _model_snapshot(previous, raw, omni):
    prior = _model_states(previous)
    states = dict(prior)
    deployment = _deployment(omni)
    names = {
        "foreground": raw.get("model_display_name") or omni.get("model"),
        "text": omni.get("responses_model"),
    }
    for lane, name in names.items():
        if not str(name or "").strip():
            continue
        fingerprint = content_hash(str(name).strip())
        old = prior.get(lane, {})
        same = old.get("fingerprint") == fingerprint and old.get("deployment", deployment) == deployment
        signal = (raw.get("model_signals") or {}).get(lane) or {}
        state = {
            "fingerprint": fingerprint,
            "deployment": deployment,
            "previous": old.get("previous") if same else old.get("fingerprint"),
            "previous_deployment": old.get("previous_deployment") if same else old.get("deployment", deployment),
            "reachable": old.get("reachable") if same else None,
            "generated": bool(same and old.get("generated")) or signal.get("generated") is True,
            "revision": old.get("revision", 0),
            "epoch": old.get("epoch", 0) + int(bool(old) and not same),
        }
        if isinstance(signal.get("reachable"), bool):
            state["reachable"] = signal["reachable"]
        if state != old and state["previous"]:
            state["revision"] += 1
        states[lane] = state
    return states


def _model_diffs(previous, current):
    prior = _model_states(previous)
    for lane, state in _model_states(current).items():
        old = prior.get(lane)
        if not old or state == old:
            continue
        model_changed = old["fingerprint"] != state["fingerprint"]
        moved = old.get("deployment", state.get("deployment")) != state.get("deployment")
        changed = model_changed or moved
        # Baseline health and routine calls do not constitute an upgrade.
        if not changed and not state.get("previous"):
            continue
        restored = (changed and state["fingerprint"] == old.get("previous")
                    and old.get("previous_deployment", state.get("deployment")) == state.get("deployment"))
        label = _MODEL_LANES[lane]
        facts = []
        evidence = {"lane": lane, "epoch": state.get("epoch", 0)}
        if changed:
            evidence["configuration"] = "restored" if restored else "changed"
            subject = "模型设置" if model_changed else "接入点"
            if restored:
                facts.append(f"刚换上的{label}{subject}已撤回，现在切回了更换前的那套。")
                if old.get("reachable") is False:
                    evidence["previous_probe_failed"] = True
                    facts.append("刚撤回的那套没通过连接检查。")
                facts.append("记录里没有写谁决定切回、出于什么原因。")
            else:
                facts.append(f"我的{label}{subject}换了。")
        reachable = state.get("reachable")
        if reachable is not None and (changed or reachable != old.get("reachable")):
            evidence["reachable"] = reachable
            facts.append(f"切换后，当前这套{label}设置的连接检查" + ("通过了。" if reachable else "没通过。"))
        if state.get("generated") and (changed or not old.get("generated")):
            evidence["generated"] = True
            facts.append(f"这套{label}设置下，已有一次实际生成返回了内容。")
        if not facts:
            continue
        if changed:
            title = "设置已切回" if restored else "设置有变"
        else:
            title = "已返回生成内容" if "generated" in evidence else "连接检查有结果了"
        yield {
            "change_key": f"model:{lane}:{state.get('revision', 0)}",
            "scope": "owner" if restored or moved or "generated" in evidence or "reachable" in evidence else "public",
            "title": f"{label}模型{title}",
            "plain_fact": "".join(facts),
            "evidence": evidence,
            "self_relevance": 0.75,
            "novelty": 0.75,
            "surface_policy": "digest_only",
            "tags": ["model_change"],
        }


def _verification_stage(events: list[dict[str, Any]]) -> str:
    """Only live evidence within the requested time window can support a claim."""
    if any(event.get("generated") is True for event in events):
        return "还没有拿同一道题对照两套设置的输出和耗时。"
    if not any("reachable" in event for event in events):
        return "目前只确认了设置变化，连接和生成都还没有实测结果，效果和速度未知。"
    return "当前设置还没有成功生成的记录，实际效果和速度未知。"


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
                "plain_fact": "画日常图时参考当前造型的选项打开了，可以拿发色和衣服细节对照。",
                "self_relevance": 0.78,
                "novelty": 0.80,
                "surface_policy": "proactive_eligible",
                "tags": ["visual_anchor", "embodiment"],
            }
        )

    diffs.extend(_model_diffs(prev_snapshot, curr_snapshot))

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
                "plain_fact": f"我的工坊里打开了「{friendly}」的开关。"[:600],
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
                "title": f"新装了「{friendly}」通道"[:120],
                "plain_fact": f"我的工坊里多了「{friendly}」的入口。"[:600],
                "self_relevance": 0.74,
                "novelty": 0.72,
                "surface_policy": "digest_only",
                "tags": ["channel"],
            }
        )

    return diffs


class SystemEvolutionPlugin:
    """Collect sanitized capability changes and owner-only trial evidence."""

    meta = PluginMeta(
        id="system_evolution",
        domain="observation",
        name="自身成长与能力演化",
        description="追踪衣橱、模型与工坊能力变化，并在首次建立基线后把真实升级翻译为自然第一人称事实。",
        default_enabled=True,
        capabilities=["system_evolution", "milestones", "owner_experiences", "capture_capabilities", "image_trials"],
        origin="builtin",
    )

    def __init__(
        self,
        *,
        ledger: ObservationLedger | None = None,
        store: Any = None,
        settings: Any = None,
        runtime_snapshot_provider: Callable[[], dict[str, Any]] | None = None,
        image_trials_provider: Callable[[], Any] | None = None,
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
        self._image_trials_provider = image_trials_provider
        self._milestones_path = milestones_path or _DEFAULT_MILESTONES_PATH
        self._last_error: str | None = None

    def _build_snapshot(
        self, ctx: ObservationContext, milestones: dict[str, dict[str, Any]], previous: dict[str, Any],
        *, models_only: bool = False,
    ) -> dict[str, Any]:
        raw = self._snapshot_provider() if callable(self._snapshot_provider) else {}
        if not isinstance(raw, dict):
            raw = {}
        omni = getattr(self._settings, "data", {}).get("omni", {}) if self._settings is not None else {}
        models = _model_snapshot(previous, raw, omni)
        if models_only:
            # Leave wardrobe, milestones and plugin transitions for the normal heartbeat.
            baseline = {**previous, "models": models}
            baseline.pop("model_display_name", None)
            return baseline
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
            "models": models,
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

    def owner_experiences(self, ctx: ObservationContext) -> list[OwnerExperience]:
        """Read only current, unarchived evidence for this exact persona and account."""
        policy = observation_policy(self._store)
        if not policy.enabled or not policy.system_evolution_enabled or self._ledger is None:
            return []
        records = self._ledger.query_owner(
            character_id=ctx.character_id, account_id=ctx.account_id, kinds=["system_evolution"], limit=48,
        )
        current = self._ledger.get_evolution_snapshot(f"{ctx.character_id}:{ctx.account_id}") or {}
        states = _model_states(current)
        omni = getattr(self._settings, "data", {}).get("omni", {})
        # Settings may have changed while collection was disabled. Never carry old trials forward.
        active = _model_snapshot(current, {}, omni) if omni else states
        records = [row for row in records if row["character_id"] == ctx.character_id
                   and row["account_id"] == ctx.account_id and row["source_plugin_id"] == self.meta.id
                   and row["occurred_at"] <= ctx.now_ts]
        facts = []
        seen = set()
        for row in records:
            evidence = row["evidence"]
            lane = evidence.get("lane")
            fact = row["plain_fact"]
            if lane:
                if lane not in active or "epoch" not in evidence or evidence["epoch"] != active[lane].get("epoch"):
                    continue
                if evidence.get("configuration") == "restored":
                    kind = "rollback"
                elif evidence.get("generated"):
                    kind = "trial"
                elif "reachable" in evidence:
                    kind = "probe"
                else:
                    kind = "configuration"
                if (lane, kind) in seen:
                    continue
                if not any(previous == lane for previous, _ in seen):
                    events = (item["evidence"] for item in records)
                    fact += _verification_stage([
                        event for event in events
                        if event.get("lane") == lane and event.get("epoch") == evidence["epoch"]
                    ])
                seen.add((lane, kind))
            elif evidence.get("capability"):
                kind = "capability"
            else:
                # Legacy records can contain conclusions inferred from a version alone.
                continue
            facts.append(OwnerExperience(
                source_id=row["id"], occurred_at=row["occurred_at"], kind=kind, fact=fact,
            ))
        if ctx.account_id and self._image_trials_provider is not None:
            trials = self._image_trials_provider()
            if trials is not None:
                facts.extend(trials.owner_experiences(ctx))
        return facts

    def capture_capabilities(self, ctx: ObservationContext) -> None:
        if self._ledger is not None:
            self._ledger.record_many(self._collect(ctx, models_only=True))

    async def collect(self, ctx: ObservationContext) -> list[ObservationItem]:
        return self._collect(ctx)

    def _collect(self, ctx: ObservationContext, *, models_only: bool = False) -> list[ObservationItem]:
        policy = observation_policy(self._store)
        if not policy.enabled or not policy.system_evolution_enabled:
            return []
        scope_key = (
            f"{ctx.character_id}:{ctx.account_id}" if (ctx.character_id or ctx.account_id) else "global"
        )
        if self._ledger is None:
            return []
        prev_snapshot = self._ledger.get_evolution_snapshot(scope_key)
        models_only = models_only and prev_snapshot is not None
        milestones = {} if models_only else _load_milestones(self._milestones_path)
        curr_snapshot = self._build_snapshot(ctx, milestones, prev_snapshot or {}, models_only=models_only)
        if prev_snapshot is None:
            self._ledger.save_evolution_snapshot(scope_key, curr_snapshot, updated_at=ctx.now_ts)
            return []
        if prev_snapshot == curr_snapshot:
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
                    evidence={
                        "change_key": diff["change_key"],
                        **diff.get("evidence", {"capability": True}),
                        **({"public_upgrade": True} if diff["scope"] == "public"
                           and surface_policy == "proactive_eligible" else {}),
                    },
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
