"""System domain ControlFieldSpecs (sanitized read-only health + explicit T2 boundaries)."""

from __future__ import annotations

import re
import time
from typing import Any

from ...core.control_plane import (
    ControlDomain,
    ControlFieldSpec,
    ControlOp,
    ControlScope,
    RiskTier,
)
from ...live.facade import live_facade
from ...operations import facade as ops_facade

try:
    from ...persona.control_specs import active_persona_overrides as _active_persona_overrides
except ImportError:  # pragma: no cover - allows isolated branch checks before P2-A merge
    _active_persona_overrides = None

_URL_PATTERN = re.compile(r"https?://[^\s'\"<>]+", re.I)
_IP_PATTERN = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}(?::\d+)?\b")
_SECRET_PATTERN = re.compile(r"\b(?:sk-[A-Za-z0-9_-]{8,}|Bearer\s+[^\s]+)\b", re.I)


def _sanitize_text(value: Any, *, max_len: int = 200) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    if not cleaned:
        return None
    cleaned = _URL_PATTERN.sub("[redacted-url]", cleaned)
    cleaned = _IP_PATTERN.sub("[redacted-ip]", cleaned)
    cleaned = _SECRET_PATTERN.sub("[redacted-secret]", cleaned)
    return cleaned[:max_len]


def _sanitize_override_summary(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        return {"active": False, "count": 0, "keys": []}
    flat = raw.get("flat_overrides") if isinstance(raw.get("flat_overrides"), dict) else {}
    overrides = raw.get("overrides") if isinstance(raw.get("overrides"), dict) else {}
    keys = sorted(str(k) for k in (flat.keys() if flat else overrides.keys()))
    out: dict[str, Any] = {
        "active": bool(raw.get("active", False)),
        "scope": raw.get("scope"),
        "count": int(raw.get("count", len(keys)) or 0),
        "keys": keys,
    }
    if raw.get("preset_id") is not None:
        out["preset_id"] = raw.get("preset_id")
    if raw.get("schedule_id") is not None:
        out["schedule_id"] = raw.get("schedule_id")
    return out


def _context_card_summary(ctx_mgr: Any) -> dict[str, Any] | None:
    if ctx_mgr is None or not callable(getattr(ctx_mgr, "status", None)):
        return None
    try:
        raw = ctx_mgr.status()
    except Exception:
        return None
    if not isinstance(raw, dict):
        return None
    out: dict[str, Any] = {}
    for key in ("capacity_source", "verified", "context_tokens", "native_context_tokens", "server_context_tokens"):
        if key in raw and raw[key] is not None:
            out[key] = raw[key]
    return out or None


def _provider_probe_summary(provider: Any) -> dict[str, Any]:
    if provider is None:
        return {}
    out: dict[str, Any] = {}
    for attr in ("model", "capacity_verified", "capacity_source", "server_tokens"):
        val = getattr(provider, attr, None)
        if isinstance(val, (str, int, float, bool)):
            out[attr] = val
    for lat_attr in ("last_latency_ms", "latency_ms"):
        val = getattr(provider, lat_attr, None)
        if isinstance(val, (int, float)) and not isinstance(val, bool):
            out["latency_ms"] = round(float(val), 2)
            break
    err = _sanitize_text(getattr(provider, "profile_error", None) or getattr(provider, "last_error", None))
    if err:
        out["error"] = err
    return out


def _gateway_health(runtime: Any, *, provider_configured: bool) -> dict[str, Any]:
    fg_probe = None
    probe = getattr(runtime, "connection_probe", None)
    if probe is not None and callable(getattr(probe, "done", None)) and probe.done():
        try:
            if not probe.cancelled() and probe.exception() is None:
                res = probe.result()
                if isinstance(res, dict):
                    fg_probe = {
                        "available": bool(res.get("available")),
                        "context_tokens": res.get("context_tokens"),
                        "error": _sanitize_text(res.get("error")),
                    }
        except Exception:
            fg_probe = None

    diag_raw = getattr(runtime, "gateway_diagnostics", None) or getattr(runtime, "diagnostics", None)
    if callable(diag_raw):
        try:
            diag_raw = diag_raw()
        except Exception:
            diag_raw = None
    diag: dict[str, Any] = {}
    if isinstance(diag_raw, dict):
        for key in ("available", "connected", "foreground_available", "background_available", "latency_ms", "checked_at"):
            val = diag_raw.get(key)
            if isinstance(val, (bool, int, float)) or val is None:
                if val is not None:
                    diag[key] = val
        if err := _sanitize_text(diag_raw.get("error") or diag_raw.get("last_error")):
            diag["error"] = err

    llm_summary = _provider_probe_summary(getattr(runtime, "llm", None))
    chat_summary = _provider_probe_summary(getattr(runtime, "chat_llm", None))
    bg_summary = _provider_probe_summary(getattr(runtime, "operation_llm", None))
    latency_ms = diag.get("latency_ms") or chat_summary.get("latency_ms") or llm_summary.get("latency_ms") or bg_summary.get("latency_ms")
    fg_avail = diag.get("foreground_available")
    if fg_avail is None and fg_probe is not None:
        fg_avail = fg_probe.get("available")
    if fg_avail is None and "capacity_verified" in llm_summary:
        fg_avail = bool(llm_summary["capacity_verified"])
    bg_avail = diag.get("background_available")
    if bg_avail is None and "capacity_verified" in bg_summary:
        bg_avail = bool(bg_summary["capacity_verified"])

    last_error = (
        diag.get("error")
        or (fg_probe or {}).get("error")
        or chat_summary.get("error")
        or bg_summary.get("error")
        or llm_summary.get("error")
        or _sanitize_text(getattr(runtime, "error", None))
    )
    connected = diag.get("connected")
    if connected is None:
        connected = fg_avail if fg_avail is not None else provider_configured
    return {
        "connected": bool(connected),
        "provider_configured": provider_configured,
        "foreground_available": fg_avail,
        "background_available": bg_avail,
        "latency_ms": latency_ms,
        "checked_at": diag.get("checked_at"),
        "last_error": last_error,
    }


def _sanitized_operations_health(runtime: Any) -> tuple[dict[str, Any], dict[str, Any]]:
    browsing = getattr(runtime, "browsing", None)
    quotas: dict[str, Any] = {}
    cooldowns: dict[str, Any] = {}
    visibility_risk: dict[str, Any] | None = None
    active_schedules_count = 0
    scheduled_count = 0
    op_state = "off"
    op_enabled = False
    op_emergency = False
    discovery_enabled = False
    inbox_enabled = False
    vision_caps: dict[str, Any] | None = None
    overrides_summary: dict[str, Any] = {"active": False, "count": 0, "keys": []}

    if browsing is not None:
        status_dict: dict[str, Any] = {}
        try:
            raw_status = ops_facade.browsing_status(browsing)
            if isinstance(raw_status, dict):
                status_dict = raw_status
        except Exception:
            status_dict = {}

        ctrl_policy: dict[str, Any] = {}
        try:
            ctrl_policy = ops_facade.control_policy(browsing) or {}
        except Exception:
            ctrl_policy = {}
        if not ctrl_policy and isinstance(status_dict.get("policy"), dict):
            ctrl_policy = status_dict["policy"]

        op_enabled = bool(ctrl_policy.get("enabled", False))
        op_emergency = bool(ctrl_policy.get("emergency", False))
        if isinstance(status_dict.get("state"), str):
            op_state = status_dict["state"]

        for key in (
            "max_per_hour",
            "max_per_day",
            "direct_quota_reserve",
            "recipient_cooldown_seconds",
            "min_comment_interval_seconds",
            "min_reaction_interval_seconds",
        ):
            val = ctrl_policy.get(key)
            if isinstance(val, (int, float)) and not isinstance(val, bool):
                quotas[key] = val

        try:
            policy = ops_facade.browsing_policy(browsing)
            for key in ("daily_watch_limit", "max_reads", "candidate_limit"):
                if key in policy and isinstance(policy[key], (int, float)) and not isinstance(policy[key], bool):
                    quotas[key] = policy[key]
            discovery_enabled = bool(policy.get("discovery_enabled", False))
            inbox_enabled = bool(policy.get("inbox_enabled", False))
        except Exception:
            pass

        try:
            snap = ops_facade.operation_status_snapshot(browsing)
            if isinstance(snap, dict):
                if isinstance(snap.get("state"), str):
                    op_state = snap["state"]
                discovery_enabled = bool(snap.get("discovery_enabled", discovery_enabled))
                inbox_enabled = bool(snap.get("inbox_enabled", inbox_enabled))
                for key in ("watched_today", "comments_today", "replies_today", "remaining_watch"):
                    if key in snap and isinstance(snap[key], (int, float)) and not isinstance(snap[key], bool):
                        quotas[key] = snap[key]
                read_gate = snap.get("read_gate")
                if isinstance(read_gate, dict):
                    backoff = read_gate.get("discovery_backoff")
                    if isinstance(backoff, dict) and backoff.get("until") is not None:
                        cooldowns["discovery_read_cooldown_until"] = backoff.get("until")
        except Exception:
            pass

        if isinstance(status_dict.get("discovery"), dict):
            discovery_enabled = bool(status_dict["discovery"].get("enabled", discovery_enabled))
            if status_dict["discovery"].get("read_cooldown_until") is not None:
                cooldowns["discovery_read_cooldown_until"] = status_dict["discovery"].get("read_cooldown_until")
        if isinstance(status_dict.get("inbox"), dict):
            inbox_enabled = bool(status_dict["inbox"].get("enabled", inbox_enabled))
        if status_dict.get("comment_cooldown_until") is not None:
            cooldowns["comment_cooldown_until"] = status_dict.get("comment_cooldown_until")
        cooldowns.setdefault("recipient_cooldown_seconds", quotas.get("recipient_cooldown_seconds"))
        cooldowns.setdefault("min_comment_interval_seconds", quotas.get("min_comment_interval_seconds"))
        cooldowns.setdefault("min_reaction_interval_seconds", quotas.get("min_reaction_interval_seconds"))

        if isinstance(status_dict.get("vision"), dict):
            vision_caps = {
                k: v
                for k, v in status_dict["vision"].items()
                if isinstance(v, (bool, int, float, str)) and not any(tok in str(k).lower() for tok in ("url", "host", "key", "path"))
            }

        account_id = getattr(browsing, "account", None) or ctrl_policy.get("account_id") or ""
        sends = getattr(browsing, "sends", None)
        if sends is not None:
            now = time.time()
            if callable(getattr(sends, "_account_non_reaction_writes", None)) and account_id:
                try:
                    writes = sends._account_non_reaction_writes(account_id, now)
                    in_flight_hour = sum(w["resolved_status"] == "sending" and w["started_at"] <= now - 3600 for w in writes)
                    in_flight_day = sum(w["resolved_status"] == "sending" and w["started_at"] <= now - 86400 for w in writes)
                    quotas["used_per_hour"] = sum(w["started_at"] > now - 3600 for w in writes) + in_flight_hour
                    quotas["used_per_day"] = sum(w["started_at"] > now - 86400 for w in writes) + in_flight_day
                except Exception:
                    pass
            if callable(getattr(sends, "visibility_risk_status", None)) and account_id:
                try:
                    raw_risk = sends.visibility_risk_status(account_id, now=now)
                    if isinstance(raw_risk, dict):
                        visibility_risk = {
                            "active": bool(raw_risk.get("active", False)),
                            "streak": int(raw_risk.get("streak") or 0),
                            "threshold": int(raw_risk.get("threshold") or 0),
                            "downgraded": bool(raw_risk.get("downgraded", False)),
                            "cooldown_until": raw_risk.get("cooldown_until"),
                            "last_status": raw_risk.get("last_status"),
                            "reason": _sanitize_text(raw_risk.get("reason")),
                        }
                except Exception:
                    pass

        try:
            schedules = ops_facade.list_operation_schedules(browsing, include_finished=False)
            active_schedules_count = sum(1 for item in schedules if isinstance(item, dict) and item.get("status") == "active")
            scheduled_count = sum(1 for item in schedules if isinstance(item, dict) and item.get("status") == "scheduled")
        except Exception:
            pass

        quotas.setdefault("used_per_hour", 0)
        quotas.setdefault("used_per_day", 0)

    if getattr(ops_facade, "operations_facade", None) is not None and browsing is not None:
        try:
            facade = ops_facade.operations_facade(runtime)
            if callable(getattr(facade, "active_overrides", None)):
                overrides_summary = _sanitize_override_summary(facade.active_overrides())
        except Exception:
            pass

    quotas["cooldowns"] = {k: v for k, v in cooldowns.items() if v is not None}

    tasks = getattr(runtime, "tasks", None)
    if tasks is not None and callable(getattr(tasks, "activity", None)):
        try:
            quotas["active_tasks"] = len(tasks.activity())
        except Exception:
            pass

    ops_health = {
        "state": op_state,
        "enabled": op_enabled,
        "emergency": op_emergency,
        "discovery_enabled": discovery_enabled,
        "inbox_enabled": inbox_enabled,
        "quotas": quotas,
        "cooldowns": quotas["cooldowns"],
        "visibility_risk": visibility_risk or {"active": False, "streak": 0, "downgraded": False},
        "active_schedules_count": active_schedules_count,
        "scheduled_schedules_count": scheduled_count,
        "active_overrides": overrides_summary,
    }
    if vision_caps is not None:
        ops_health["vision"] = vision_caps
    return quotas, ops_health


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
    live_schedules_count = 0
    live_overrides: dict[str, Any] = {"active": False, "count": 0, "keys": []}
    try:
        lf = live_facade(runtime)
        live_state = str(lf.state())
        if callable(getattr(lf, "list_live_schedules", None)):
            live_schedules_count = sum(
                1
                for item in lf.list_live_schedules()
                if isinstance(item, dict) and item.get("status") in {"active", "scheduled"}
            )
        if callable(getattr(lf, "active_overrides", None)):
            live_overrides = _sanitize_override_summary(lf.active_overrides())
    except Exception:
        live_obj = getattr(runtime, "live", None)
        if live_obj is not None:
            live_state = str(getattr(live_obj, "state", "stopped"))

    quotas, operations_health = _sanitized_operations_health(runtime)
    persona_overrides: dict[str, Any] = {"active": False, "count": 0, "keys": []}
    if callable(_active_persona_overrides):
        try:
            store = getattr(runtime, "store", None)
            if store is not None:
                persona_overrides = _sanitize_override_summary(_active_persona_overrides(store))
        except Exception:
            pass
    gateway = _gateway_health(runtime, provider_configured=provider_configured)
    video_opts = omni.get("video_options") if isinstance(omni.get("video_options"), dict) else {}

    chat_model = str(
        getattr(getattr(runtime, "chat_llm", None), "model", None)
        or omni.get("responses_model")
        or omni.get("model")
        or ""
    )
    background_model = str(
        getattr(getattr(runtime, "operation_llm", None), "model", None)
        or omni.get("responses_model")
        or ""
    )
    vision_model = str(video_opts.get("model") or omni.get("responses_model") or omni.get("model") or "")
    deployment_mode = str(getattr(runtime, "deployment_mode", None) or "service")

    vision_info: dict[str, Any] = {"model": vision_model}
    if "vision" in operations_health:
        vision_info["capabilities"] = operations_health.pop("vision")
    elif (vp := getattr(runtime, "visual_provider", None)) is not None and callable(getattr(vp, "capabilities", None)):
        try:
            raw_caps = vp.capabilities()
            if isinstance(raw_caps, dict):
                vision_info["capabilities"] = {
                    k: v
                    for k, v in raw_caps.items()
                    if isinstance(v, (bool, int, float, str)) and not any(tok in str(k).lower() for tok in ("url", "host", "key", "path"))
                }
        except Exception:
            pass

    cards: dict[str, Any] = {}
    if fg_card := _context_card_summary(getattr(runtime, "context", None)):
        cards["foreground"] = fg_card
    if bg_card := _context_card_summary(getattr(runtime, "operation_context", None)):
        cards["background"] = bg_card

    overall_status = "degraded" if (
        operations_health.get("emergency")
        or gateway.get("foreground_available") is False
        or gateway.get("last_error")
    ) else "ok"

    return {
        "status": overall_status,
        "deployment": {
            "mode": deployment_mode,
            "live_enabled": bool(features.get("live_enabled", False)),
            "provider_configured": provider_configured,
        },
        "model": {
            "active_model": str(omni.get("model") or ""),
            "responses_model": str(omni.get("responses_model") or ""),
            "chat_model": chat_model,
            "background_model": background_model,
            "vision_model": vision_model,
            "provider_configured": provider_configured,
            "deployment_mode": deployment_mode,
            "cards": cards,
            "vision": vision_info,
        },
        "gateway": gateway,
        "live": {
            "state": live_state,
            "enabled": bool(features.get("live_enabled", False)),
            "active_schedules_count": live_schedules_count,
            "active_overrides": live_overrides,
        },
        "operations": operations_health,
        "quotas": quotas,
        "overrides": {
            "live": live_overrides,
            "operations": operations_health["active_overrides"],
            "persona": persona_overrides,
        },
        "schedules": {
            "live_active_count": live_schedules_count,
            "operations_active_count": operations_health["active_schedules_count"] + operations_health["scheduled_schedules_count"],
            "total_active_count": (
                live_schedules_count
                + operations_health["active_schedules_count"]
                + operations_health["scheduled_schedules_count"]
            ),
        },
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
