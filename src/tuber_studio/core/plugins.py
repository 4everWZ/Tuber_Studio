"""L0 plugin metadata, health, isolated execution, discovery, registry, and hub contracts."""

from __future__ import annotations

import asyncio
import importlib.metadata
import importlib.util
import inspect
import re
import time
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FuturesTimeoutError
from copy import deepcopy
from pathlib import Path
from typing import Any, Generic, Literal, NamedTuple, Protocol, TypeVar, runtime_checkable

from pydantic import Field

from .models import StrictModel
from .validation import linked

PluginDomain = Literal[
    "channel",
    "observation",
    "meme_source",
    "image_backend",
    "video_template",
    "video_media_slot",
    "video_audio_pack",
    "video_topic",
    "article_publisher",
    "video_feedback",
    "video_experiment",
    "skill",
    "activity",
    "replay_media",
    "highlight_selector",
    "history_storage",
    "backup_store",
    "resource",
    "live",
]
PluginOrigin = Literal["builtin", "local_dir", "entry_point"]
PluginHealthStatus = Literal["ready", "degraded", "disabled", "error"]

T = TypeVar("T")


class PluginMeta(StrictModel):
    """Canonical metadata describing a plugin across any L0 domain."""

    id: str = Field(pattern=r"^[a-z0-9_]{1,48}$")
    domain: PluginDomain
    name: str = Field(min_length=1, max_length=120)
    version: str = Field(default="1.0.0", min_length=1, max_length=40)
    description: str = Field(default="", max_length=600)
    default_enabled: bool = True
    requires: list[str] = Field(default_factory=list)
    capabilities: list[str] = Field(default_factory=list)
    config_schema: dict[str, Any] = Field(default_factory=dict)
    origin: PluginOrigin = "builtin"


class PluginHealth(StrictModel):
    """Point-in-time health and enablement snapshot for a single plugin."""

    plugin_id: str = Field(min_length=1, max_length=64)
    domain: PluginDomain
    enabled: bool
    status: PluginHealthStatus
    reason: str = ""
    last_error: str | None = None
    checked_at: float = Field(default_factory=time.time)


class IsolationResult(NamedTuple):
    """Outcome tuple `(ok, result, error)` returned by isolated plugin calls."""

    ok: bool
    result: Any = None
    error: str | None = None


@runtime_checkable
class PluginRegistryAdapter(Protocol):
    """Common management interface accepted by PluginHub for registries and adapters."""

    domain: PluginDomain

    def list_meta(self) -> list[PluginMeta]: ...
    def list_health(self) -> list[PluginHealth]: ...
    def set_enabled(self, plugin_id: str, enabled: bool) -> Any: ...
    def set_config(self, plugin_id: str, config: dict[str, Any]) -> Any: ...


def _sanitize_plugin_id(raw: str) -> str:
    cleaned = re.sub(r"[^a-z0-9_]+", "_", raw.lower()).strip("_")
    return (cleaned or "unknown_plugin")[:48]


def _resolve_plugin_meta(plugin: Any) -> PluginMeta:
    meta_attr = getattr(plugin, "meta", None)
    if meta_attr is not None:
        return PluginMeta.model_validate(meta_attr)
    manifest_attr = getattr(plugin, "manifest", None)
    if manifest_attr is not None:
        to_meta = getattr(manifest_attr, "to_plugin_meta", None)
        if callable(to_meta):
            return PluginMeta.model_validate(to_meta())
        return PluginMeta.model_validate(manifest_attr)
    raise ValueError("Plugin object must expose .meta or .manifest")


def _extract_plugin_object(module: Any, *, factory_kwargs: dict[str, Any] | None = None) -> Any:
    kwargs = dict(factory_kwargs or {})
    for attr in ("PLUGIN", "plugin"):
        candidate = getattr(module, attr, None)
        if candidate is not None:
            return candidate
    for attr in ("create_plugin", "build_plugin"):
        factory = getattr(module, attr, None)
        if callable(factory):
            return factory(**kwargs)
    mod_name = getattr(module, "__name__", None)
    for obj in vars(module).values():
        if inspect.isclass(obj) or inspect.isfunction(obj):
            continue
        if mod_name is not None and getattr(obj, "__module__", None) not in {None, mod_name}:
            continue
        if hasattr(obj, "meta") or hasattr(obj, "manifest"):
            return obj
    raise ValueError(f"No plugin instance or factory found in module {mod_name or '<unknown>'}")


class PluginRegistry(Generic[T]):
    """Generic L0 plugin registry with KV state persistence, isolation, and safe discovery."""

    def __init__(self, domain: PluginDomain, *, store: Any = None, track_grants: bool = False) -> None:
        self.domain: PluginDomain = domain
        self.store = store
        self._track_grants = track_grants
        self._store_key = f"plugin_registry_state:{domain}"
        self._plugins: dict[str, T] = {}
        self._metas: dict[str, PluginMeta] = {}
        self._health: dict[str, PluginHealth] = {}
        self._isolated_health_ids: set[str] = set()
        self._in_memory_state: dict[str, Any] = {
            "enabled_overrides": {},
            "plugin_configs": {},
        }

    def _load_state(self) -> dict[str, Any]:
        raw = self.store.get(self._store_key) if self.store is not None else self._in_memory_state
        if not isinstance(raw, dict):
            return {"enabled_overrides": {}, "plugin_configs": {}}
        raw_overrides = raw.get("enabled_overrides")
        raw_configs = raw.get("plugin_configs")
        overrides = (
            {str(k): bool(v) for k, v in raw_overrides.items()} if isinstance(raw_overrides, dict) else {}
        )
        configs = (
            {str(k): deepcopy(v) for k, v in raw_configs.items() if isinstance(v, dict)}
            if isinstance(raw_configs, dict)
            else {}
        )
        generations = raw.get("generations")
        return {"enabled_overrides": overrides, "plugin_configs": configs,
                "generations": dict(generations) if isinstance(generations, dict) else {}}

    def generation(self, plugin_id: str) -> int:
        """A grant bound before disabling, replacing or reconfiguring cannot be revived."""
        return self._load_state().get("generations", {}).get(plugin_id, 0)

    def _invalidate_grants(self, plugin_id, state=None):
        if not self._track_grants:
            return
        current = self._load_state() if state is None else state
        versions = current.setdefault("generations", {})
        versions[plugin_id] = versions.get(plugin_id, 0) + 1
        if state is None:
            self._save_state(current)

    def _save_state(self, state: dict[str, Any]) -> None:
        normalized = {
            "enabled_overrides": dict(state.get("enabled_overrides") or {}),
            "plugin_configs": deepcopy(dict(state.get("plugin_configs") or {})),
        }
        if state.get("generations"):
            normalized["generations"] = dict(state["generations"])
        if self.store is not None:
            self.store.set(self._store_key, normalized)
        else:
            self._in_memory_state = normalized

    def register(self, plugin: T, *, replace: bool = False, origin: PluginOrigin | None = None) -> PluginMeta:
        """Validate and register a plugin instance."""
        meta = _resolve_plugin_meta(plugin)
        if origin is not None and meta.origin == "builtin" and origin != "builtin":
            meta = meta.model_copy(update={"origin": origin})
        if meta.domain != self.domain:
            raise ValueError(
                f"Plugin {meta.id!r} domain {meta.domain!r} does not match registry domain {self.domain!r}"
            )
        if meta.id in self._plugins and not replace:
            raise ValueError(f"插件已注册: {meta.id}")
        if meta.id in self._plugins:
            self._invalidate_grants(meta.id)
        self._plugins[meta.id] = plugin
        self._metas[meta.id] = meta
        self._isolated_health_ids.discard(meta.id)
        enabled = self.is_enabled(meta.id)
        self._health[meta.id] = PluginHealth(
            plugin_id=meta.id,
            domain=self.domain,
            enabled=enabled,
            status="ready" if enabled else "disabled",
            reason="" if enabled else "disabled",
        )
        return meta

    def unregister(self, plugin_id: str) -> bool:
        """Unregister a plugin by id; returns True when removed."""
        removed = self._plugins.pop(plugin_id, None) is not None
        self._metas.pop(plugin_id, None)
        self._health.pop(plugin_id, None)
        self._isolated_health_ids.discard(plugin_id)
        if removed:
            self._invalidate_grants(plugin_id)
        return removed

    def get(self, plugin_id: str) -> T | None:
        return self._plugins.get(plugin_id)

    def get_meta(self, plugin_id: str) -> PluginMeta | None:
        meta = self._metas.get(plugin_id)
        return meta.model_copy(deep=True) if meta is not None else None

    def list_meta(self) -> list[PluginMeta]:
        return [meta.model_copy(deep=True) for meta in self._metas.values()]

    def is_enabled(self, plugin_id: str) -> bool:
        meta = self._metas.get(plugin_id)
        if meta is None:
            return False
        overrides = self._load_state()["enabled_overrides"]
        if plugin_id in overrides:
            return bool(overrides[plugin_id])
        return bool(meta.default_enabled)

    def set_enabled(self, plugin_id: str, enabled: bool) -> bool:
        if plugin_id not in self._plugins:
            raise ValueError(f"未知插件: {plugin_id}")
        state = self._load_state()
        flag = bool(enabled)
        if not flag:
            self._invalidate_grants(plugin_id, state)
        state["enabled_overrides"][plugin_id] = flag
        self._save_state(state)
        self._isolated_health_ids.discard(plugin_id)
        prev = self._health.get(plugin_id)
        if not flag:
            self._health[plugin_id] = PluginHealth(
                plugin_id=plugin_id,
                domain=self.domain,
                enabled=False,
                status="disabled",
                reason="disabled",
                last_error=prev.last_error if prev else None,
            )
        elif prev is None or prev.status == "disabled":
            self._health[plugin_id] = PluginHealth(
                plugin_id=plugin_id,
                domain=self.domain,
                enabled=True,
                status="ready",
                reason="",
                last_error=None,
            )
        else:
            self._health[plugin_id] = prev.model_copy(update={"enabled": True, "checked_at": time.time()})
        return flag

    def get_config(self, plugin_id: str) -> dict[str, Any]:
        return deepcopy(self._load_state()["plugin_configs"].get(plugin_id, {}))

    def set_config(self, plugin_id: str, config: dict[str, Any]) -> dict[str, Any]:
        if plugin_id not in self._plugins:
            raise ValueError(f"未知插件: {plugin_id}")
        if not isinstance(config, dict):
            raise ValueError("Plugin config must be a dict")
        state = self._load_state()
        saved = deepcopy(config)
        if state["plugin_configs"].get(plugin_id, {}) != saved:
            self._invalidate_grants(plugin_id, state)
        state["plugin_configs"][plugin_id] = saved
        self._save_state(state)
        return deepcopy(saved)

    def enabled_plugins(self) -> list[T]:
        return [plugin for pid, plugin in self._plugins.items() if self.is_enabled(pid)]

    def record_health(
        self,
        plugin_id: str,
        status: PluginHealthStatus,
        *,
        reason: str = "",
        last_error: str | None = None,
        enabled: bool | None = None,
        checked_at: float | None = None,
    ) -> PluginHealth:
        """Record an explicit health snapshot for a plugin (or failed load id)."""
        resolved_enabled = self.is_enabled(plugin_id) if enabled is None else bool(enabled)
        entry = PluginHealth(
            plugin_id=plugin_id,
            domain=self.domain,
            enabled=resolved_enabled,
            status=status,
            reason=reason,
            last_error=last_error,
            checked_at=time.time() if checked_at is None else float(checked_at),
        )
        self._health[plugin_id] = entry
        if status in {"degraded", "error"}:
            self._isolated_health_ids.add(plugin_id)
        else:
            self._isolated_health_ids.discard(plugin_id)
        return entry

    def _inspect_plugin_health(self, plugin_id: str, plugin: T) -> PluginHealth:
        enabled = self.is_enabled(plugin_id)
        recorded = self._health.get(plugin_id)
        if plugin_id in self._isolated_health_ids and recorded is not None:
            return recorded.model_copy(update={"enabled": enabled})
        if not enabled:
            return PluginHealth(
                plugin_id=plugin_id,
                domain=self.domain,
                enabled=False,
                status="disabled",
                reason="disabled",
                last_error=recorded.last_error if recorded is not None else None,
            )
        health_fn = getattr(plugin, "health", None)
        if callable(health_fn):
            try:
                reported = health_fn()
                parsed = PluginHealth.model_validate(reported)
                if parsed.domain != self.domain or parsed.plugin_id != plugin_id:
                    parsed = parsed.model_copy(update={"domain": self.domain, "plugin_id": plugin_id})
                return parsed.model_copy(update={"enabled": enabled})
            except Exception as exc:
                return PluginHealth(
                    plugin_id=plugin_id,
                    domain=self.domain,
                    enabled=enabled,
                    status="error",
                    reason="health_check_failed",
                    last_error=f"{type(exc).__name__}: {exc}",
                )
        if recorded is not None:
            return recorded.model_copy(update={"enabled": enabled})
        return PluginHealth(
            plugin_id=plugin_id,
            domain=self.domain,
            enabled=enabled,
            status="ready",
        )

    def list_health(self) -> list[PluginHealth]:
        """Return health entries for all registered plugins and any isolated load failures."""
        results: list[PluginHealth] = []
        seen: set[str] = set()
        for pid, plugin in self._plugins.items():
            seen.add(pid)
            results.append(self._inspect_plugin_health(pid, plugin))
        for pid, entry in self._health.items():
            if pid not in seen:
                results.append(entry)
        return results

    def _mark_isolation_failure(self, plugin_id: str, *, reason: str, error: str) -> None:
        """A failed invocation degrades an installed plugin until a successful call."""
        self.record_health(plugin_id, "degraded", reason=reason, last_error=error)

    def _mark_isolation_success(self, plugin_id: str) -> None:
        if plugin_id in self._plugins:
            enabled = self.is_enabled(plugin_id)
            self.record_health(
                plugin_id,
                "ready" if enabled else "disabled",
                reason="" if enabled else "disabled",
                last_error=None,
                enabled=enabled,
            )

    def run_isolated(
        self,
        plugin_id: str,
        fn: Any,
        *args: Any,
        timeout_seconds: float | None = 30.0,
        mark_success: bool = True,
        **kwargs: Any,
    ) -> IsolationResult:
        """Execute a sync (or coroutine) callable with timeout & exception isolation."""

        def _invoke() -> Any:
            if inspect.iscoroutinefunction(fn):
                return asyncio.run(fn(*args, **kwargs))
            result = fn(*args, **kwargs)
            if inspect.isawaitable(result):
                return asyncio.run(result)
            return result

        try:
            if timeout_seconds is not None and timeout_seconds > 0:
                executor = ThreadPoolExecutor(max_workers=1)
                timed_out = False
                try:
                    future = executor.submit(_invoke)
                    value = future.result(timeout=timeout_seconds)
                except FuturesTimeoutError:
                    timed_out = True
                    err = f"TimeoutError: exceeded {timeout_seconds}s"
                    self._mark_isolation_failure(plugin_id, reason="timeout", error=err)
                    return IsolationResult(False, None, err)
                finally:
                    executor.shutdown(wait=False, cancel_futures=timed_out)
            else:
                value = _invoke()
        except Exception as exc:
            err = f"{type(exc).__name__}: {exc}"
            self._mark_isolation_failure(plugin_id, reason=type(exc).__name__, error=err)
            return IsolationResult(False, None, err)

        if mark_success:
            self._mark_isolation_success(plugin_id)
        return IsolationResult(True, value, None)

    async def arun_isolated(
        self,
        plugin_id: str,
        fn: Any,
        *args: Any,
        timeout_seconds: float | None = 30.0,
        mark_success: bool = True,
        **kwargs: Any,
    ) -> IsolationResult:
        """Execute a sync or async callable asynchronously with timeout & exception isolation."""

        async def _invoke() -> Any:
            if inspect.iscoroutinefunction(fn):
                return await fn(*args, **kwargs)
            result = await asyncio.to_thread(fn, *args, **kwargs)
            if inspect.isawaitable(result):
                return await result
            return result

        try:
            if timeout_seconds is not None and timeout_seconds > 0:
                value = await asyncio.wait_for(_invoke(), timeout=timeout_seconds)
            else:
                value = await _invoke()
        except TimeoutError:
            err = f"TimeoutError: exceeded {timeout_seconds}s"
            self._mark_isolation_failure(plugin_id, reason="timeout", error=err)
            return IsolationResult(False, None, err)
        except Exception as exc:
            err = f"{type(exc).__name__}: {exc}"
            self._mark_isolation_failure(plugin_id, reason=type(exc).__name__, error=err)
            return IsolationResult(False, None, err)

        if mark_success:
            self._mark_isolation_success(plugin_id)
        return IsolationResult(True, value, None)

    def discover_entry_points(
        self,
        group: str,
        *,
        factory_kwargs: dict[str, Any] | None = None,
        replace: bool = False,
    ) -> list[PluginMeta]:
        """Load plugins registered under an importlib.metadata entry point group."""
        loaded_metas: list[PluginMeta] = []
        try:
            eps = importlib.metadata.entry_points(group=group)
        except Exception as exc:
            self.record_health(
                _sanitize_plugin_id(group),
                "error",
                reason="entry_point_discovery_failed",
                last_error=f"{type(exc).__name__}: {exc}",
                enabled=False,
            )
            return loaded_metas

        for ep in eps:
            ep_id = _sanitize_plugin_id(getattr(ep, "name", "entry_point"))
            try:
                loaded = ep.load()
                if callable(loaded) and not (hasattr(loaded, "meta") or hasattr(loaded, "manifest")):
                    plugin = loaded(**(factory_kwargs or {}))
                else:
                    plugin = loaded
                meta = self.register(plugin, replace=replace, origin="entry_point")
                loaded_metas.append(meta)
            except Exception as exc:
                self.record_health(
                    ep_id,
                    "error",
                    reason="entry_point_load_failed",
                    last_error=f"{type(exc).__name__}: {exc}",
                    enabled=False,
                )
        return loaded_metas

    def discover_local_dir(
        self,
        path: str | Path,
        *,
        factory_kwargs: dict[str, Any] | None = None,
        replace: bool = False,
    ) -> list[PluginMeta]:
        """Discover Python plugins from a local directory without following symlinks or junctions."""
        root = Path(path)
        if linked(root):
            self.record_health(
                _sanitize_plugin_id(root.name or "local_dir"),
                "error",
                reason="linked_directory",
                last_error=f"Refusing linked plugin directory: {root}",
                enabled=False,
            )
            return []
        if not root.is_dir():
            return []

        loaded_metas: list[PluginMeta] = []
        for child in sorted(root.iterdir(), key=lambda p: p.name):
            if child.name.startswith((".", "_")):
                continue
            child_id = _sanitize_plugin_id(child.stem)
            if linked(child):
                self.record_health(
                    child_id,
                    "error",
                    reason="linked_plugin_path",
                    last_error=f"Refusing linked plugin path: {child}",
                    enabled=False,
                )
                continue

            target_file: Path | None = None
            if child.is_file() and child.suffix == ".py":
                target_file = child
            elif child.is_dir():
                for candidate_name in ("plugin.py", "__init__.py"):
                    candidate = child / candidate_name
                    if linked(candidate):
                        self.record_health(
                            child_id,
                            "error",
                            reason="linked_plugin_path",
                            last_error=f"Refusing linked plugin file: {candidate}",
                            enabled=False,
                        )
                        target_file = None
                        break
                    if candidate.is_file():
                        target_file = candidate
                        break

            if target_file is None:
                continue

            try:
                module_name = f"tuber_studio_local_plugin_{self.domain}_{child_id}"
                spec = importlib.util.spec_from_file_location(module_name, target_file)
                if spec is None or spec.loader is None:
                    raise ImportError(f"Cannot load module spec from {target_file}")
                module = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(module)
                plugin = _extract_plugin_object(module, factory_kwargs=factory_kwargs)
                meta = self.register(plugin, replace=replace, origin="local_dir")
                loaded_metas.append(meta)
            except Exception as exc:
                self.record_health(
                    child_id,
                    "error",
                    reason="local_load_failed",
                    last_error=f"{type(exc).__name__}: {exc}",
                    enabled=False,
                )
        return loaded_metas


class PluginHub:
    """Unified control-plane aggregator across domain PluginRegistry and adapter instances."""

    def __init__(self) -> None:
        self._registries: dict[PluginDomain, PluginRegistry[Any] | PluginRegistryAdapter] = {}

    def register_registry(self, domain: PluginDomain, registry: PluginRegistry[Any]) -> None:
        if registry.domain != domain:
            raise ValueError(f"Registry domain {registry.domain!r} does not match {domain!r}")
        self._registries[domain] = registry

    def register_adapter(self, domain: PluginDomain, adapter: PluginRegistryAdapter) -> None:
        adapter_domain = getattr(adapter, "domain", None)
        if adapter_domain is not None and adapter_domain != domain:
            raise ValueError(f"Adapter domain {adapter_domain!r} does not match {domain!r}")
        self._registries[domain] = adapter

    def domains(self) -> list[PluginDomain]:
        return list(self._registries.keys())

    def get_registry(self, domain: PluginDomain) -> PluginRegistry[Any] | PluginRegistryAdapter | None:
        return self._registries.get(domain)

    def _require_registry(self, domain: PluginDomain) -> PluginRegistry[Any] | PluginRegistryAdapter:
        entry = self._registries.get(domain)
        if entry is None:
            raise ValueError(f"未注册插件域: {domain}")
        return entry

    def list_all_meta(self, domain: PluginDomain | None = None) -> list[PluginMeta]:
        if domain is not None:
            entry = self._registries.get(domain)
            return list(entry.list_meta()) if entry is not None else []
        items: list[PluginMeta] = []
        for entry in self._registries.values():
            items.extend(entry.list_meta())
        return items

    def list_all_health(self, domain: PluginDomain | None = None) -> list[PluginHealth]:
        if domain is not None:
            entry = self._registries.get(domain)
            return list(entry.list_health()) if entry is not None else []
        items: list[PluginHealth] = []
        for entry in self._registries.values():
            items.extend(entry.list_health())
        return items

    def set_enabled(self, domain: PluginDomain, plugin_id: str, enabled: bool) -> Any:
        return self._require_registry(domain).set_enabled(plugin_id, enabled)

    def set_config(self, domain: PluginDomain, plugin_id: str, config: dict[str, Any]) -> Any:
        return self._require_registry(domain).set_config(plugin_id, config)
