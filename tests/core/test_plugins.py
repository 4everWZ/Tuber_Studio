"""Unit tests for L0 PluginRegistry, isolation, discovery, PluginHub, and LivePlugin bridge."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import ValidationError

from tuber_studio.core.live_plugins import PluginActionSpec, PluginManifest
from tuber_studio.core.plugins import PluginHealth, PluginHub, PluginMeta, PluginRegistry
from tuber_studio.core.store import Store
from tuber_studio.live.plugins.registry import LivePluginRegistry, LivePluginRegistryAdapter


class _DictStore:
    def __init__(self) -> None:
        self.data: dict[str, Any] = {}

    def get(self, key: str, default: Any = None) -> Any:
        return self.data.get(key, default)

    def set(self, key: str, value: Any) -> None:
        self.data[key] = value


class _DummyPlugin:
    def __init__(
        self,
        plugin_id: str,
        *,
        domain: str = "observation",
        default_enabled: bool = True,
        health_status: str = "ready",
        fail_health: bool = False,
    ) -> None:
        self.meta = PluginMeta(
            id=plugin_id,
            domain=domain,  # type: ignore[arg-type]
            name=f"Plugin {plugin_id}",
            default_enabled=default_enabled,
        )
        self._health_status = health_status
        self._fail_health = fail_health

    def health(self) -> PluginHealth:
        if self._fail_health:
            raise RuntimeError("health probe boom")
        return PluginHealth(
            plugin_id=self.meta.id,
            domain=self.meta.domain,
            enabled=True,
            status=self._health_status,  # type: ignore[arg-type]
            reason="custom",
        )


def test_plugin_meta_and_health_validation() -> None:
    meta = PluginMeta(id="valid_plugin_1", domain="channel", name="Valid")
    assert meta.version == "1.0.0"
    assert meta.origin == "builtin"
    assert meta.default_enabled is True

    with pytest.raises(ValidationError):
        PluginMeta(id="Bad-ID", domain="channel", name="Bad")

    with pytest.raises(ValidationError):
        PluginMeta(id="ok_id", domain="unknown_domain", name="Bad")  # type: ignore[arg-type]

    with pytest.raises(ValidationError):
        PluginMeta(id="ok_id", domain="channel", name="Extra", unexpected=123)  # type: ignore[call-arg]

    health = PluginHealth(plugin_id="valid_plugin_1", domain="channel", enabled=True, status="ready")
    assert health.checked_at > 0


def test_grant_generation_survives_restart_without_affecting_other_plugins(tmp_path: Path):
    store = Store(tmp_path / "grants.sqlite3", seeds=[])
    try:
        def registry():
            reg = PluginRegistry("resource", store=store, track_grants=True)
            reg.register(_DummyPlugin("editor", domain="resource"))
            reg.register(_DummyPlugin("other", domain="resource"))
            return reg

        reg = registry()
        reg.set_enabled("editor", False)
        reg.set_enabled("editor", True)
        assert registry().generation("editor") == 1
        reg.set_config("editor", {"level": 1})
        reg.register(_DummyPlugin("editor", domain="resource"), replace=True)
        reg.unregister("editor")
        assert registry().generation("editor") == 4
        assert registry().generation("other") == 0
    finally:
        store.close()


def test_registry_crud_and_sqlite_store_persistence(tmp_path: Path) -> None:
    store = Store(tmp_path / "studio.sqlite3", seeds=[])
    try:
        reg1: PluginRegistry[_DummyPlugin] = PluginRegistry("observation", store=store)
        p1 = _DummyPlugin("obs_one", domain="observation", default_enabled=True)
        p2 = _DummyPlugin("obs_two", domain="observation", default_enabled=False)

        reg1.register(p1)
        reg1.register(p2)

        with pytest.raises(ValueError, match="已注册"):
            reg1.register(p1)
        reg1.register(p1, replace=True)

        wrong_domain = _DummyPlugin("chan_one", domain="channel")
        with pytest.raises(ValueError, match="domain"):
            reg1.register(wrong_domain)  # type: ignore[arg-type]

        assert reg1.is_enabled("obs_one") is True
        assert reg1.is_enabled("obs_two") is False
        assert reg1.is_enabled("missing") is False

        reg1.set_enabled("obs_one", False)
        reg1.set_enabled("obs_two", True)
        reg1.set_config("obs_two", {"interval_minutes": 15, "tags": ["release"]})

        # Reload from SQLite KV store (`plugin_registry_state:observation`).
        kv_state = store.get("plugin_registry_state:observation")
        assert kv_state == {
            "enabled_overrides": {"obs_one": False, "obs_two": True},
            "plugin_configs": {"obs_two": {"interval_minutes": 15, "tags": ["release"]}},
        }

        reg2: PluginRegistry[_DummyPlugin] = PluginRegistry("observation", store=store)
        reg2.register(_DummyPlugin("obs_one", domain="observation", default_enabled=True))
        reg2.register(_DummyPlugin("obs_two", domain="observation", default_enabled=False))

        assert reg2.is_enabled("obs_one") is False
        assert reg2.is_enabled("obs_two") is True
        assert reg2.get_config("obs_two") == {"interval_minutes": 15, "tags": ["release"]}
        assert [p.meta.id for p in reg2.enabled_plugins()] == ["obs_two"]

        assert reg2.unregister("obs_one") is True
        assert reg2.unregister("obs_one") is False
        assert reg2.get("obs_one") is None
    finally:
        store.close()


def test_registry_isolation_sync_and_async() -> None:
    reg: PluginRegistry[_DummyPlugin] = PluginRegistry("skill")
    p1 = _DummyPlugin("skill_a", domain="skill")
    p2 = _DummyPlugin("skill_bad_health", domain="skill", fail_health=True)
    reg.register(p1)
    reg.register(p2)

    ok, res, err = reg.run_isolated("skill_a", lambda x: x * 2, 21)
    assert (ok, res, err) == (True, 42, None)

    def boom() -> None:
        raise RuntimeError("plugin crashed")

    ok, res, err = reg.run_isolated("skill_a", boom)
    assert ok is False
    assert res is None
    assert "RuntimeError: plugin crashed" in (err or "")
    health_map = {h.plugin_id: h for h in reg.list_health()}
    assert health_map["skill_a"].status == "degraded"
    assert health_map["skill_bad_health"].status == "error"
    assert "health probe boom" in (health_map["skill_bad_health"].last_error or "")

    def slow_sync() -> None:
        time.sleep(0.25)

    ok, res, err = reg.run_isolated("skill_a", slow_sync, timeout_seconds=0.03)
    assert ok is False
    assert "TimeoutError" in (err or "")
    health_map = {h.plugin_id: h for h in reg.list_health()}
    assert health_map["skill_a"].status == "degraded"

    # Recovery clears isolation error state.
    ok, res, err = reg.run_isolated("skill_a", lambda: "ok")
    assert (ok, res, err) == (True, "ok", None)
    assert {h.plugin_id: h for h in reg.list_health()}["skill_a"].status == "ready"


def test_run_isolated_shuts_down_executor_on_non_timeout_exception(monkeypatch: pytest.MonkeyPatch) -> None:
    from concurrent.futures import ThreadPoolExecutor

    shutdown_calls: list[tuple[bool, bool]] = []

    class _TrackedExecutor(ThreadPoolExecutor):
        def shutdown(self, wait: bool = True, *, cancel_futures: bool = False) -> None:
            shutdown_calls.append((wait, cancel_futures))
            super().shutdown(wait=wait, cancel_futures=cancel_futures)

    monkeypatch.setattr("tuber_studio.core.plugins.ThreadPoolExecutor", _TrackedExecutor)

    reg: PluginRegistry[_DummyPlugin] = PluginRegistry("skill")
    reg.register(_DummyPlugin("skill_err", domain="skill"))

    def fail_sync() -> None:
        raise ValueError("non-timeout failure")

    ok, res, err = reg.run_isolated("skill_err", fail_sync, timeout_seconds=5.0)
    assert ok is False
    assert res is None
    assert "ValueError: non-timeout failure" in (err or "")
    assert shutdown_calls == [(False, False)]
    assert {h.plugin_id: h for h in reg.list_health()}["skill_err"].status == "degraded"


@pytest.mark.asyncio
async def test_registry_arun_isolated() -> None:
    reg: PluginRegistry[_DummyPlugin] = PluginRegistry("skill")
    reg.register(_DummyPlugin("skill_async", domain="skill"))

    async def async_add(a: int, b: int) -> int:
        await asyncio.sleep(0.005)
        return a + b

    ok, res, err = await reg.arun_isolated("skill_async", async_add, 3, 4)
    assert (ok, res, err) == (True, 7, None)

    async def async_slow() -> None:
        await asyncio.sleep(0.25)

    ok, res, err = await reg.arun_isolated("skill_async", async_slow, timeout_seconds=0.03)
    assert ok is False
    assert "TimeoutError" in (err or "")
    assert {h.plugin_id: h for h in reg.list_health()}["skill_async"].status == "degraded"

    def sync_fail() -> None:
        raise ValueError("bad input")

    ok, res, err = await reg.arun_isolated("skill_async", sync_fail)
    assert ok is False
    assert "ValueError: bad input" in (err or "")
    assert {h.plugin_id: h for h in reg.list_health()}["skill_async"].status == "degraded"


def test_discover_entry_points_isolates_failures(monkeypatch: pytest.MonkeyPatch) -> None:
    class _FakeEP:
        def __init__(self, name: str, loader: Any) -> None:
            self.name = name
            self._loader = loader

        def load(self) -> Any:
            return self._loader()

    def good_factory() -> _DummyPlugin:
        return _DummyPlugin("ep_good", domain="channel")

    def broken_loader() -> Any:
        raise ImportError("missing optional dependency")

    def wrong_domain_factory() -> _DummyPlugin:
        return _DummyPlugin("ep_wrong", domain="skill")

    monkeypatch.setattr(
        "importlib.metadata.entry_points",
        lambda *, group: [
            _FakeEP("ep_good", good_factory),
            _FakeEP("ep_broken", broken_loader),
            _FakeEP("ep_wrong", wrong_domain_factory),
        ],
    )

    reg: PluginRegistry[_DummyPlugin] = PluginRegistry("channel")
    metas = reg.discover_entry_points("tuber_studio.channels")
    assert [m.id for m in metas] == ["ep_good"]
    assert metas[0].origin == "entry_point"

    health = {h.plugin_id: h for h in reg.list_health()}
    assert health["ep_good"].status == "ready"
    assert health["ep_broken"].status == "error"
    assert "missing optional dependency" in (health["ep_broken"].last_error or "")
    assert health["ep_wrong"].status == "error"


def test_discover_local_dir_loads_valid_isolates_broken_and_rejects_links(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plugin_dir = tmp_path / "plugins"
    plugin_dir.mkdir()

    (plugin_dir / "good_mod.py").write_text(
        (
            "from tuber_studio.core.plugins import PluginMeta\n"
            "class GoodPlugin:\n"
            "    meta = PluginMeta(id='good_local', domain='observation', name='Good Local')\n"
            "def create_plugin():\n"
            "    return GoodPlugin()\n"
        ),
        encoding="utf-8",
    )

    pkg_dir = plugin_dir / "pkg_plugin"
    pkg_dir.mkdir()
    (pkg_dir / "plugin.py").write_text(
        (
            "from tuber_studio.core.plugins import PluginMeta\n"
            "class PkgPlugin:\n"
            "    meta = PluginMeta(id='pkg_local', domain='observation', name='Pkg Local')\n"
            "PLUGIN = PkgPlugin()\n"
        ),
        encoding="utf-8",
    )

    (plugin_dir / "broken_mod.py").write_text("raise RuntimeError('broken plugin')\n", encoding="utf-8")
    (plugin_dir / "linked_mock.py").write_text("# mocked as linked\n", encoding="utf-8")

    real_linked = __import__("tuber_studio.core.validation", fromlist=["linked"]).linked
    monkeypatch.setattr(
        "tuber_studio.core.plugins.linked",
        lambda path: path.name == "linked_mock.py" or real_linked(path),
    )

    reg: PluginRegistry[Any] = PluginRegistry("observation")
    metas = reg.discover_local_dir(plugin_dir)
    assert sorted(m.id for m in metas) == ["good_local", "pkg_local"]
    assert all(m.origin == "local_dir" for m in metas)

    health = {h.plugin_id: h for h in reg.list_health()}
    assert health["good_local"].status == "ready"
    assert health["pkg_local"].status == "ready"
    assert health["broken_mod"].status == "error"
    assert health["linked_mock"].status == "error"
    assert health["linked_mock"].reason == "linked_plugin_path"

    # Also verify symlinked root directory is rejected cleanly without crashing.
    reg_root_linked: PluginRegistry[Any] = PluginRegistry("observation")
    monkeypatch.setattr("tuber_studio.core.plugins.linked", lambda path: path == plugin_dir)
    assert reg_root_linked.discover_local_dir(plugin_dir) == []
    root_health = reg_root_linked.list_health()
    assert len(root_health) == 1
    assert root_health[0].status == "error"
    assert root_health[0].reason == "linked_directory"


class _DummyLivePlugin:
    def __init__(self, plugin_id: str, *, crash_status: bool = False) -> None:
        self.manifest = PluginManifest(
            id=plugin_id,
            name=f"Live {plugin_id}",
            category="game",
            exclusive_slots=["stage_activity"],
            actions=[PluginActionSpec(action="start", label="开始")],
            supports_live_tool=True,
        )
        self._crash_status = crash_status

    def status(self, host: Any) -> dict[str, Any]:
        if self._crash_status:
            raise RuntimeError("status error")
        return {"ok": True}

    def is_active(self, host: Any) -> bool:
        return False

    def has_blocking_task(self, host: Any) -> bool:
        return False

    async def on_activate(self, host: Any) -> dict[str, Any]:
        return {}

    async def on_deactivate(self, host: Any, *, graceful: bool = True) -> dict[str, Any]:
        return {}

    async def on_event(self, host: Any, event: Any, gift_resolution: Any = None) -> None:
        return None

    async def on_tick(self, host: Any, *, now: float | None = None) -> None:
        return None

    async def execute_action(
        self, host: Any, action: str, params: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        return {}

    def prompt_context(self, host: Any, event: Any = None) -> None:
        return None


def test_plugin_hub_aggregates_registries_and_live_adapter() -> None:
    obs_reg: PluginRegistry[_DummyPlugin] = PluginRegistry("observation", store=_DictStore())
    obs_reg.register(_DummyPlugin("obs_alpha", domain="observation"))

    live_reg = LivePluginRegistry(store=_DictStore())
    live_reg.register(_DummyLivePlugin("chess_live"))
    live_reg.register(_DummyLivePlugin("broken_live", crash_status=True))

    manifest_meta = live_reg.list_manifests()[0].to_plugin_meta()
    assert manifest_meta.id == "chess_live"
    assert manifest_meta.domain == "live"
    assert "category:game" in manifest_meta.capabilities
    assert "slot:stage_activity" in manifest_meta.capabilities
    assert "live_tool" in manifest_meta.capabilities
    assert "action:start" in manifest_meta.capabilities

    adapter = LivePluginRegistryAdapter(live_reg, host_provider=lambda: SimpleNamespace(state="running"))

    hub = PluginHub()
    hub.register_registry("observation", obs_reg)
    hub.register_adapter("live", adapter)

    assert hub.domains() == ["observation", "live"]
    assert hub.get_registry("observation") is obs_reg
    assert hub.get_registry("live") is adapter
    assert sorted(m.id for m in hub.list_all_meta()) == ["broken_live", "chess_live", "obs_alpha"]
    assert [m.id for m in hub.list_all_meta(domain="observation")] == ["obs_alpha"]

    hub.set_enabled("observation", "obs_alpha", False)
    hub.set_config("observation", "obs_alpha", {"limit": 5})
    assert obs_reg.is_enabled("obs_alpha") is False
    assert obs_reg.get_config("obs_alpha") == {"limit": 5}

    hub.set_enabled("live", "chess_live", False)
    hub.set_config("live", "chess_live", {"difficulty": "hard"})
    assert adapter.is_enabled("chess_live") is False
    assert adapter.get_config("chess_live") == {"difficulty": "hard"}

    live_health = {h.plugin_id: h for h in hub.list_all_health(domain="live")}
    assert live_health["chess_live"].status == "disabled"
    assert live_health["chess_live"].enabled is False
    assert live_health["broken_live"].status == "error"
    assert "status error" in (live_health["broken_live"].last_error or "")
