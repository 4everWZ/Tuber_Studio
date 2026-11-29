"""Unit tests for ControlRegistry, ControlAuditStore, SystemControlProvider, and ControlPlaneEngine."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from tuber_studio.agent.control import (
    ControlAuditStore,
    ControlClarificationNeeded,
    ControlConflictError,
    ControlPlaneEngine,
    ControlRegistry,
    SystemControlProvider,
    compile_control_batch,
    infer_control_scope,
)
from tuber_studio.core.config import Settings
from tuber_studio.core.control_plane import (
    ControlBatch,
    ControlFieldSpec,
    ControlOp,
)
from tuber_studio.core.store import Store
from tuber_studio.infra.inference.responses_provider import FunctionCall, ResponseTurn


class _FakeDomainProvider:
    domain = "live"

    def __init__(self, *, fail_target: str | None = None) -> None:
        self.fail_target = fail_target
        self.state = {
            "persistent": {
                "scene.oc_variant": "mature",
                "scene.obs_layout": "chat",
                "scene.layout_locked": False,
                "music.enabled": True,
                "interactive_rules.turtle_soup.enabled": True,
                "interactive_rules.draw_and_guess.enabled": True,
                "interactive_rules.roast_radio.enabled": True,
                "interactive_rules.game_livestream.enabled": False,
                "rundown.preset": "multi_game_chat",
            },
            "session": {},
            "schedule": {},
        }
        self.live_state = "stopped"
        self.created_schedules: list[dict] = []
        self.apply_log: list[tuple[str, str, object]] = []

    def specs(self) -> list[ControlFieldSpec]:
        return [
            ControlFieldSpec(
                domain="live",
                target="preset",
                title="直播预设",
                description="一键切换场次预设",
                value_schema={"type": "string", "enum": ["chat_only", "karaoke", "game", "custom"]},
                risk_tier="T0",
                allowed_scopes=["session", "schedule"],
                kind="preset",
            ),
            ControlFieldSpec(
                domain="live",
                target="scene.oc_variant",
                title="形象版本",
                description="切换 Aqua 形象版本",
                value_schema={"type": "string", "enum": ["mature", "q"]},
                risk_tier="T0",
                allowed_scopes=["persistent", "session", "schedule"],
                kind="field",
                model_binding="Scene.oc_variant",
            ),
            ControlFieldSpec(
                domain="live",
                target="scene.obs_layout",
                title="OBS 布局",
                description="切换直播画布布局",
                value_schema={"type": "string", "enum": ["chat", "karaoke", "game"]},
                risk_tier="T0",
                allowed_scopes=["persistent", "session", "schedule"],
                kind="field",
                model_binding="Scene.obs_layout",
            ),
            ControlFieldSpec(
                domain="live",
                target="music.enabled",
                title="点歌开关",
                description="开启或关闭点歌",
                value_schema={"type": "boolean"},
                risk_tier="T0",
                allowed_scopes=["persistent", "session", "schedule"],
                kind="field",
                model_binding="SongRequestSettings.enabled",
            ),
            ControlFieldSpec(
                domain="live",
                target="interactive_rules.turtle_soup.enabled",
                title="海龟汤开关",
                description="开启或关闭海龟汤",
                value_schema={"type": "boolean"},
                risk_tier="T0",
                allowed_scopes=["persistent", "session", "schedule"],
                kind="field",
                model_binding="TurtleSoupRule.enabled",
            ),
            ControlFieldSpec(
                domain="live",
                target="session.start",
                title="开启直播会话",
                description="启动当前直播会话",
                value_schema={"type": "boolean"},
                risk_tier="T1",
                allowed_scopes=["session"],
                kind="action",
            ),
            ControlFieldSpec(
                domain="live",
                target="schedule.create",
                title="创建直播排班",
                description="创建定时直播排班",
                value_schema={"type": "object"},
                risk_tier="T1",
                allowed_scopes=["schedule"],
                kind="action",
            ),
        ]

    def resolve_risk_tier(self, target: str, value=None, params=None):
        del value, params
        for spec in self.specs():
            if spec.target == target:
                return spec.risk_tier
        raise ValueError(f"unknown target {target}")

    def expand_macros(self, ops: list[ControlOp]) -> list[ControlOp]:
        head: list[ControlOp] = []
        tail: list[ControlOp] = []
        for op in ops:
            if op.target == "preset" and op.value == "chat_only":
                head.extend([
                    ControlOp(op_id=f"{op.op_id}_layout", domain="live", target="scene.obs_layout", value="chat"),
                    ControlOp(op_id=f"{op.op_id}_music", domain="live", target="music.enabled", value=False),
                    ControlOp(
                        op_id=f"{op.op_id}_ts",
                        domain="live",
                        target="interactive_rules.turtle_soup.enabled",
                        value=False,
                    ),
                ])
            else:
                tail.append(op)
        return [*head, *tail]

    def read_snapshot(self, runtime, *, scope="persistent") -> dict:
        del runtime
        if scope == "session":
            return self.state["persistent"] | self.state["session"]
        return dict(self.state["persistent"])

    def read_value(self, runtime, target: str, *, scope="persistent"):
        del runtime
        if target == "session.start":
            return self.live_state == "live"
        if target == "schedule.create":
            return None
        return self.read_snapshot(None, scope=scope).get(target)

    async def apply_op(self, runtime, op: ControlOp, *, scope="persistent", schedule_ref=None):
        del runtime
        if self.fail_target and op.target == self.fail_target:
            raise RuntimeError(f"boom on {op.target}")
        self.apply_log.append((scope, op.target, op.value))
        if op.target == "session.start":
            self.live_state = "live"
            return {"state": "live"}
        if op.target == "schedule.create":
            self.created_schedules.append({"ref": schedule_ref, "value": op.value})
            return {"created": True}
        bucket = "session" if scope == "session" else "persistent"
        self.state[bucket][op.target] = op.value
        return op.value

    async def clear_overrides(self, runtime) -> dict:
        del runtime
        self.state["session"].clear()
        return {"active": False, "count": 0, "overrides": {}}

    def active_overrides(self, runtime) -> dict:
        del runtime
        return {
            "active": bool(self.state["session"]),
            "count": len(self.state["session"]),
            "overrides": dict(self.state["session"]),
        }

    def internal_only_fields(self) -> dict[str, str]:
        return {}


def _make_runtime(tmp_path):
    settings = Settings(runtime=tmp_path)
    settings.provider_keys = {"omni": "secret-token-never-expose"}
    settings.data["omni"]["base_url"] = "http://192.168.50.10:8000/v1"
    settings.data["omni"]["model"] = "omni-default"
    store = Store(tmp_path / "studio.sqlite3", [])
    return SimpleNamespace(
        settings=settings,
        store=store,
        character={"id": "whale", "name": "Aqua", "version": 1},
        live=SimpleNamespace(state="stopped"),
        browsing=None,
    )


def test_registry_domain_slicing_bindings_and_system_specs(tmp_path):
    rt = _make_runtime(tmp_path)
    live_prov = _FakeDomainProvider()
    sys_prov = SystemControlProvider()
    registry = ControlRegistry(providers=[live_prov, sys_prov])

    live_schema = registry.domain_schema(["live"])
    assert list(live_schema["domains"]) == ["live"]
    assert "system" not in live_schema["domains"]

    sys_schema = registry.domain_schema(["system"])
    assert list(sys_schema["domains"]) == ["system"]
    sys_targets = {f["target"]: f for f in sys_schema["domains"]["system"]["fields"]}
    assert sys_targets["system.health"]["risk_tier"] == "T0"
    assert sys_targets["system.health"]["read_only"] is True
    for t2_target, href in (
        ("system.provider_credentials", "#settings"),
        ("system.gateway_endpoint", "#settings"),
        ("system.bilibili_login", "#accounts"),
        ("system.owner_binding", "#accounts"),
        ("system.database_cleanup", "#settings"),
        ("system.memory_master_switch", "#settings"),
        ("system.history_master_switch", "#settings"),
    ):
        assert sys_targets[t2_target]["risk_tier"] == "T2"
        assert sys_targets[t2_target]["settings_href"] == href

    snap = registry.snapshot(rt, ["system"], scope="persistent")
    health_wire = str(snap["system"]["system.health"])
    assert "secret-token-never-expose" not in health_wire
    assert "192.168.50.10" not in health_wire

    bindings = registry.all_registered_bindings()
    assert "Scene.oc_variant" in bindings
    assert bindings["Scene.oc_variant"].target == "scene.oc_variant"


async def test_engine_macro_override_t0_commit_audit_and_undo_with_conflict(tmp_path):
    rt = _make_runtime(tmp_path)
    live_prov = _FakeDomainProvider()
    registry = ControlRegistry(providers=[live_prov, SystemControlProvider()])
    audit = ControlAuditStore(rt.store)
    engine = ControlPlaneEngine(registry, audit)

    # 1. Macro expansion: preset=chat_only disables music, then explicit music.enabled=True overrides it.
    batch = ControlBatch(
        scope="session",
        scope_source="explicit",
        ops=[
            ControlOp(op_id="op_preset", domain="live", target="preset", value="chat_only"),
            ControlOp(op_id="op_variant", domain="live", target="scene.oc_variant", value="q"),
            ControlOp(op_id="op_music", domain="live", target="music.enabled", value=True),
        ],
    )
    preview = engine.preview_batch(rt, batch)
    assert preview.max_risk_tier == "T0"
    diff_map = {d.target: d for d in preview.diffs}
    assert diff_map["music.enabled"].after is True
    assert diff_map["interactive_rules.turtle_soup.enabled"].after is False
    assert diff_map["scene.oc_variant"].after == "q"

    # 2. Optimistic lock conflict on stale hash.
    stale_batch = batch.model_copy(update={"optimistic_scope_hash": "0" * 64})
    with pytest.raises(ControlConflictError):
        await engine.commit_batch(rt, stale_batch, request_id="req-stale")

    # 3. Valid T0 commit writes audit and updates session overrides without mutating Base.
    valid_batch = batch.model_copy(update={"optimistic_scope_hash": preview.optimistic_scope_hash})
    receipt = await engine.commit_batch(rt, valid_batch, request_id="req-1")
    assert receipt.status == "applied"
    assert receipt.undoable is True
    assert live_prov.state["session"]["scene.oc_variant"] == "q"
    assert live_prov.state["persistent"]["scene.oc_variant"] == "mature"
    record = audit.get_batch(receipt.batch_id)
    assert record is not None and record["status"] == "applied"

    # 4. Undo drift detection refuses overwrite if field changed externally.
    live_prov.state["session"]["scene.oc_variant"] = "mature"
    conflict_undo = await engine.undo_batch(rt, receipt.batch_id)
    assert conflict_undo.status == "conflict"
    assert conflict_undo.conflicts[0]["target"] == "scene.oc_variant"
    assert live_prov.state["session"]["music.enabled"] is True

    # 5. Once aligned, Undo restores all fields in reverse order and marks undone.
    live_prov.state["session"]["scene.oc_variant"] = "q"
    undo_ok = await engine.undo_batch(rt, receipt.batch_id)
    assert undo_ok.status == "undone"
    assert live_prov.state["session"]["scene.oc_variant"] == "mature"
    assert live_prov.state["session"]["interactive_rules.turtle_soup.enabled"] is True
    assert audit.get_batch(receipt.batch_id)["status"] == "undone"

    # Second undo is refused cleanly.
    undo_again = await engine.undo_batch(rt, receipt.batch_id)
    assert undo_again.status == "already_undone"


async def test_engine_mid_batch_failure_rollback_and_mixed_t2_split(tmp_path):
    rt = _make_runtime(tmp_path)
    live_prov = _FakeDomainProvider(fail_target="music.enabled")
    registry = ControlRegistry(providers=[live_prov, SystemControlProvider()])
    audit = ControlAuditStore(rt.store)
    engine = ControlPlaneEngine(registry, audit)

    failing_batch = ControlBatch(
        scope="session",
        ops=[
            ControlOp(op_id="o1", domain="live", target="scene.oc_variant", value="q"),
            ControlOp(op_id="o2", domain="live", target="music.enabled", value=False),
        ],
    )
    with pytest.raises(RuntimeError, match="boom"):
        await engine.commit_batch(rt, failing_batch, request_id="req-fail")

    # o1 was rolled back to before="mature", and audit recorded rolled_back.
    assert live_prov.state["session"]["scene.oc_variant"] == "mature"
    batches = audit.list_batches(limit=5)
    assert len(batches) == 1
    assert batches[0]["status"] == "rolled_back"

    # Mixed batch splits T2 ops into blocked_t2_ops and runs executable ops + refuses undo on non-reversible actions.
    live_prov.fail_target = None
    mixed = ControlBatch(
        scope="session",
        ops=[
            ControlOp(op_id="o_start", domain="live", target="session.start", value=True),
            ControlOp(op_id="o_cred", domain="system", target="system.provider_credentials", value={"key": "x"}),
        ],
    )
    preview = engine.preview_batch(rt, mixed)
    assert len(preview.executable_ops) == 1
    assert preview.max_risk_tier == "T1"
    assert len(preview.blocked_t2_ops) == 1
    assert preview.blocked_t2_ops[0].settings_href == "#settings"

    receipt = await engine.commit_batch(rt, mixed, request_id="req-mixed")
    assert live_prov.live_state == "live"
    assert receipt.undoable is False
    undo_refused = await engine.undo_batch(rt, receipt.batch_id)
    assert undo_refused.status == "not_reversible"
    assert live_prov.live_state == "live"


async def test_compiler_scope_inference_responses_client_and_fallback(tmp_path):
    rt = _make_runtime(tmp_path)
    live_prov = _FakeDomainProvider()
    registry = ControlRegistry(providers=[live_prov, SystemControlProvider()])

    # 1. Scope inference
    assert infer_control_scope(rt, "今晚直播只开 chat", "auto") == ("session", "inferred")
    assert infer_control_scope(rt, "今晚 8 点直播只开 chat", "auto") == ("schedule", "inferred")
    assert infer_control_scope(rt, "永久默认用 Q 版", "auto") == ("persistent", "explicit")
    assert infer_control_scope(rt, "换成 Q 版", "session") == ("session", "explicit")

    # 2. Deterministic fallback (no LLM)
    batch_fb = await compile_control_batch(
        rt,
        registry,
        domains=["live"],
        scope_hint="auto",
        message="今晚临时换 Q 版",
    )
    assert batch_fb.scope == "session"
    assert [(op.target, op.value) for op in batch_fb.ops] == [("scene.oc_variant", "q")]

    batch_t2 = await compile_control_batch(
        rt,
        registry,
        domains=["system"],
        scope_hint="auto",
        message="帮我修改模型网关地址",
    )
    assert batch_t2.ops[0].target == "system.gateway_endpoint"

    with pytest.raises(ControlClarificationNeeded):
        await compile_control_batch(
            rt,
            registry,
            domains=["live"],
            scope_hint="auto",
            message="嗯嗯好呀",
        )

    # 3. Stage-2 Responses client (27B background) receives ONLY requested domains
    seen_calls: list[dict] = []

    async def fake_responses(**kwargs):
        seen_calls.append(kwargs)
        return ResponseTurn(
            "resp_c",
            (
                FunctionCall(
                    "c1",
                    "emit_control_batch",
                    {
                        "scope": "session",
                        "scope_source": "inferred",
                        "ops": [{"domain": "live", "target": "scene.oc_variant", "value": "q"}],
                    },
                ),
            ),
            "",
            {},
        )

    rt.chat_llm = SimpleNamespace(uses_model_card=True)
    rt.tasks = SimpleNamespace(responses_client=lambda: fake_responses)
    batch_llm = await compile_control_batch(
        rt,
        registry,
        domains=["live"],
        scope_hint="auto",
        message="这场换成 Q 版",
    )
    assert batch_llm.scope == "session"
    assert batch_llm.optimistic_scope_hash
    assert len(seen_calls) == 1
    assert "system.provider_credentials" not in str(seen_calls[0]["input"])


def test_system_health_snapshot_sanitizes_secrets_and_urls(tmp_path):
    rt = _make_runtime(tmp_path)
    rt.settings.data["omni"]["responses_model"] = "qwen3-27b"
    rt.gateway_diagnostics = {
        "connected": False,
        "latency_ms": 42.5,
        "error": "connect failed to http://192.168.50.10:8000/v1 with Bearer sk-secret1234567890",
    }
    sys_prov = SystemControlProvider()
    health = sys_prov.read_value(rt, "system.health", scope="session")
    wire = str(health)
    assert "secret-token-never-expose" not in wire
    assert "sk-secret1234567890" not in wire
    assert "192.168.50.10" not in wire
    assert "[redacted-url]" in health["gateway"]["last_error"]
    assert health["gateway"]["latency_ms"] == 42.5
    assert health["model"]["chat_model"] == "qwen3-27b"
    assert health["deployment"]["mode"] == "service"
    assert "operations" in health
    assert "schedules" in health
    assert "overrides" in health


async def test_action_receipts_and_audit_sanitize_live_and_operations_lifecycle(settings, monkeypatch):
    import json

    from tests.support.operations_helpers import ControlledPlatform
    from tuber_studio.app import create_app
    from tuber_studio.live.control_specs import LiveControlProvider
    from tuber_studio.operations.control_specs import OperationsControlProvider

    settings.data["features"]["live_enabled"] = True
    settings.data["omni"]["base_url"] = "http://192.168.99.42:8000/v1"
    app = create_app(settings, adapter=ControlledPlatform())
    rt = app.state.runtime

    async def _ok_preflight(*, for_automation: bool = False):
        del for_automation
        rt.browsing.account = "acct-test"
        rt.browsing.blockers = []
        rt.browsing.ready_signature = rt.browsing.credential_signature()

    monkeypatch.setattr(rt.browsing, "preflight", _ok_preflight)

    registry = ControlRegistry(providers=[LiveControlProvider(), OperationsControlProvider(), SystemControlProvider()])
    audit = ControlAuditStore(rt.store)
    engine = ControlPlaneEngine(registry, audit)

    start_receipt = await engine.commit_batch(
        rt,
        ControlBatch(
            scope="session",
            ops=[
                ControlOp(op_id="op_live_start", domain="live", target="session.start", value=True),
                ControlOp(op_id="op_auto_start", domain="operations", target="automation.start", value=True),
            ],
        ),
        request_id="req-privacy-start",
    )
    stop_receipt = await engine.commit_batch(
        rt,
        ControlBatch(
            scope="session",
            ops=[
                ControlOp(op_id="op_auto_stop", domain="operations", target="automation.stop", value=True),
            ],
        ),
        request_id="req-privacy-stop",
    )
    await rt.live.control("stop")

    start_diffs = {d.target: d.after for d in start_receipt.diffs}
    assert start_diffs["session.start"] == {"started": True, "state": "live"}
    assert start_diffs["automation.start"] == {"enabled": True, "state": "running", "emergency": False}
    assert stop_receipt.diffs[0].after == {"enabled": False, "state": "off", "emergency": False}

    for receipt in (start_receipt, stop_receipt):
        record = audit.get_batch(receipt.batch_id)
        assert record is not None
        for payload in (
            [d.after for d in receipt.diffs],
            record["after"],
        ):
            wire = json.dumps(payload, ensure_ascii=False)
            assert len(wire.encode("utf-8")) < 1024
            for forbidden in (
                "deployment",
                "business_host",
                "business_data",
                "inference_url",
                "character",
                "192.168.99.42",
                str(settings.runtime),
            ):
                assert forbidden not in wire


async def test_engine_sanitize_action_after_defense_in_depth(tmp_path):
    import json

    rt = _make_runtime(tmp_path)
    leaked_blob = {
        "state": "live",
        "deployment": {
            "mode": "service",
            "business_data": "/var/lib/tuber-secret-data",
            "business_host": "internal-mac-studio.local",
            "inference_url": "http://10.0.0.99:8000/v1",
        },
        "character": {"id": "whale", "name": "Aqua", "prompt": "secret" * 300},
        "credentials": {"token": "tok-123", "cookie": "SESSDATA=abc"},
    }

    class _LeakyProvider:
        domain = "live"

        def specs(self):
            return [
                ControlFieldSpec(
                    domain="live",
                    target="session.start",
                    title="开启直播会话",
                    value_schema={"type": ["boolean", "null"]},
                    risk_tier="T1",
                    allowed_scopes=["session"],
                    kind="action",
                ),
                ControlFieldSpec(
                    domain="live",
                    target="schedule.create",
                    title="创建排班",
                    value_schema={"type": "object"},
                    risk_tier="T1",
                    allowed_scopes=["schedule"],
                    kind="action",
                ),
                ControlFieldSpec(
                    domain="live",
                    target="rundown.extend_minutes",
                    title="延长环节",
                    value_schema={"type": "integer"},
                    risk_tier="T0",
                    allowed_scopes=["session"],
                    kind="action",
                ),
                ControlFieldSpec(
                    domain="live",
                    target="overrides.clear",
                    title="清除覆盖",
                    value_schema={"type": "boolean"},
                    risk_tier="T0",
                    allowed_scopes=["session"],
                    kind="action",
                ),
            ]

        def resolve_risk_tier(self, target, value=None, params=None):
            del value, params
            return next(s.risk_tier for s in self.specs() if s.target == target)

        def expand_macros(self, ops):
            return list(ops)

        def read_snapshot(self, runtime, *, scope="session"):
            del runtime, scope
            return {}

        def read_value(self, runtime, target, *, scope="session"):
            del runtime, target, scope
            return None

        async def apply_op(self, runtime, op, *, scope="session", schedule_ref=None):
            del runtime, scope, schedule_ref
            if op.target == "session.start":
                return leaked_blob
            if op.target == "schedule.create":
                return {
                    "id": "lsc-1",
                    "kind": "once_window",
                    "label": "今晚播",
                    "status": "scheduled",
                    "start_local_display": "2026-11-30 20:00",
                    "end_local_display": "2026-11-30 22:00",
                    "next_start_local_display": "2026-11-30 20:00",
                    "session_override": {"scene": {"oc_variant": "q"}},
                    "deployment": leaked_blob["deployment"],
                    "character": leaked_blob["character"],
                }
            if op.target == "rundown.extend_minutes":
                return {"remaining_seconds": 900, "extended_minutes": 10}
            return {"active": False, "count": 0, "overrides": {}}

        def active_overrides(self, runtime):
            del runtime
            return {"active": False}

        def internal_only_fields(self):
            return {}

    class _LeakyOpsProvider:
        domain = "operations"

        def specs(self):
            return [
                ControlFieldSpec(
                    domain="operations",
                    target="automation.start",
                    title="开启自主运营",
                    value_schema={"type": ["boolean", "null"]},
                    risk_tier="T1",
                    allowed_scopes=["session"],
                    kind="action",
                ),
                ControlFieldSpec(
                    domain="operations",
                    target="automation.stop",
                    title="停止自主运营",
                    value_schema={"type": ["boolean", "null"]},
                    risk_tier="T0",
                    allowed_scopes=["session"],
                    kind="action",
                ),
            ]

        def resolve_risk_tier(self, target, value=None, params=None):
            del value, params
            return next(s.risk_tier for s in self.specs() if s.target == target)

        def expand_macros(self, ops):
            return list(ops)

        def read_snapshot(self, runtime, *, scope="session"):
            del runtime, scope
            return {}

        def read_value(self, runtime, target, *, scope="session"):
            del runtime, target, scope
            return False

        async def apply_op(self, runtime, op, *, scope="session", schedule_ref=None):
            del runtime, scope, schedule_ref
            return {
                "state": "running" if op.target == "automation.start" else "off",
                "policy": {"enabled": op.target == "automation.start", "emergency": False},
                "deployment": leaked_blob["deployment"],
                "padding": "x" * 2048,
            }

        def active_overrides(self, runtime):
            del runtime
            return {"active": False}

        def internal_only_fields(self):
            return {}

    registry = ControlRegistry(providers=[_LeakyProvider(), _LeakyOpsProvider(), SystemControlProvider()])
    audit = ControlAuditStore(rt.store)
    engine = ControlPlaneEngine(registry, audit)

    receipt = await engine.commit_batch(
        rt,
        ControlBatch(
            scope="session",
            ops=[
                ControlOp(op_id="a1", domain="live", target="session.start", value=True),
                ControlOp(op_id="a2", domain="operations", target="automation.start", value=True),
                ControlOp(op_id="a3", domain="operations", target="automation.stop", value=True),
                ControlOp(op_id="a4", domain="live", target="rundown.extend_minutes", value=10),
                ControlOp(op_id="a5", domain="live", target="overrides.clear", value=True),
            ],
        ),
        request_id="req-leaky-session",
    )
    by_target = {d.target: d.after for d in receipt.diffs}
    assert by_target["session.start"] == {"started": True, "state": "live"}
    assert by_target["automation.start"] == {"enabled": True, "state": "running", "emergency": False}
    assert by_target["automation.stop"] == {"enabled": False, "state": "off", "emergency": False}
    assert by_target["rundown.extend_minutes"] == {"remaining_seconds": 900, "extended_minutes": 10}
    assert by_target["overrides.clear"] == {"active": False, "count": 0, "overrides": {}}

    sched_receipt = await engine.commit_batch(
        rt,
        ControlBatch(
            scope="schedule",
            ops=[ControlOp(op_id="s1", domain="live", target="schedule.create", value={"kind": "duration"})],
        ),
        request_id="req-leaky-sched",
    )
    sched_after = sched_receipt.diffs[0].after
    assert sched_after["id"] == "lsc-1"
    assert sched_after["start_local_display"] == "2026-11-30 20:00"
    assert sched_after["session_override"] == {"scene": {"oc_variant": "q"}}

    for rec_id in (receipt.batch_id, sched_receipt.batch_id):
        wire = json.dumps(audit.get_batch(rec_id)["after"], ensure_ascii=False)
        for forbidden in ("deployment", "business_host", "business_data", "inference_url", "character", "credentials", "SESSDATA"):
            assert forbidden not in wire
