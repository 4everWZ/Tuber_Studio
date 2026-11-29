"""System domain ControlFieldSpecs (sanitized read-only health + explicit T2 boundaries)."""

from __future__ import annotations

from typing import Any

from ...core.control_plane import (
    ControlDomain,
    ControlFieldSpec,
    ControlOp,
    ControlScope,
    RiskTier,
)
from ...live.facade import live_facade
from ...operations.facade import browsing_policy, operation_status_snapshot


def _sanitized_quotas(runtime: Any) -> dict[str, Any]:
    browsing = getattr(runtime, "browsing", None)
    quotas: dict[str, Any] = {}
    if browsing is not None:
        try:
            policy = browsing_policy(browsing)
            for key in ("daily_watch_limit", "max_reads", "candidate_limit"):
                if key in policy and isinstance(policy[key], (int, float)):
                    quotas[key] = policy[key]
        except Exception:
            pass
        try:
            snap = operation_status_snapshot(browsing)
            if isinstance(snap, dict):
                for key in ("watched_today", "comments_today", "replies_today", "remaining_watch"):
                    if key in snap and isinstance(snap[key], (int, float)):
                        quotas[key] = snap[key]
        except Exception:
            pass
    tasks = getattr(runtime, "tasks", None)
    if tasks is not None and callable(getattr(tasks, "activity", None)):
        try:
            quotas["active_tasks"] = len(tasks.activity())
        except Exception:
            pass
    return quotas


def _health_summary(runtime: Any) -> dict[str, Any]:
    settings = getattr(runtime, "settings", None)
    data = getattr(settings, "data", None) if settings is not None else None
    data = data if isinstance(data, dict) else {}
    omni = data.get("omni") if isinstance(data.get("omni"), dict) else {}
    features = data.get("features") if isinstance(data.get("features"), dict) else {}

    provider_configured = False
    if settings is not None and callable(getattr(settings, "provider_key", None)):
        try:
            provider_configured = bool(settings.provider_key("omni"))
        except Exception:
            provider_configured = False

    live_state = "stopped"
    try:
        live_state = str(live_facade(runtime).state())
    except Exception:
        live_obj = getattr(runtime, "live", None)
        if live_obj is not None:
            live_state = str(getattr(live_obj, "state", "stopped"))

    return {
        "status": "ok",
        "model": {
            "active_model": str(omni.get("model") or ""),
            "responses_model": str(omni.get("responses_model") or ""),
            "provider_configured": provider_configured,
        },
        "live": {
            "state": live_state,
            "enabled": bool(features.get("live_enabled", False)),
        },
        "quotas": _sanitized_quotas(runtime),
    }


_SPECS: tuple[ControlFieldSpec, ...] = (
    ControlFieldSpec(
        domain="system",
        target="system.health",
        title="系统健康与运行摘要",
        description="只读查看当前模型配置状态、配额计数与直播工作台状态（不含密钥、私网地址或 UID）。",
        value_schema={"type": "object", "additionalProperties": True},
        risk_tier="T0",
        allowed_scopes=["persistent", "session"],
        kind="field",
        settings_href="#settings",
        read_only=True,
    ),
    ControlFieldSpec(
        domain="system",
        target="system.provider_credentials",
        title="模型与网关凭据",
        description="设置或轮换外部推理网关 API 密钥与认证凭据。",
        value_schema={"type": "object", "additionalProperties": True},
        risk_tier="T2",
        allowed_scopes=["persistent"],
        kind="field",
        settings_href="#settings",
        read_only=False,
    ),
    ControlFieldSpec(
        domain="system",
        target="system.gateway_endpoint",
        title="推理网关地址",
        description="修改外部 Omni/LLM 服务网关地址与连接端点。",
        value_schema={"type": "string", "minLength": 1},
        risk_tier="T2",
        allowed_scopes=["persistent"],
        kind="field",
        settings_href="#settings",
        read_only=False,
    ),
    ControlFieldSpec(
        domain="system",
        target="system.bilibili_login",
        title="B 站运营账号登录",
        description="登录、扫码切换或退出当前 B 站运营账号。",
        value_schema={"type": "object", "additionalProperties": True},
        risk_tier="T2",
        allowed_scopes=["persistent"],
        kind="action",
        settings_href="#accounts",
        read_only=False,
    ),
    ControlFieldSpec(
        domain="system",
        target="system.owner_binding",
        title="号主身份绑定",
        description="绑定、更改或解除 B 站号主身份关联。",
        value_schema={"type": "object", "additionalProperties": True},
        risk_tier="T2",
        allowed_scopes=["persistent"],
        kind="field",
        settings_href="#accounts",
        read_only=False,
    ),
    ControlFieldSpec(
        domain="system",
        target="system.database_cleanup",
        title="运行库清理与重置",
        description="不可逆清理或压缩运行库历史数据。",
        value_schema={"type": "object", "additionalProperties": True},
        risk_tier="T2",
        allowed_scopes=["persistent"],
        kind="action",
        settings_href="#settings",
        read_only=False,
    ),
    ControlFieldSpec(
        domain="system",
        target="system.memory_master_switch",
        title="长期记忆总开关",
        description="启用或停用工坊长期记忆整理功能。",
        value_schema={"type": "boolean"},
        risk_tier="T2",
        allowed_scopes=["persistent"],
        kind="field",
        settings_href="#settings",
        read_only=False,
    ),
    ControlFieldSpec(
        domain="system",
        target="system.history_master_switch",
        title="私聊历史引用总开关",
        description="启用或停用跨轮对话历史引用功能。",
        value_schema={"type": "boolean"},
        risk_tier="T2",
        allowed_scopes=["persistent"],
        kind="field",
        settings_href="#settings",
        read_only=False,
    ),
)

_SPEC_BY_TARGET: dict[str, ControlFieldSpec] = {spec.target: spec for spec in _SPECS}


class SystemControlProvider:
    """Minimal P0 system domain control provider (sanitized health + explicit T2 gates)."""

    domain: ControlDomain = "system"

    def specs(self) -> list[ControlFieldSpec]:
        return list(_SPECS)

    def resolve_risk_tier(
        self,
        target: str,
        value: Any = None,
        params: dict[str, Any] | None = None,
    ) -> RiskTier:
        del value, params
        spec = _SPEC_BY_TARGET.get(target)
        if spec is None:
            raise ValueError(f"未知系统控制项：{target}")
        return spec.risk_tier

    def expand_macros(self, ops: list[ControlOp]) -> list[ControlOp]:
        return list(ops)

    def read_snapshot(self, runtime: Any, *, scope: ControlScope = "persistent") -> dict[str, Any]:
        del scope
        return {"system.health": _health_summary(runtime)}

    def read_value(self, runtime: Any, target: str, *, scope: ControlScope = "persistent") -> Any:
        del scope
        spec = _SPEC_BY_TARGET.get(target)
        if spec is None:
            raise ValueError(f"未知系统控制项：{target}")
        if target == "system.health":
            return _health_summary(runtime)
        return {"protected": True, "settings_href": spec.settings_href}

    async def apply_op(
        self,
        runtime: Any,
        op: ControlOp,
        *,
        scope: ControlScope = "persistent",
        schedule_ref: dict[str, Any] | None = None,
    ) -> Any:
        del runtime, scope, schedule_ref
        spec = _SPEC_BY_TARGET.get(op.target)
        if spec is None:
            raise ValueError(f"未知系统控制项：{op.target}")
        if spec.risk_tier == "T2":
            raise PermissionError(f"「{spec.title}」需在工作台 {spec.settings_href} 页面手动设置")
        raise ValueError(f"「{spec.title}」为只读系统状态，不可修改")

    async def clear_overrides(self, runtime: Any) -> dict[str, Any]:
        del runtime
        return {"active": False, "count": 0, "overrides": {}}

    def active_overrides(self, runtime: Any) -> dict[str, Any]:
        del runtime
        return {"active": False, "count": 0, "overrides": {}}

    def internal_only_fields(self) -> dict[str, str]:
        return {}
