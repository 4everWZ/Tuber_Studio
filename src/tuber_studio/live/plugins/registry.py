"""Live plugin registry with two-layer mutex validation, slot switching, rotation, and event dispatch."""

from __future__ import annotations

import asyncio
import inspect
import logging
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
from ...core.plugins import PluginHealth, PluginHealthStatus, PluginMeta, PluginRegistry
from .entry_sources import (
    DEFAULT_ENTRY_UNAVAILABLE_REASON,
    LiveEntryCapability,
    LiveEntrySourcePlugin,
    LiveEntryValidation,
)
from .validation import (
    LivePluginRegistryAdapter as LivePluginRegistryAdapter,
)
from .validation import (
    runtime_exclusive_conflicts,
    validate_plugin_configuration,
)

LOGGER = logging.getLogger(__name__)


async def _maybe_await(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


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
        self._action_receipts: dict[tuple, dict[str, Any]] = {}
        self._scoped_actions: set[asyncio.Task] = set()
        self._isolation = PluginRegistry("live")
        self._source_validators = PluginRegistry("live")
        self._entry_sources = PluginRegistry("live")

    def _call_sync_isolated(
        self,
        plugin_id: str,
        fn: Callable[..., Any],
        *args: Any,
        default: Any = None,
        **kwargs: Any,
    ) -> Any:
        """Run a synchronous plugin hook with single-plugin exception isolation."""
        isolated = self._isolation.run_isolated(
            plugin_id, fn, *args, timeout_seconds=None, mark_success=False, **kwargs
        )
        if not isolated.ok:
            LOGGER.warning("Live plugin %s hook failed and isolated: %s", plugin_id, isolated.error)
            return default
        return isolated.result

    def register(self, plugin: LivePlugin, *, replace: bool = False) -> PluginManifest:
        """Register a LivePlugin instance after validating its PluginManifest."""
        manifest = PluginManifest.model_validate(plugin.manifest)
        if manifest.id in self._plugins and not replace:
            raise ValueError(f"插件已注册: {manifest.id}")
        self._plugins[manifest.id] = plugin
        self._isolation.register(plugin, replace=True)
        if isinstance(plugin, LiveSourceValidator):
            self._source_validators.register(plugin, replace=replace)
        elif replace:
            self._source_validators.unregister(manifest.id)
        if isinstance(plugin, LiveEntrySourcePlugin):
            self._entry_sources.register(plugin, replace=replace)
        elif replace:
            self._entry_sources.unregister(manifest.id)
        return manifest

    def unregister(self, plugin_id: str) -> bool:
        """Unregister a plugin by id; returns True if it existed."""
        removed = self._plugins.pop(plugin_id, None) is not None
        self._isolation.unregister(plugin_id)
        self._source_validators.unregister(plugin_id)
        self._entry_sources.unregister(plugin_id)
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

    def _enabled_entry_adapters(self) -> list[tuple[str, LiveEntrySourcePlugin, LiveEntryCapability]]:
        """Collect enabled LiveEntrySourcePlugin instances and their validated capabilities."""
        enabled = set(self.config().enabled_plugins)
        adapters: list[tuple[str, LiveEntrySourcePlugin, LiveEntryCapability]] = []
        for pid, plugin in list(self._entry_sources._plugins.items()):
            if pid not in enabled:
                continue
            isolated = self._entry_sources.run_isolated(
                pid, plugin.entry_capability, timeout_seconds=None, mark_success=False
            )
            if not isolated.ok:
                LOGGER.warning("Live entry adapter %s capability check failed and isolated: %s", pid, isolated.error)
                continue
            try:
                cap = LiveEntryCapability.model_validate(isolated.result)
            except Exception as exc:
                self._entry_sources.record_health(
                    pid, "degraded", reason=type(exc).__name__, last_error=f"{type(exc).__name__}: {exc}"
                )
                LOGGER.warning("Live entry adapter %s returned invalid capability: %s", pid, exc)
                continue
            adapters.append((pid, plugin, cap))
        return adapters

    def entry_capabilities(self) -> list[LiveEntryCapability]:
        """Return validated room-entry capabilities declared by enabled adapters."""
        return [cap for _, _, cap in self._enabled_entry_adapters()]

    def entry_capability_for(self, platform: str) -> LiveEntryCapability:
        """Resolve declared native room-entry capability for one platform (unavailable if absent)."""
        clean = str(platform or "").strip()
        if not clean:
            return LiveEntryCapability(
                platform="unknown",
                native_entry_supported=False,
                confirmed_sources=(),
                requires_verified_account=True,
                unavailable_reason=DEFAULT_ENTRY_UNAVAILABLE_REASON,
            )
        matching = [cap for _, _, cap in self._enabled_entry_adapters() if cap.platform == clean]
        supported = [cap for cap in matching if cap.native_entry_supported]
        if supported:
            sources: list[str] = []
            for cap in supported:
                for src in cap.confirmed_sources:
                    if src not in sources:
                        sources.append(src)
            return LiveEntryCapability(
                platform=clean,
                native_entry_supported=True,
                confirmed_sources=tuple(sources),
                requires_verified_account=any(cap.requires_verified_account for cap in supported),
                unavailable_reason="",
            )
        if matching:
            return matching[0].model_copy(deep=True)
        return LiveEntryCapability(
            platform=clean,
            native_entry_supported=False,
            confirmed_sources=(),
            requires_verified_account=True,
            unavailable_reason=DEFAULT_ENTRY_UNAVAILABLE_REASON,
        )

    def validate_entry_event(
        self,
        host: Any,
        event: Any,
        entry_meta: dict[str, Any],
        *,
        session_id: str,
        verified_account_id: str | None = None,
    ) -> LiveEntryValidation:
        """Validate an incoming entry event via enabled, isolated LiveEntrySourcePlugin adapters."""
        platform = str(
            (event.get("platform") if isinstance(event, dict) else getattr(event, "platform", "")) or ""
        ).strip()
        if not platform:
            return LiveEntryValidation(accepted=False, unavailable=True, reason=DEFAULT_ENTRY_UNAVAILABLE_REASON)

        matching = [(pid, plugin, cap) for pid, plugin, cap in self._enabled_entry_adapters() if cap.platform == platform]
        if not matching:
            return LiveEntryValidation(accepted=False, unavailable=True, reason=DEFAULT_ENTRY_UNAVAILABLE_REASON)

        supported = [(pid, plugin, cap) for pid, plugin, cap in matching if cap.native_entry_supported]
        if not supported:
            reason = matching[0][2].unavailable_reason or DEFAULT_ENTRY_UNAVAILABLE_REASON
            return LiveEntryValidation(accepted=False, unavailable=True, reason=reason)

        source = str(entry_meta.get("source") or "").strip()
        candidate = next(((pid, plugin, cap) for pid, plugin, cap in supported if source and source in cap.confirmed_sources), None)
        if candidate is None:
            return LiveEntryValidation(
                accepted=False,
                unavailable=False,
                reason="入场来源未在已注册适配器声明的已确认来源内，未知不认",
            )

        pid, plugin, cap = candidate
        if cap.requires_verified_account and not str(verified_account_id or "").strip():
            return LiveEntryValidation(
                accepted=False,
                unavailable=False,
                reason="该平台入场事件缺少已核验账号绑定，不记为可信入场",
            )

        isolated = self._entry_sources.run_isolated(
            pid,
            plugin.validate_entry_event,
            host,
            event,
            dict(entry_meta),
            session_id=session_id,
            verified_account_id=verified_account_id,
            timeout_seconds=None,
            mark_success=False,
        )
        if not isolated.ok:
            LOGGER.warning("Live entry adapter %s validate_entry_event failed and isolated: %s", pid, isolated.error)
            return LiveEntryValidation(
                accepted=False,
                unavailable=False,
                reason="入场适配器校验异常，已隔离并拒绝",
            )
        try:
            decision = LiveEntryValidation.model_validate(isolated.result)
        except Exception as exc:
            self._entry_sources.record_health(
                pid, "degraded", reason=type(exc).__name__, last_error=f"{type(exc).__name__}: {exc}"
            )
            LOGGER.warning("Live entry adapter %s returned invalid validation result: %s", pid, exc)
            return LiveEntryValidation(
                accepted=False,
                unavailable=False,
                reason="入场适配器返回非法核验结果，已隔离并拒绝",
            )
        if not decision.accepted:
            return decision
        resolved_source = str(decision.source or source).strip()
        if resolved_source not in cap.confirmed_sources:
            return LiveEntryValidation(
                accepted=False,
                unavailable=False,
                reason="入场适配器返回来源不在已声明来源集合内，已拒绝",
            )
        return decision.model_copy(update={"source": resolved_source, "unavailable": False})

    def list_manifests(self) -> list[PluginManifest]:
        return [PluginManifest.model_validate(plugin.manifest) for plugin in self._plugins.values()]

    def list_plugin_meta(self) -> list[PluginMeta]:
        """Return unified L0 PluginMeta objects for all registered live plugins."""
        return [manifest.to_plugin_meta() for manifest in self.list_manifests()]

    def health_snapshot(self, host: LiveSessionHost | None = None) -> list[PluginHealth]:
        """Return unified PluginHealth snapshots for all registered live plugins."""
        cfg = self.config()
        enabled_set = set(cfg.enabled_plugins)
        isolation_health = {item.plugin_id: item for item in self._isolation.list_health()}
        validation_health = {item.plugin_id: item for item in self._source_validators.list_health()}
        entry_health = {item.plugin_id: item for item in self._entry_sources.list_health()}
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
            runtime_health = isolation_health.get(pid)
            if runtime_health is not None and runtime_health.status in {"degraded", "error"}:
                status, reason, last_error = runtime_health.status, runtime_health.reason, runtime_health.last_error
            source_health = validation_health.get(pid)
            if source_health is not None and source_health.status == "degraded":
                status, reason, last_error = source_health.status, source_health.reason, source_health.last_error
            adapter_health = entry_health.get(pid)
            if adapter_health is not None and adapter_health.status in {"degraded", "error"}:
                status, reason, last_error = adapter_health.status, adapter_health.reason, adapter_health.last_error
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
        default_cfg = self.default_config()
        if not isinstance(raw, dict) or not raw:
            return default_cfg
        defaults = default_cfg.model_dump()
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
            return default_cfg

    def config(self) -> LivePluginSessionConfig:
        base = self.base_config()
        ov_root = self._override_provider() if self._override_provider else {}
        plugin_ov = ov_root.get("plugins") if isinstance(ov_root, dict) else None
        has_override = isinstance(plugin_ov, dict) and bool(plugin_ov)
        if not has_override and not self._runtime_active_slots:
            return base
        merged = base.model_dump()
        if has_override:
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
        return runtime_exclusive_conflicts(self._plugins, host)

    def validate_configuration(
        self,
        cfg: LivePluginSessionConfig | dict[str, Any],
        *,
        host: LiveSessionHost | None = None,
    ) -> MutexValidationResult:
        """Two-layer mutex validation: config-time constraints + runtime exclusive slot checks."""
        return validate_plugin_configuration(self._plugins, cfg, host=host)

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

    def cancel_scoped_actions(self) -> None:
        for task in tuple(self._scoped_actions):
            task.cancel()

    async def _in_scope(self, awaitable, verify):
        if verify is None:
            return await awaitable
        task = asyncio.create_task(awaitable)
        self._scoped_actions.add(task)
        try:
            return await task
        except asyncio.CancelledError:
            if not verify():
                raise ValueError("插件动作期间场次授权变化，结果待核对") from None
            raise
        finally:
            self._scoped_actions.discard(task)

    def clear_runtime_slots(self) -> None:
        self.cancel_scoped_actions()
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
            if slot in other.manifest.exclusive_slots and self._call_sync_isolated(
                pid, other.is_active, host, default=False
            ):
                candidates_to_deactivate.append(pid)

        for other_pid in candidates_to_deactivate:
            other = self._plugins.get(other_pid)
            if other is None:
                continue
            if self._call_sync_isolated(other_pid, other.has_blocking_task, host, default=False) and not force:
                raise ValueError(
                    f"当前活跃插件 {other.manifest.name} 正在进行阻塞任务，请等待回合结束或强制切换"
                )

        deactivated: list[str] = []
        for other_pid in candidates_to_deactivate:
            other = self._plugins.get(other_pid)
            if other is not None:
                async def _deact(p=other):
                    return await _maybe_await(p.on_deactivate(host, graceful=not force))

                isolated_deact = await self._isolation.arun_isolated(
                    other_pid, _deact, timeout_seconds=10.0, mark_success=False
                )
                if not isolated_deact.ok:
                    LOGGER.warning("Live plugin %s on_deactivate failed and isolated: %s", other_pid, isolated_deact.error)
                deactivated.append(other_pid)

        self._runtime_active_slots[slot] = plugin_id
        if self._override_provider is None or not (self._override_provider() or {}):
            base = self.base_config()
            updated_slots = dict(base.active_slot_plugins)
            updated_slots[slot] = plugin_id
            if self.store is not None:
                self.store.set(self.STORE_KEY, base.model_copy(update={"active_slot_plugins": updated_slots}).model_dump())

        async def _act():
            return await _maybe_await(plugin.on_activate(host))

        isolated_act = await self._isolation.arun_isolated(
            plugin_id, _act, timeout_seconds=15.0, mark_success=False
        )
        if not isolated_act.ok:
            raise RuntimeError(f"插件 {plugin.manifest.name} 激活失败: {isolated_act.error}")
        activation_result = isolated_act.result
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

        async def _act():
            return await _maybe_await(plugin.on_activate(host))

        isolated_act = await self._isolation.arun_isolated(
            plugin_id, _act, timeout_seconds=15.0, mark_success=False
        )
        if not isolated_act.ok:
            raise RuntimeError(f"插件 {plugin.manifest.name} 激活失败: {isolated_act.error}")
        return {"switched": False, "slot": None, "plugin_id": plugin_id, "result": isolated_act.result}

    async def deactivate_plugins(
        self,
        host: LiveSessionHost,
        *,
        graceful: bool = True,
        blocking_only: bool = False,
    ) -> list[str]:
        """Deactivate active or blocking plugins with per-plugin fault isolation."""
        deactivated: list[str] = []
        for pid, plugin in list(self._plugins.items()):
            predicate = plugin.has_blocking_task if blocking_only else plugin.is_active
            if not self._call_sync_isolated(pid, predicate, host, default=False):
                continue

            async def _deact(p=plugin):
                return await _maybe_await(p.on_deactivate(host, graceful=graceful))

            isolated = await self._isolation.arun_isolated(
                pid, _deact, timeout_seconds=10.0, mark_success=False
            )
            if not isolated.ok:
                LOGGER.warning("Live plugin %s on_deactivate failed and isolated: %s", pid, isolated.error)
                continue
            deactivated.append(pid)
        return deactivated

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
            if current_plugin is not None and self._call_sync_isolated(
                current_pid, current_plugin.has_blocking_task, host, default=False
            ):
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
        verify=None,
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
            is_live = bool(self._call_sync_isolated(pid, plugin.is_active, host, default=False))
            if is_live or is_slot_holder:
                active_priority.append(pid)

        ordered_ids = active_priority + [pid for pid in enabled if pid not in active_priority]
        outcomes: list[PluginEventOutcome] = []
        for pid in ordered_ids:
            if verify is not None and not verify():
                break
            plugin = self._plugins[pid]

            async def _invoke_event(p=plugin):
                return await _maybe_await(p.on_event(host, event, gift_resolution))

            isolated = await self._in_scope(self._isolation.arun_isolated(
                pid, _invoke_event, timeout_seconds=15.0, mark_success=False
            ), verify)
            if verify is not None and not verify():
                break
            if not isolated.ok:
                LOGGER.warning("Live plugin %s on_event failed and isolated: %s", pid, isolated.error)
                continue
            raw = isolated.result
            if raw is None:
                continue
            try:
                outcome = (
                    raw
                    if isinstance(raw, PluginEventOutcome)
                    else PluginEventOutcome.model_validate(raw)
                )
            except Exception as exc:
                self._isolation.record_health(
                    pid, "degraded", reason=type(exc).__name__, last_error=f"{type(exc).__name__}: {exc}"
                )
                LOGGER.warning("Live plugin %s returned invalid outcome: %s", pid, exc)
                continue
            outcomes.append(outcome)
            for slot in plugin.manifest.exclusive_slots:
                if slot != "none" and self._call_sync_isolated(pid, plugin.is_active, host, default=False):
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

            async def _invoke_tick(p=plugin):
                return await _maybe_await(p.on_tick(host, now=now))

            isolated = await self._isolation.arun_isolated(
                pid, _invoke_tick, timeout_seconds=10.0, mark_success=False
            )
            if not isolated.ok:
                LOGGER.warning("Live plugin %s on_tick failed and isolated: %s", pid, isolated.error)
                continue
            if isolated.result:
                results.append({"plugin_id": pid, **dict(isolated.result)})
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
        verify=None,
    ) -> dict[str, Any]:
        """Execute a declarative plugin action with optional idempotency request_id."""
        def current_scope():
            char = getattr(getattr(host, "runtime", None), "character", {}) or {}
            return (getattr(host, "session_id", None), char.get("id"), char.get("version"))

        scope = current_scope()
        if verify is not None and not verify():
            raise ValueError("插件动作场次或授权已变化")
        if request_id:
            cache_key = (*scope, plugin_id, action, request_id)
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
                    if self._call_sync_isolated(other_pid, other.has_blocking_task, host, default=False):
                        raise ValueError(
                            f"当前活跃插件 {other.manifest.name} 正在占用槽位 {slot}，请先结束当前回合或切换插件"
                        )

        try:
            result = await self._in_scope(asyncio.wait_for(
                _maybe_await(plugin.execute_action(host, action, dict(params or {}))), timeout=15.0,
            ), verify)
        except ValueError:
            raise
        except Exception as exc:
            self._isolation.record_health(
                plugin_id,
                "degraded",
                reason="timeout" if isinstance(exc, TimeoutError) else type(exc).__name__,
                last_error=f"{type(exc).__name__}: {exc}",
            )
            raise
        if current_scope() != scope or verify is not None and not verify():
            raise ValueError("插件动作期间场次或授权变化，结果待核对，未登记成功回执")
        payload = dict(result or {})
        director = getattr(host, "poll_director", None)
        if (
            director is not None
            and getattr(plugin, "emits_action_receipt", True)
            and action not in stopping_actions
            and bool(payload)
            and payload.get("changed") is not False
            and payload.get("executed") is not False
            and payload.get("ok") is not False
            and not payload.get("error")
            and payload.get("status") not in {"failed", "blocked", "rejected", "uncertain"}
            and hasattr(director, "record_action_receipt")
        ):
            receipt = director.record_action_receipt(
                plugin_id,
                action,
                label=plugin.manifest.name,
                summary=str(payload.get("summary") or payload.get("spoken_text") or plugin.manifest.name),
            )
            payload.setdefault("_receipt_id", receipt["receipt_id"])
        if request_id:
            if len(self._action_receipts) >= 256:
                self._action_receipts.pop(next(iter(self._action_receipts)))
            self._action_receipts[cache_key] = deepcopy(payload)
        return payload

    def has_blocking_tasks(self, host: LiveSessionHost) -> list[dict[str, Any]]:
        """Return blocking tasks from enabled/active plugins for graceful wind-down."""
        blocking: list[dict[str, Any]] = []
        cfg = self.config()
        candidates = set(cfg.enabled_plugins) | set(cfg.active_slot_plugins.values())
        for pid, plugin in self._plugins.items():
            if pid not in candidates and not self._call_sync_isolated(pid, plugin.is_active, host, default=False):
                continue
            if self._call_sync_isolated(pid, plugin.has_blocking_task, host, default=False):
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
            active = bool(self._call_sync_isolated(pid, plugin.is_active, host, default=False)) if host is not None else False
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
            active = bool(self._call_sync_isolated(pid, plugin.is_active, host, default=False)) if host is not None else False
            available = getattr(plugin, "available_actions", None)
            offered = self._call_sync_isolated(pid, available, host, default=()) if host is not None and callable(available) else None
            for spec in man.actions:
                if offered is not None and spec.action not in offered:
                    continue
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
            ctx = self._call_sync_isolated(pid, plugin.prompt_context, host, event, default=None)
            if ctx:
                contexts.append({"plugin_id": pid, **ctx})
        return contexts
