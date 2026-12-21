"""Two-layer mutex validation and PluginHub adapter for live plugins."""

from __future__ import annotations

from collections.abc import Callable
from copy import deepcopy
from typing import Any

from ...core.live_plugins import (
    LivePlugin,
    LivePluginSessionConfig,
    LiveSessionHost,
    MutexConflictItem,
    MutexValidationResult,
)
from ...core.plugins import PluginDomain, PluginHealth, PluginMeta


def dedupe_ids(items: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        text = str(item).strip()
        if text and text not in seen:
            seen.add(text)
            out.append(text)
    return out


def runtime_exclusive_conflicts(
    plugins: dict[str, LivePlugin],
    host: LiveSessionHost,
) -> list[MutexConflictItem]:
    """Layer-2 check: ensure at most one plugin per exclusive slot reports active at runtime."""
    conflicts: list[MutexConflictItem] = []
    active_by_slot: dict[str, list[str]] = {}
    for pid, plugin in plugins.items():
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


def validate_plugin_configuration(
    plugins: dict[str, LivePlugin],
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
    enabled = dedupe_ids(list(model.enabled_plugins))
    rotation_pool = dedupe_ids(list(model.rotation_pool))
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

    for pid in enabled:
        if pid not in plugins:
            conflicts.append(
                MutexConflictItem(
                    layer="config",
                    kind="unknown_plugin",
                    plugin_id=pid,
                    reason=f"未知插件: {pid}",
                )
            )
    for pid in rotation_pool:
        if pid not in plugins:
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
            manifest = plugins[pid].manifest
            if not manifest.can_rotate:
                conflicts.append(
                    MutexConflictItem(
                        layer="config",
                        kind="slot_not_rotatable",
                        plugin_id=pid,
                        reason=f"插件 {manifest.name} 不支持轮播（can_rotate=false）",
                    )
                )

    known_enabled = [pid for pid in enabled if pid in plugins]

    for pid in known_enabled:
        manifest = plugins[pid].manifest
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

    seen_pairs: set[tuple[str, str, str]] = set()
    for idx, pid_a in enumerate(known_enabled):
        man_a = plugins[pid_a].manifest
        for pid_b in known_enabled[idx + 1 :]:
            man_b = plugins[pid_b].manifest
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

    slot_members: dict[str, list[str]] = {}
    for pid in known_enabled:
        for slot in plugins[pid].manifest.exclusive_slots:
            if slot != "none":
                slot_members.setdefault(slot, []).append(pid)

    for slot, members in slot_members.items():
        if len(members) > 1:
            non_rotatable = [pid for pid in members if not plugins[pid].manifest.can_rotate]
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
                                f"槽位 {slot} 中的插件 {plugins[pid].manifest.name} 不支持轮播，"
                                f"不能与 {others[0]} 同时启用"
                            ),
                        )
                    )

    valid_slots = {"stage_activity", "canvas_overlay", "audio_stage", "none"}
    for slot, pid in active_slots.items():
        typed_slot = slot if slot in valid_slots else None
        if pid not in plugins:
            conflicts.append(
                MutexConflictItem(
                    layer="config",
                    kind="unknown_plugin",
                    plugin_id=pid,
                    slot=typed_slot,  # type: ignore[arg-type]
                    reason=f"槽位 {slot} 指定了未知插件 {pid}",
                )
            )
        elif pid not in enabled_set:
            conflicts.append(
                MutexConflictItem(
                    layer="config",
                    kind="missing_requirement",
                    plugin_id=pid,
                    slot=typed_slot,  # type: ignore[arg-type]
                    reason=f"槽位 {slot} 的插件 {pid} 未启用",
                )
            )
        elif slot not in plugins[pid].manifest.exclusive_slots:
            conflicts.append(
                MutexConflictItem(
                    layer="config",
                    kind="exclusive_slot",
                    plugin_id=pid,
                    slot=typed_slot,  # type: ignore[arg-type]
                    reason=f"插件 {pid} 不支持挂载到槽位 {slot}",
                )
            )

    if host is not None:
        conflicts.extend(runtime_exclusive_conflicts(plugins, host))

    if model.rotation_enabled and len(rotation_pool) < 2:
        warnings.append("轮播池少于 2 个插件，将保持当前插件运行")

    return MutexValidationResult(
        valid=len(conflicts) == 0,
        conflicts=conflicts,
        warnings=warnings,
        normalized_config=normalized,
    )


class LivePluginRegistryAdapter:
    """Adapter exposing LivePluginRegistry through the unified PluginHub interface."""

    domain: PluginDomain = "live"

    def __init__(
        self,
        registry: Any,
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
