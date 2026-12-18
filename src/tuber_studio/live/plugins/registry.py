"""Live plugin registry with two-layer mutex validation, slot switching, rotation, and event dispatch."""

from __future__ import annotations

import inspect
import time
from collections.abc import Callable
from copy import deepcopy
from typing import Any

from ...core.control_plane import merge_effective_dict
from ...core.live_plugins import (
    GiftResolution,
    LivePlugin,
    LivePluginSessionConfig,
    LiveSessionHost,
    LiveSourceProof,
    LiveSourceValidator,
    MutexConflictItem,
    MutexValidationResult,
    PluginEventOutcome,
    PluginManifest,
    PluginSlot,
    RotationTrigger,
)
from ...core.plugins import PluginDomain, PluginHealth, PluginHealthStatus, PluginMeta, PluginRegistry


async def _maybe_await(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


def _dedupe(items: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        text = str(item).strip()
        if text and text not in seen:
            seen.add(text)
            out.append(text)
    return out


class LivePluginRegistry:
    """Manages registered LivePlugin instances, two-layer mutex validation, and runtime dispatch."""

    STORE_KEY = "live_plugin_config"

    def __init__(
        self,
        store: Any,
        *,
        override_provider: Callable[[], dict[str, Any]] | None = None,
    ) -> None:
        self.store = store
        self._override_provider = override_provider
        self._plugins: dict[str, LivePlugin] = {}
        self._runtime_active_slots: dict[str, str] = {}
        self._last_rotation_at: float = time.monotonic()
        self._action_receipts: dict[tuple[str, str, str], dict[str, Any]] = {}
        self._source_validators = PluginRegistry("live")

    def register(self, plugin: LivePlugin, *, replace: bool = False) -> PluginManifest:
        """Register a LivePlugin instance after validating its PluginManifest."""
        manifest = PluginManifest.model_validate(plugin.manifest)
        if manifest.id in self._plugins and not replace:
            raise ValueError(f"插件已注册: {manifest.id}")
        self._plugins[manifest.id] = plugin
        if isinstance(plugin, LiveSourceValidator):
            self._source_validators.register(plugin, replace=replace)
        elif replace:
            self._source_validators.unregister(manifest.id)
        return manifest

    def unregister(self, plugin_id: str) -> bool:
        """Unregister a plugin by id; returns True if it existed."""
        removed = self._plugins.pop(plugin_id, None) is not None
        self._source_validators.unregister(plugin_id)
        if removed:
            for slot, pid in list(self._runtime_active_slots.items()):
                if pid == plugin_id:
                    self._runtime_active_slots.pop(slot, None)
        return removed

    def get(self, plugin_id: str) -> LivePlugin | None:
        return self._plugins.get(plugin_id)

    def validate_source_proofs(self, host: LiveSessionHost, proofs: list[Any]) -> bool:
        """Check only the issuers actually named by the event's source proofs."""
        enabled = set(self.config().enabled_plugins)
        for raw in proofs:
            try:
                proof = LiveSourceProof.model_validate(raw)
            except ValueError:
                return False
            plugin = self._source_validators.get(proof.plugin_id)
            if plugin is None or proof.plugin_id not in enabled:
                return False
            result = self._source_validators.run_isolated(
                proof.plugin_id, plugin.validate_source_proof, host, proof.digest, timeout_seconds=5.0,
            )
            if (not result.ok or result.result is not True
                    or self.get(proof.plugin_id) is not plugin
                    or proof.plugin_id not in self.config().enabled_plugins):
                return False
        return True

    def list_manifests(self) -> list[PluginManifest]:
        return [PluginManifest.model_validate(plugin.manifest) for plugin in self._plugins.values()]

    def list_plugin_meta(self) -> list[PluginMeta]:
        """Return unified L0 PluginMeta objects for all registered live plugins."""
        return [manifest.to_plugin_meta() for manifest in self.list_manifests()]

    def health_snapshot(self, host: LiveSessionHost | None = None) -> list[PluginHealth]:
        """Return unified PluginHealth snapshots for all registered live plugins."""
        cfg = self.config()
        enabled_set = set(cfg.enabled_plugins)
        validation_health = {item.plugin_id: item for item in self._source_validators.list_health()}
        now = time.time()
        snapshots: list[PluginHealth] = []
        for pid, plugin in self._plugins.items():
            enabled = pid in enabled_set
            if not enabled:
                snapshots.append(
                    PluginHealth(
                        plugin_id=pid,
                        domain="live",
                        enabled=False,
                        status="disabled",
                        reason="disabled",
                        checked_at=now,
                    )
                )
                continue
            status: PluginHealthStatus = "ready"
            reason = ""
            last_error: str | None = None
            if host is not None:
                try:
                    active = bool(plugin.is_active(host))
                    plugin.status(host)
                    reason = "active" if active else ""
                except Exception as exc:
                    status = "error"
                    reason = type(exc).__name__
                    last_error = f"{type(exc).__name__}: {exc}"
            source_health = validation_health.get(pid)
            if source_health is not None and source_health.status == "degraded":
                status, reason, last_error = source_health.status, source_health.reason, source_health.last_error
            snapshots.append(
                PluginHealth(
                    plugin_id=pid,
                    domain="live",
                    enabled=True,
                    status=status,
                    reason=reason,
                    last_error=last_error,
                    checked_at=now,
                )
            )
        return snapshots

    def default_config(self) -> LivePluginSessionConfig:
        """Compute default plugin configuration from registered plugin manifests."""
        enabled: list[str] = []
        active_slots: dict[str, str] = {}
        rotation_pool: list[str] = []
        for pid, plugin in self._plugins.items():
            manifest = plugin.manifest
            if manifest.default_enabled:
                enabled.append(pid)
                for slot in manifest.exclusive_slots:
                    if slot != "none" and slot not in active_slots:
                        active_slots[slot] = pid
                if manifest.can_rotate and manifest.category in {"game", "show"}:
                    rotation_pool.append(pid)
        return LivePluginSessionConfig(
            enabled_plugins=enabled,
            active_slot_plugins=active_slots,
            rotation_enabled=False,
            rotation_pool=rotation_pool,
            rotation_trigger="manual",
            rotation_interval_minutes=20,
            plugin_settings={},
        )

    def base_config(self) -> LivePluginSessionConfig:
        raw = self.store.get(self.STORE_KEY) if self.store is not None else None
        defaults = self.default_config().model_dump()
        if not isinstance(raw, dict) or not raw:
            return LivePluginSessionConfig.model_validate(defaults)
        merged = merge_effective_dict(defaults, raw)
        # Preserve explicit empty lists when operator saved them intentionally.
        if "enabled_plugins" in raw:
            merged["enabled_plugins"] = list(raw["enabled_plugins"])
        if "rotation_pool" in raw:
            merged["rotation_pool"] = list(raw["rotation_pool"])
        if "active_slot_plugins" in raw and isinstance(raw["active_slot_plugins"], dict):
            merged["active_slot_plugins"] = dict(raw["active_slot_plugins"])
        try:
            return LivePluginSessionConfig.model_validate(merged)
        except Exception:
            return LivePluginSessionConfig.model_validate(defaults)

    def config(self) -> LivePluginSessionConfig:
        base = self.base_config()
        ov_root = self._override_provider() if self._override_provider else {}
        plugin_ov = ov_root.get("plugins") if isinstance(ov_root, dict) else None
        merged = base.model_dump()
        if isinstance(plugin_ov, dict) and plugin_ov:
            merged = merge_effective_dict(merged, plugin_ov)
            for list_key in ("enabled_plugins", "rotation_pool"):
                if list_key in plugin_ov and isinstance(plugin_ov[list_key], list):
                    merged[list_key] = list(plugin_ov[list_key])
            if "active_slot_plugins" in plugin_ov and isinstance(plugin_ov["active_slot_plugins"], dict):
                merged["active_slot_plugins"] = dict(plugin_ov["active_slot_plugins"])
        if self._runtime_active_slots:
            slots = dict(merged.get("active_slot_plugins") or {})
            for slot, pid in self._runtime_active_slots.items():
                if pid in merged.get("enabled_plugins", []):
                    slots[slot] = pid
            merged["active_slot_plugins"] = slots
        try:
            return LivePluginSessionConfig.model_validate(merged)
        except Exception:
            return base

    def runtime_exclusive_conflicts(self, host: LiveSessionHost) -> list[MutexConflictItem]:
        """Layer-2 check: ensure at most one plugin per exclusive slot reports active at runtime."""
        conflicts: list[MutexConflictItem] = []
        active_by_slot: dict[str, list[str]] = {}
        for pid, plugin in self._plugins.items():
            try:
                active = bool(plugin.is_active(host))
            except Exception:
                active = False
            if not active:
                continue
            for slot in plugin.manifest.exclusive_slots:
                if slot == "none":
                    continue
                active_by_slot.setdefault(slot, []).append(pid)

        for slot, pids in active_by_slot.items():
            if len(pids) > 1:
                primary = pids[0]
                for other in pids[1:]:
                    conflicts.append(
                        MutexConflictItem(
                            layer="runtime",
                            kind="exclusive_slot",
                            plugin_id=primary,
                            other_plugin_id=other,
                            slot=slot,  # type: ignore[arg-type]
                            reason=f"运行时互斥槽位 {slot} 同时存在多个活跃插件：{primary} 与 {other}",
                        )
                    )
        return conflicts

    def validate_configuration(
        self,
        cfg: LivePluginSessionConfig | dict[str, Any],
        *,
        host: LiveSessionHost | None = None,
    ) -> MutexValidationResult:
        """Two-layer mutex validation: config-time constraints + runtime exclusive slot checks."""
        model = (
            cfg
            if isinstance(cfg, LivePluginSessionConfig)
            else LivePluginSessionConfig.model_validate(cfg)
        )
        enabled = _dedupe(list(model.enabled_plugins))
        rotation_pool = _dedupe(list(model.rotation_pool))
        active_slots = {str(k): str(v) for k, v in model.active_slot_plugins.items() if v}
        normalized = model.model_copy(
            update={
                "enabled_plugins": enabled,
                "rotation_pool": rotation_pool,
                "active_slot_plugins": active_slots,
            }
        )

        conflicts: list[MutexConflictItem] = []
        warnings: list[str] = []
        enabled_set = set(enabled)

        # 1. Unknown plugins in enabled_plugins, rotation_pool, or active_slot_plugins
        for pid in enabled:
            if pid not in self._plugins:
                conflicts.append(
                    MutexConflictItem(
                        layer="config",
                        kind="unknown_plugin",
                        plugin_id=pid,
                        reason=f"未知插件: {pid}",
                    )
                )
        for pid in rotation_pool:
            if pid not in self._plugins:
                conflicts.append(
                    MutexConflictItem(
                        layer="config",
                        kind="unknown_plugin",
                        plugin_id=pid,
                        reason=f"轮播池包含未知插件: {pid}",
                    )
                )
            elif pid not in enabled_set:
                conflicts.append(
                    MutexConflictItem(
                        layer="config",
                        kind="missing_requirement",
                        plugin_id=pid,
                        reason=f"轮播池插件 {pid} 未在 enabled_plugins 中启用",
                    )
                )
            else:
                manifest = self._plugins[pid].manifest
                if not manifest.can_rotate:
                    conflicts.append(
                        MutexConflictItem(
                            layer="config",
                            kind="slot_not_rotatable",
                            plugin_id=pid,
                            reason=f"插件 {manifest.name} 不支持轮播（can_rotate=false）",
                        )
                    )

        known_enabled = [pid for pid in enabled if pid in self._plugins]

        # 2. Missing requirements
        for pid in known_enabled:
            manifest = self._plugins[pid].manifest
            for req in manifest.requires:
                if req not in enabled_set:
                    conflicts.append(
                        MutexConflictItem(
                            layer="config",
                            kind="missing_requirement",
                            plugin_id=pid,
                            other_plugin_id=req,
                            reason=f"插件 {manifest.name} 依赖前置插件 {req}",
                        )
                    )

        # 3. Pairwise conflicts_with and config_mutex_groups
        seen_pairs: set[tuple[str, str, str]] = set()
        for idx, pid_a in enumerate(known_enabled):
            man_a = self._plugins[pid_a].manifest
            for pid_b in known_enabled[idx + 1 :]:
                man_b = self._plugins[pid_b].manifest
                if pid_b in man_a.conflicts_with or pid_a in man_b.conflicts_with:
                    pair_key = ("conflicts_with", min(pid_a, pid_b), max(pid_a, pid_b))
                    if pair_key not in seen_pairs:
                        seen_pairs.add(pair_key)
                        conflicts.append(
                            MutexConflictItem(
                                layer="config",
                                kind="conflicts_with",
                                plugin_id=pid_a,
                                other_plugin_id=pid_b,
                                reason=f"插件 {man_a.name} 与 {man_b.name} 配置互斥（conflicts_with）",
                            )
                        )
                shared_groups = sorted(set(man_a.config_mutex_groups) & set(man_b.config_mutex_groups))
                for group in shared_groups:
                    conflicts.append(
                        MutexConflictItem(
                            layer="config",
                            kind="mutex_group",
                            plugin_id=pid_a,
                            other_plugin_id=pid_b,
                            mutex_group=group,
                            reason=f"插件 {man_a.name} 与 {man_b.name} 同属互斥组 {group}",
                        )
                    )

        # 4. Non-rotatable exclusive slot clash in enabled_plugins
        slot_members: dict[str, list[str]] = {}
        for pid in known_enabled:
            for slot in self._plugins[pid].manifest.exclusive_slots:
                if slot != "none":
                    slot_members.setdefault(slot, []).append(pid)

        for slot, members in slot_members.items():
            if len(members) > 1:
                non_rotatable = [pid for pid in members if not self._plugins[pid].manifest.can_rotate]
                if non_rotatable:
                    for pid in non_rotatable:
                        others = [m for m in members if m != pid]
                        conflicts.append(
                            MutexConflictItem(
                                layer="config",
                                kind="slot_not_rotatable",
                                plugin_id=pid,
                                other_plugin_id=others[0],
                                slot=slot,  # type: ignore[arg-type]
                                reason=(
                                    f"槽位 {slot} 中的插件 {self._plugins[pid].manifest.name} 不支持轮播，"
                                    f"不能与 {others[0]} 同时启用"
                                ),
                            )
                        )

        # 5. active_slot_plugins coherence
        for slot, pid in active_slots.items():
            if pid not in self._plugins:
                conflicts.append(
                    MutexConflictItem(
                        layer="config",
                        kind="unknown_plugin",
                        plugin_id=pid,
                        slot=slot if slot in {"stage_activity", "canvas_overlay", "audio_stage", "none"} else None,
                        reason=f"槽位 {slot} 指定了未知插件 {pid}",
                    )
                )
            elif pid not in enabled_set:
                conflicts.append(
                    MutexConflictItem(
                        layer="config",
                        kind="missing_requirement",
                        plugin_id=pid,
                        slot=slot if slot in {"stage_activity", "canvas_overlay", "audio_stage", "none"} else None,
                        reason=f"槽位 {slot} 的插件 {pid} 未启用",
                    )
                )
            elif slot not in self._plugins[pid].manifest.exclusive_slots:
                conflicts.append(
                    MutexConflictItem(
                        layer="config",
                        kind="exclusive_slot",
                        plugin_id=pid,
                        slot=slot if slot in {"stage_activity", "canvas_overlay", "audio_stage", "none"} else None,
                        reason=f"插件 {pid} 不支持挂载到槽位 {slot}",
                    )
                )

        # 6. Layer 2: runtime exclusive_slots active conflict check
        if host is not None:
            conflicts.extend(self.runtime_exclusive_conflicts(host))

        if model.rotation_enabled and len(rotation_pool) < 2:
            warnings.append("轮播池少于 2 个插件，将保持当前插件运行")

        return MutexValidationResult(
            valid=len(conflicts) == 0,
            conflicts=conflicts,
            warnings=warnings,
            normalized_config=normalized,
        )

    def save_config(
        self,
        cfg: LivePluginSessionConfig | dict[str, Any],
        *,
        host: LiveSessionHost | None = None,
    ) -> LivePluginSessionConfig:
        validation = self.validate_configuration(cfg, host=host)
        if not validation.valid or validation.normalized_config is None:
            reasons = "；".join(item.reason for item in validation.conflicts)
            raise ValueError(f"插件配置互斥校验失败: {reasons}")
        dumped = validation.normalized_config.model_dump()
        if self.store is not None:
            self.store.set(self.STORE_KEY, dumped)
        for slot, pid in validation.normalized_config.active_slot_plugins.items():
            self._runtime_active_slots[slot] = pid
        return self.config()

    def clear_runtime_slots(self) -> None:
        self._runtime_active_slots.clear()

    def list_plugins(self, host: LiveSessionHost | None = None) -> list[dict[str, Any]]:
        cfg = self.config()
        enabled_set = set(cfg.enabled_plugins)
        active_slot_values = set(cfg.active_slot_plugins.values())
        items: list[dict[str, Any]] = []
        for pid, plugin in self._plugins.items():
            manifest = PluginManifest.model_validate(plugin.manifest)
            runtime_active = False
            blocking = False
            status_payload: dict[str, Any] = {}
            if host is not None:
                try:
                    runtime_active = bool(plugin.is_active(host))
                except Exception:
                    runtime_active = False
                try:
                    blocking = bool(plugin.has_blocking_task(host))
                except Exception:
                    blocking = False
                try:
                    status_payload = dict(plugin.status(host) or {})
                except Exception:
                    status_payload = {}
            items.append(
                {
                    "manifest": manifest.model_dump(),
                    "enabled": pid in enabled_set,
                    "selected_in_slot": pid in active_slot_values,
                    "active": runtime_active,
                    "blocking": blocking,
                    "status": status_payload,
                }
            )
        return items

    async def switch_slot_plugin(
        self,
        host: LiveSessionHost,
        slot: PluginSlot,
        plugin_id: str,
        *,
        force: bool = False,
    ) -> dict[str, Any]:
        """Atomically switch the active plugin occupying an exclusive slot."""
        if host.state == "winding_down":
            raise ValueError("直播正在收尾下播，不能切换或开启新节目")
        plugin = self.get(plugin_id)
        if plugin is None:
            raise ValueError(f"未知插件: {plugin_id}")
        cfg = self.config()
        if plugin_id not in cfg.enabled_plugins:
            raise ValueError(f"插件 {plugin.manifest.name} 未启用")
        if slot not in plugin.manifest.exclusive_slots:
            raise ValueError(f"插件 {plugin.manifest.name} 不属于互斥槽位 {slot}")

        candidates_to_deactivate: list[str] = []
        current_slot_pid = cfg.active_slot_plugins.get(slot)
        if current_slot_pid and current_slot_pid != plugin_id:
            candidates_to_deactivate.append(current_slot_pid)
        for pid, other in self._plugins.items():
            if pid == plugin_id or pid in candidates_to_deactivate:
                continue
            if slot in other.manifest.exclusive_slots:
                try:
                    if other.is_active(host):
                        candidates_to_deactivate.append(pid)
                except Exception:
                    pass

        for other_pid in candidates_to_deactivate:
            other = self._plugins.get(other_pid)
            if other is None:
                continue
            if other.has_blocking_task(host) and not force:
                raise ValueError(
                    f"当前活跃插件 {other.manifest.name} 正在进行阻塞任务，请等待回合结束或强制切换"
                )

        deactivated: list[str] = []
        for other_pid in candidates_to_deactivate:
            other = self._plugins.get(other_pid)
            if other is not None:
                await _maybe_await(other.on_deactivate(host, graceful=not force))
                deactivated.append(other_pid)

        self._runtime_active_slots[slot] = plugin_id
        if self._override_provider is None or not (self._override_provider() or {}):
            base = self.base_config()
            updated_slots = dict(base.active_slot_plugins)
            updated_slots[slot] = plugin_id
            if self.store is not None:
                self.store.set(self.STORE_KEY, base.model_copy(update={"active_slot_plugins": updated_slots}).model_dump())

        activation_result = await _maybe_await(plugin.on_activate(host))
        record_milestone = getattr(host, "record_milestone", None)
        if callable(record_milestone):
            record_milestone("plugin_switch", f"切换舞台插件为 {plugin.manifest.name}")
        return {
            "switched": True,
            "slot": slot,
            "plugin_id": plugin_id,
            "deactivated": deactivated,
            "result": activation_result,
        }

    async def activate_plugin(
        self,
        host: LiveSessionHost,
        plugin_id: str,
        *,
        force: bool = False,
    ) -> dict[str, Any]:
        """Activate a plugin, validating config mutex and enforcing runtime exclusive slots."""
        if host.state == "winding_down":
            raise ValueError("直播正在收尾下播，不能激活新插件或节目")
        plugin = self.get(plugin_id)
        if plugin is None:
            raise ValueError(f"未知插件: {plugin_id}")

        cfg = self.config()
        if plugin_id not in cfg.enabled_plugins:
            candidate = cfg.model_copy(update={"enabled_plugins": [*cfg.enabled_plugins, plugin_id]})
            validation = self.validate_configuration(candidate)
            if not validation.valid:
                reasons = "；".join(item.reason for item in validation.conflicts)
                raise ValueError(f"无法启用插件 {plugin.manifest.name}: {reasons}")
            self.save_config(candidate)

        slots = [slot for slot in plugin.manifest.exclusive_slots if slot != "none"]
        if slots:
            return await self.switch_slot_plugin(host, slots[0], plugin_id, force=force)

        result = await _maybe_await(plugin.on_activate(host))
        return {"switched": False, "slot": None, "plugin_id": plugin_id, "result": result}

    async def maybe_rotate(
        self,
        host: LiveSessionHost,
        *,
        trigger: RotationTrigger = "duration",
        now: float | None = None,
        target_plugin_id: str | None = None,
    ) -> dict[str, Any] | None:
        """Rotate stage_activity plugin when rotation is enabled and no blocking task holds the slot."""
        if host.state in {"stopped", "winding_down"}:
            return None
        cfg = self.config()
        now_ts = time.monotonic() if now is None else float(now)

        if target_plugin_id is None:
            if not cfg.rotation_enabled:
                return None
            if trigger == "duration":
                interval_sec = max(60.0, float(cfg.rotation_interval_minutes) * 60.0)
                if (now_ts - self._last_rotation_at) < interval_sec:
                    return None
            pool = [
                pid
                for pid in cfg.rotation_pool
                if pid in cfg.enabled_plugins
                and (p := self.get(pid)) is not None
                and p.manifest.can_rotate
                and "stage_activity" in p.manifest.exclusive_slots
            ]
            if len(pool) < 2:
                return None
            current_pid = cfg.active_slot_plugins.get("stage_activity")
            if current_pid in pool:
                nxt_idx = (pool.index(current_pid) + 1) % len(pool)
                target_plugin_id = pool[nxt_idx]
            else:
                target_plugin_id = pool[0]

        current_pid = cfg.active_slot_plugins.get("stage_activity")
        if current_pid and current_pid != target_plugin_id:
            current_plugin = self.get(current_pid)
            if current_plugin is not None and current_plugin.has_blocking_task(host):
                return {"rotated": False, "deferred": True, "blocking_plugin_id": current_pid}

        res = await self.switch_slot_plugin(host, "stage_activity", target_plugin_id, force=False)
        self._last_rotation_at = now_ts
        return {"rotated": True, **res}

    async def dispatch_event(
        self,
        host: LiveSessionHost,
        event: Any,
        *,
        gift_resolution: GiftResolution | None = None,
    ) -> list[PluginEventOutcome]:
        """Dispatch an incoming event across enabled plugins (active slot holders first)."""
        cfg = self.config()
        enabled = [pid for pid in cfg.enabled_plugins if pid in self._plugins]
        if not enabled:
            return []

        active_priority: list[str] = []
        for pid in enabled:
            plugin = self._plugins[pid]
            is_slot_holder = pid in cfg.active_slot_plugins.values()
            try:
                is_live = bool(plugin.is_active(host))
            except Exception:
                is_live = False
            if is_live or is_slot_holder:
                active_priority.append(pid)

        ordered_ids = active_priority + [pid for pid in enabled if pid not in active_priority]
        outcomes: list[PluginEventOutcome] = []
        for pid in ordered_ids:
            plugin = self._plugins[pid]
            raw = await _maybe_await(plugin.on_event(host, event, gift_resolution))
            if raw is None:
                continue
            outcome = (
                raw
                if isinstance(raw, PluginEventOutcome)
                else PluginEventOutcome.model_validate(raw)
            )
            outcomes.append(outcome)
            # Keep active slot tracking synchronized when an event activates a slot plugin.
            for slot in plugin.manifest.exclusive_slots:
                if slot != "none" and plugin.is_active(host):
                    self._runtime_active_slots[slot] = pid
            if outcome.suppress_further_dispatch:
                break
        return outcomes

    async def tick_plugins(
        self,
        host: LiveSessionHost,
        *,
        now: float | None = None,
    ) -> list[dict[str, Any]]:
        """Run periodic on_tick hooks for enabled plugins and optional duration rotation."""
        cfg = self.config()
        results: list[dict[str, Any]] = []
        for pid in cfg.enabled_plugins:
            plugin = self._plugins.get(pid)
            if plugin is None or not hasattr(plugin, "on_tick"):
                continue
            res = await _maybe_await(plugin.on_tick(host, now=now))
            if res:
                results.append({"plugin_id": pid, **dict(res)})
        if cfg.rotation_enabled and cfg.rotation_trigger == "duration":
            rot = await self.maybe_rotate(host, trigger="duration", now=now)
            if rot:
                results.append({"plugin_id": "rotation", **rot})
        return results

    async def execute_plugin_action(
        self,
        host: LiveSessionHost,
        plugin_id: str,
        action: str,
        params: dict[str, Any] | None = None,
        *,
        request_id: str | None = None,
    ) -> dict[str, Any]:
        """Execute a declarative plugin action with optional idempotency request_id."""
        if request_id:
            cache_key = (plugin_id, action, request_id)
            if cache_key in self._action_receipts:
                return deepcopy(self._action_receipts[cache_key])

        plugin = self.get(plugin_id)
        if plugin is None:
            raise ValueError(f"未知插件: {plugin_id}")
        cfg = self.config()
        if plugin_id not in cfg.enabled_plugins:
            raise ValueError(f"插件 {plugin.manifest.name} 未启用")

        stopping_actions = {"stop", "stop_round", "reveal", "cancel", "give_hint", "hint"}
        if host.state == "winding_down" and action not in stopping_actions:
            raise ValueError("直播正在收尾下播，不再启动新的插件动作")
        if action not in stopping_actions:
            for slot in plugin.manifest.exclusive_slots:
                if slot == "none":
                    continue
                for other_pid, other in self._plugins.items():
                    if other_pid == plugin_id or slot not in other.manifest.exclusive_slots:
                        continue
                    if other.has_blocking_task(host):
                        raise ValueError(
                            f"当前活跃插件 {other.manifest.name} 正在占用槽位 {slot}，请先结束当前回合或切换插件"
                        )

        result = await _maybe_await(plugin.execute_action(host, action, dict(params or {})))
        payload = dict(result or {})
        if request_id:
            if len(self._action_receipts) >= 256:
                self._action_receipts.pop(next(iter(self._action_receipts)))
            self._action_receipts[(plugin_id, action, request_id)] = deepcopy(payload)
        return payload

    def has_blocking_tasks(self, host: LiveSessionHost) -> list[dict[str, Any]]:
        """Return blocking tasks from enabled/active plugins for graceful wind-down."""
        blocking: list[dict[str, Any]] = []
        cfg = self.config()
        candidates = set(cfg.enabled_plugins) | set(cfg.active_slot_plugins.values())
        for pid, plugin in self._plugins.items():
            if pid not in candidates and not plugin.is_active(host):
                continue
            try:
                is_blocking = bool(plugin.has_blocking_task(host))
            except Exception:
                is_blocking = False
            if is_blocking:
                blocking.append(
                    {
                        "kind": "plugin",
                        "id": pid,
                        "name": plugin.manifest.name,
                        "boundary": plugin.manifest.graceful_boundary,
                    }
                )
        return blocking

    def available_chat_games(self, host: LiveSessionHost | None = None) -> list[dict[str, Any]]:
        """Discover enabled game/show plugins dynamically without hardcoded lists."""
        cfg = self.config()
        enabled_set = set(cfg.enabled_plugins)
        items: list[dict[str, Any]] = []
        for pid, plugin in self._plugins.items():
            if pid not in enabled_set:
                continue
            man = plugin.manifest
            if man.category not in {"game", "show"}:
                continue
            active = False
            if host is not None:
                try:
                    active = bool(plugin.is_active(host))
                except Exception:
                    active = False
            items.append(
                {
                    "id": man.id,
                    "name": man.name,
                    "category": man.category,
                    "description": man.description,
                    "exclusive_slots": list(man.exclusive_slots),
                    "can_rotate": man.can_rotate,
                    "graceful_boundary": man.graceful_boundary,
                    "default_layout": man.default_layout,
                    "active": active,
                    "selected_in_slot": pid in cfg.active_slot_plugins.values(),
                    "actions": [a.model_dump() for a in man.actions],
                }
            )
        return items

    def available_plugin_actions(self, host: LiveSessionHost | None = None) -> list[dict[str, Any]]:
        """Discover all declarative actions exposed by currently enabled plugins."""
        cfg = self.config()
        enabled_set = set(cfg.enabled_plugins)
        actions: list[dict[str, Any]] = []
        for pid, plugin in self._plugins.items():
            if pid not in enabled_set:
                continue
            man = plugin.manifest
            active = bool(plugin.is_active(host)) if host is not None else False
            for spec in man.actions:
                actions.append(
                    {
                        "plugin_id": man.id,
                        "plugin_name": man.name,
                        "category": man.category,
                        "plugin_active": active,
                        **spec.model_dump(),
                    }
                )
        return actions

    def collect_prompt_contexts(self, host: LiveSessionHost, event: Any = None) -> list[dict[str, Any]]:
        """Collect concise prompt context objects from active enabled plugins."""
        cfg = self.config()
        enabled_set = set(cfg.enabled_plugins)
        contexts: list[dict[str, Any]] = []
        for pid in cfg.enabled_plugins:
            if pid not in enabled_set:
                continue
            plugin = self._plugins.get(pid)
            if plugin is None or not hasattr(plugin, "prompt_context"):
                continue
            ctx = plugin.prompt_context(host, event)
            if ctx:
                contexts.append({"plugin_id": pid, **ctx})
        return contexts


class LivePluginRegistryAdapter:
    """Adapter exposing LivePluginRegistry through the unified PluginHub interface."""

    domain: PluginDomain = "live"

    def __init__(
        self,
        registry: LivePluginRegistry,
        *,
        host_provider: Callable[[], LiveSessionHost | None] | None = None,
    ) -> None:
        self.registry = registry
        self._host_provider = host_provider

    def list_meta(self) -> list[PluginMeta]:
        return self.registry.list_plugin_meta()

    def list_health(self) -> list[PluginHealth]:
        host = self._host_provider() if self._host_provider is not None else None
        return self.registry.health_snapshot(host=host)

    def is_enabled(self, plugin_id: str) -> bool:
        return plugin_id in set(self.registry.config().enabled_plugins)

    def set_enabled(self, plugin_id: str, enabled: bool) -> bool:
        if self.registry.get(plugin_id) is None:
            raise ValueError(f"未知插件: {plugin_id}")
        base = self.registry.base_config()
        flag = bool(enabled)
        enabled_list = list(base.enabled_plugins)
        rotation_pool = list(base.rotation_pool)
        active_slots = dict(base.active_slot_plugins)
        if flag:
            if plugin_id not in enabled_list:
                enabled_list.append(plugin_id)
        else:
            enabled_list = [pid for pid in enabled_list if pid != plugin_id]
            rotation_pool = [pid for pid in rotation_pool if pid != plugin_id]
            active_slots = {slot: pid for slot, pid in active_slots.items() if pid != plugin_id}
            for slot, pid in list(self.registry._runtime_active_slots.items()):
                if pid == plugin_id:
                    self.registry._runtime_active_slots.pop(slot, None)
        self.registry.save_config(
            base.model_copy(
                update={
                    "enabled_plugins": enabled_list,
                    "rotation_pool": rotation_pool,
                    "active_slot_plugins": active_slots,
                }
            )
        )
        return flag

    def get_config(self, plugin_id: str) -> dict[str, Any]:
        return deepcopy(self.registry.config().plugin_settings.get(plugin_id, {}))

    def set_config(self, plugin_id: str, config: dict[str, Any]) -> dict[str, Any]:
        if self.registry.get(plugin_id) is None:
            raise ValueError(f"未知插件: {plugin_id}")
        if not isinstance(config, dict):
            raise ValueError("Plugin config must be a dict")
        base = self.registry.base_config()
        settings = dict(base.plugin_settings)
        settings[plugin_id] = deepcopy(config)
        self.registry.save_config(base.model_copy(update={"plugin_settings": settings}))
        return deepcopy(config)
