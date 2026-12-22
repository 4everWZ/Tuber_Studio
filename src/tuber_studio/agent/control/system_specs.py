"""System domain ControlFieldSpecs (sanitized read-only health + explicit T2 boundaries)."""

from __future__ import annotations

import re
import time
from copy import deepcopy
from typing import Any

from ...core.control_plane import (
    ControlDomain,
    ControlFieldSpec,
    ControlOp,
    ControlScope,
    RiskTier,
)
from ...core.control_specs import BACKUP_ROTATION_SPEC, DATABASE_CLEANUP_SPEC
from ...infra.media.control_specs import CACHE_CLEANUP_SPEC
from ...live.facade import REPLAY_OWNER_ACTIONS, live_facade
from ...operations import facade as ops_facade
from ..skills.control_specs import ARTICLE_SUBMISSION_SPEC, VIDEO_SUBMISSION_SPEC
from ..social.control_specs import SOCIAL_OWNER_ACTIONS
from .reasoning import control_specs as reasoning
from .system_policies import (
    POLICIES as _POLICIES,
)
from .system_policies import (
    apply_policy_field as _apply_policy_field,
)
from .system_policies import (
    clear_system_overrides as _clear_system_overrides,
)
from .system_policies import (
    policy_snapshot as _policy_snapshot,
)
from .system_policies import (
    system_active_overrides as _system_active_overrides,
)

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
    status_dict: dict[str, Any] = {}
    op_enabled = False
    op_emergency = False
    discovery_enabled = False
    inbox_enabled = False
    vision_caps: dict[str, Any] | None = None
    overrides_summary: dict[str, Any] = {"active": False, "count": 0, "keys": []}

    if browsing is not None:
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
        "visibility_risk": visibility_risk or {"active": False, "streak": 0},
        "active_schedules_count": active_schedules_count,
        "scheduled_schedules_count": scheduled_count,
        "active_overrides": overrides_summary,
    }
    window = status_dict.get("autonomous_window")
    pressure = window.get("storage_pressure") if isinstance(window, dict) else None
    if isinstance(pressure, dict) and pressure.get("state") in ("normal", "conserve", "critical", "unknown"):
        ops_health["storage_pressure"] = pressure["state"]
    if vision_caps is not None:
        ops_health["vision"] = vision_caps
    return quotas, ops_health


def _creative_capacity(runtime):
    space = getattr(runtime, "creative_space", None)
    if space is None:
        return {}
    try:
        return space.status().model_dump(include={
            "quota_bytes", "used_bytes", "reserved_bytes", "available_bytes", "protected_bytes",
            "reclaimable_bytes", "over_quota_bytes",
        })
    except (OSError, ValueError):
        return {"unavailable": True}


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
        "creative_space": _creative_capacity(runtime),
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
    *reasoning.REASONING_CONTROL_SPECS,
    *(spec for specs in _POLICIES.values() for spec in specs),
    VIDEO_SUBMISSION_SPEC,
    ARTICLE_SUBMISSION_SPEC,
    CACHE_CLEANUP_SPEC,
    *REPLAY_OWNER_ACTIONS,
    *SOCIAL_OWNER_ACTIONS,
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
    DATABASE_CLEANUP_SPEC,
    BACKUP_ROTATION_SPEC,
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
    ControlFieldSpec(
        domain="system",
        target="system.plugins",
        title="插件注册与健康状态",
        description="只读查看各扩展域已注册插件的启用状态与健康检查摘要。",
        value_schema={"type": "object", "additionalProperties": True},
        risk_tier="T0",
        allowed_scopes=["persistent", "session"],
        kind="field",
        settings_href="#settings",
        read_only=True,
    ),
    ControlFieldSpec(
        domain="system",
        target="system.plugin_toggle",
        title="插件启停控制",
        description="启用或停用指定扩展域的非高风险插件（需遵循直播互斥约束）。",
        value_schema={
            "type": "object",
            "properties": {
                "domain": {"type": "string", "minLength": 1},
                "plugin_id": {"type": "string", "minLength": 1},
                "enabled": {"type": "boolean"},
            },
            "additionalProperties": False,
        },
        risk_tier="T0",
        allowed_scopes=["persistent"],
        kind="action",
        settings_href="#settings",
        read_only=False,
    ),
)

_SPEC_BY_TARGET: dict[str, ControlFieldSpec] = {spec.target: spec for spec in _SPECS}


class PluginNotFoundError(LookupError):
    """Raised when a plugin domain or plugin id is not registered on runtime.plugins."""


class PluginConflictError(ValueError):
    """Raised when toggling or configuring a live plugin violates two-layer mutex rules."""

    def __init__(self, message: str, *, conflicts: list[dict[str, Any]] | None = None) -> None:
        super().__init__(message)
        self.conflicts = list(conflicts or [])


def _payload_has_t2_flag(payload: Any) -> bool:
    if not isinstance(payload, dict):
        return False
    risk_tier = payload.get("risk_tier")
    if isinstance(risk_tier, str) and risk_tier.strip().upper() == "T2":
        return True
    return bool(payload.get("t2") is True or payload.get("requires_t2") is True)


def _plugin_is_t2(meta: Any, plugin_obj: Any = None, payload: Any = None) -> bool:
    if _payload_has_t2_flag(payload):
        return True
    if meta is not None:
        meta_tier = getattr(meta, "risk_tier", None)
        if isinstance(meta_tier, str) and meta_tier.strip().upper() == "T2":
            return True
        caps = getattr(meta, "capabilities", ()) or ()
        if any(str(cap).strip().upper() in {"T2", "RISK_TIER:T2", "TIER:T2"} for cap in caps):
            return True
        schema = getattr(meta, "config_schema", None)
        if isinstance(schema, dict):
            for key in ("risk_tier", "x-risk-tier"):
                val = schema.get(key)
                if isinstance(val, str) and val.strip().upper() == "T2":
                    return True
    if plugin_obj is not None:
        obj_tier = getattr(plugin_obj, "risk_tier", None)
        if isinstance(obj_tier, str) and obj_tier.strip().upper() == "T2":
            return True
        if getattr(plugin_obj, "requires_t2", False) is True:
            return True
    return False


def _sanitized_plugins_summary(runtime: Any) -> dict[str, Any]:
    hub = getattr(runtime, "plugins", None)
    if hub is None:
        return {"domains": [], "plugins": [], "health": []}
    domains = [str(d) for d in hub.domains()]
    plugins: list[dict[str, Any]] = []
    for meta in hub.list_all_meta():
        dumped = meta.model_dump(mode="json") if hasattr(meta, "model_dump") else dict(meta)
        plugins.append(
            {
                "id": str(dumped.get("id") or ""),
                "domain": str(dumped.get("domain") or ""),
                "name": _sanitize_text(dumped.get("name"), max_len=120) or str(dumped.get("id") or ""),
                "version": str(dumped.get("version") or "1.0.0"),
                "description": _sanitize_text(dumped.get("description")) or "",
                "default_enabled": bool(dumped.get("default_enabled", True)),
                "requires": [str(r) for r in (dumped.get("requires") or [])],
                "capabilities": [str(c) for c in (dumped.get("capabilities") or [])],
                "origin": str(dumped.get("origin") or "builtin"),
            }
        )
    health: list[dict[str, Any]] = []
    for entry in hub.list_all_health():
        dumped = entry.model_dump(mode="json") if hasattr(entry, "model_dump") else dict(entry)
        health.append(
            {
                "plugin_id": str(dumped.get("plugin_id") or ""),
                "domain": str(dumped.get("domain") or ""),
                "enabled": bool(dumped.get("enabled", False)),
                "status": str(dumped.get("status") or "ready"),
                "reason": _sanitize_text(dumped.get("reason")) or "",
                "last_error": _sanitize_text(dumped.get("last_error")),
            }
        )
    return {"domains": domains, "plugins": plugins, "health": health}


def _extract_plugin_toggle_payload(
    value: Any,
    params: dict[str, Any] | None = None,
) -> tuple[str, str, bool, dict[str, Any]]:
    merged: dict[str, Any] = {}
    if isinstance(params, dict):
        merged.update(params)
    if value is not None:
        if not isinstance(value, dict):
            raise ValueError("system.plugin_toggle 参数须为对象")
        merged.update(value)
    raw_domain = merged.get("domain")
    raw_plugin_id = merged.get("plugin_id")
    enabled = merged.get("enabled")
    if not isinstance(raw_domain, str) or not raw_domain.strip():
        raise ValueError("system.plugin_toggle 缺少有效的 domain")
    if not isinstance(raw_plugin_id, str) or not raw_plugin_id.strip():
        raise ValueError("system.plugin_toggle 缺少有效的 plugin_id")
    if not isinstance(enabled, bool):
        raise ValueError("system.plugin_toggle 缺少布尔值 enabled")
    return raw_domain.strip(), raw_plugin_id.strip(), enabled, merged


def _build_live_candidate_config(
    live_registry: Any,
    plugin_id: str,
    *,
    enabled: bool | None = None,
    config: dict[str, Any] | None = None,
) -> Any:
    base = live_registry.base_config()
    enabled_list = list(base.enabled_plugins)
    rotation_pool = list(base.rotation_pool)
    active_slots = dict(base.active_slot_plugins)
    plugin_settings = deepcopy(dict(base.plugin_settings))
    if enabled is True:
        if plugin_id not in enabled_list:
            enabled_list.append(plugin_id)
    elif enabled is False:
        enabled_list = [pid for pid in enabled_list if pid != plugin_id]
        rotation_pool = [pid for pid in rotation_pool if pid != plugin_id]
        active_slots = {slot: pid for slot, pid in active_slots.items() if pid != plugin_id}
    if config is not None:
        plugin_settings[plugin_id] = deepcopy(config)
    return base.model_copy(
        update={
            "enabled_plugins": enabled_list,
            "rotation_pool": rotation_pool,
            "active_slot_plugins": active_slots,
            "plugin_settings": plugin_settings,
        }
    )


def _validate_live_candidate(runtime: Any, live_registry: Any, candidate: Any) -> None:
    if getattr(runtime, "live", None) is not None:
        validation = live_facade(runtime).validate_plugin_config(candidate)
    else:
        validation = live_registry.validate_configuration(candidate, host=None).model_dump()
    if not validation.get("valid"):
        conflicts = list(validation.get("conflicts") or [])
        reasons = "；".join(str(item.get("reason") or "") for item in conflicts if item.get("reason"))
        raise PluginConflictError(
            f"插件配置互斥校验失败: {reasons}" if reasons else "插件配置互斥校验失败",
            conflicts=conflicts,
        )


def apply_runtime_plugin_update(
    runtime: Any,
    domain: str,
    plugin_id: str,
    *,
    enabled: bool | None = None,
    config: dict[str, Any] | None = None,
    validate_schema: Any = None,
) -> dict[str, Any]:
    """Validate and apply enabled/config updates for any plugin on runtime.plugins."""
    if enabled is None and config is None:
        raise ValueError("请至少提供 enabled 或 config 字段")
    hub = getattr(runtime, "plugins", None)
    if hub is None:
        raise PluginNotFoundError("插件中心未初始化")
    registry = hub.get_registry(domain)
    if registry is None:
        raise PluginNotFoundError(f"未知插件域: {domain}")

    meta = next((m for m in registry.list_meta() if m.id == plugin_id), None)
    if meta is None:
        raise PluginNotFoundError(f"未知插件: {domain}.{plugin_id}")

    plugin_obj = registry.get(plugin_id) if callable(getattr(registry, "get", None)) else None
    if _plugin_is_t2(meta, plugin_obj):
        raise PermissionError(f"插件 {domain}.{plugin_id} 属于高风险 T2 配置，需在工作台手动操作")

    if config is not None:
        if not isinstance(config, dict):
            raise ValueError("Plugin config must be a dict")
        schema = getattr(meta, "config_schema", None)
        if isinstance(schema, dict) and schema and callable(validate_schema):
            validate_schema(config, schema, title=meta.name)

    if domain == "live":
        live_registry = getattr(registry, "registry", None)
        if live_registry is not None and getattr(runtime, "live", None) is not None:
            candidate = _build_live_candidate_config(
                live_registry,
                plugin_id,
                enabled=enabled,
                config=config,
            )
            _validate_live_candidate(runtime, live_registry, candidate)
            live_facade(runtime).save_plugin_config(candidate, scope="persistent")
            if enabled is False:
                runtime_slots = getattr(live_registry, "_runtime_active_slots", None)
                if isinstance(runtime_slots, dict):
                    for slot, pid in list(runtime_slots.items()):
                        if pid == plugin_id:
                            runtime_slots.pop(slot, None)
        else:
            if enabled is not None:
                hub.set_enabled(domain, plugin_id, enabled)
            if config is not None:
                hub.set_config(domain, plugin_id, config)
    else:
        if enabled is not None:
            hub.set_enabled(domain, plugin_id, enabled)
        if config is not None:
            hub.set_config(domain, plugin_id, config)

    if domain == "activity" and (agenda := getattr(runtime, "agenda", None)):
        agenda.wake()
    updated_meta = next((m for m in registry.list_meta() if m.id == plugin_id), meta)
    updated_health = next((h for h in registry.list_health() if h.plugin_id == plugin_id), None)
    updated_config = registry.get_config(plugin_id) if callable(getattr(registry, "get_config", None)) else {}
    return {
        "meta": updated_meta,
        "health": updated_health,
        "config": updated_config,
    }


class SystemControlProvider:
    """System domain control provider (sanitized health/plugins + plugin toggle + explicit T2 gates)."""

    domain: ControlDomain = "system"
    validate_selected = staticmethod(reasoning.validate_selected)

    def specs(self) -> list[ControlFieldSpec]:
        return list(_SPECS)

    def resolve_risk_tier(
        self,
        target: str,
        value: Any = None,
        params: dict[str, Any] | None = None,
    ) -> RiskTier:
        spec = _SPEC_BY_TARGET.get(target)
        if spec is None:
            raise ValueError(f"未知系统控制项：{target}")
        if target == "system.plugin_toggle" and (_payload_has_t2_flag(value) or _payload_has_t2_flag(params)):
            return "T2"
        return spec.risk_tier

    def expand_macros(self, ops: list[ControlOp]) -> list[ControlOp]:
        return list(ops)

    def read_snapshot(self, runtime: Any, *, scope: ControlScope = "persistent") -> dict[str, Any]:
        return {
            "system.health": _health_summary(runtime),
            "system.plugins": _sanitized_plugins_summary(runtime),
            **reasoning.snapshot(runtime),
            **_policy_snapshot(runtime, scope=scope),
        }

    def scope_snapshot(self, runtime: Any, *, scope: ControlScope = "persistent") -> dict[str, Any]:
        """Configuration drift excludes transient health counters and connection probes."""
        plugins = _sanitized_plugins_summary(runtime)
        return {
            **reasoning.snapshot(runtime),
            **_policy_snapshot(runtime, scope=scope),
            "plugins": [(item["domain"], item["id"], item["version"]) for item in plugins["plugins"]],
            "enabled": [(item["domain"], item["plugin_id"], item["enabled"]) for item in plugins["health"]],
        }

    def read_value(self, runtime: Any, target: str, *, scope: ControlScope = "persistent") -> Any:
        spec = _SPEC_BY_TARGET.get(target)
        if spec is None:
            raise ValueError(f"未知系统控制项：{target}")
        if target == "system.health":
            return _health_summary(runtime)
        if target == "system.plugins":
            return _sanitized_plugins_summary(runtime)
        if spec in reasoning.REASONING_CONTROL_SPECS:
            return reasoning.snapshot(runtime)[target]
        if spec.risk_tier != "T2" and (spec.read_only or any(spec in specs for specs in _POLICIES.values())):
            return _policy_snapshot(runtime, scope=scope).get(target)
        if target == "system.plugin_toggle":
            summary = _sanitized_plugins_summary(runtime)
            return {
                f"{item['domain']}.{item['plugin_id']}": bool(item["enabled"])
                for item in summary["health"]
            }
        return {"protected": True, "settings_href": spec.settings_href}

    def preview_value(
        self,
        runtime: Any,
        target: str,
        value: Any = None,
        params: dict[str, Any] | None = None,
        *,
        scope: ControlScope = "persistent",
    ) -> Any:
        if target != "system.plugin_toggle":
            return None
        if scope != "persistent":
            raise ValueError(f"「插件启停控制」不支持作用域 {scope}")
        domain, plugin_id, enabled, payload = _extract_plugin_toggle_payload(value, params)
        if _payload_has_t2_flag(payload):
            raise PermissionError("该插件操作标记为高风险 T2，需在工作台手动操作")
        hub = getattr(runtime, "plugins", None)
        if hub is None:
            raise ValueError("插件中心未初始化")
        registry = hub.get_registry(domain)
        if registry is None:
            raise ValueError(f"未知插件域: {domain}")
        meta = next((m for m in registry.list_meta() if m.id == plugin_id), None)
        if meta is None:
            raise ValueError(f"未知插件: {domain}.{plugin_id}")
        plugin_obj = registry.get(plugin_id) if callable(getattr(registry, "get", None)) else None
        if _plugin_is_t2(meta, plugin_obj, payload):
            raise PermissionError(f"插件 {domain}.{plugin_id} 属于高风险 T2 配置，需在工作台手动操作")
        if domain == "live":
            live_registry = getattr(registry, "registry", None)
            if live_registry is not None:
                candidate = _build_live_candidate_config(live_registry, plugin_id, enabled=enabled)
                _validate_live_candidate(runtime, live_registry, candidate)
        return {"domain": domain, "plugin_id": plugin_id, "enabled": enabled}

    async def apply_op(
        self,
        runtime: Any,
        op: ControlOp,
        *,
        scope: ControlScope = "persistent",
        schedule_ref: dict[str, Any] | None = None,
    ) -> Any:
        del schedule_ref
        spec = _SPEC_BY_TARGET.get(op.target)
        if spec is None:
            raise ValueError(f"未知系统控制项：{op.target}")
        if spec.risk_tier == "T2":
            raise PermissionError(f"「{spec.title}」需在工作台 {spec.settings_href} 页面手动设置")
        if spec in reasoning.REASONING_CONTROL_SPECS:
            if scope not in spec.allowed_scopes:
                raise ValueError(f"「{spec.title}」不支持作用域 {scope}")
            return reasoning.apply(runtime, op)
        if op.target == "system.plugin_toggle":
            if scope not in spec.allowed_scopes:
                raise ValueError(f"「{spec.title}」不支持作用域 {scope}")
            domain, plugin_id, enabled, payload = _extract_plugin_toggle_payload(op.value, op.params)
            if _payload_has_t2_flag(payload):
                raise PermissionError(f"「{spec.title}」标记为高风险 T2，需在工作台手动操作")
            try:
                apply_runtime_plugin_update(runtime, domain, plugin_id, enabled=enabled)
            except PluginNotFoundError as exc:
                raise ValueError(str(exc)) from exc
            return {"domain": domain, "plugin_id": plugin_id, "enabled": enabled}
        for service_name, specs in _POLICIES.items():
            if spec in specs and not spec.read_only:
                if scope not in spec.allowed_scopes:
                    raise ValueError(f"「{spec.title}」不支持作用域 {scope}")
                field = spec.model_binding.split(".", 1)[1]
                return _apply_policy_field(runtime, service_name, field, op.value, scope=scope)
        raise ValueError(f"「{spec.title}」为只读系统状态，不可修改")

    async def clear_overrides(self, runtime: Any) -> dict[str, Any]:
        return _clear_system_overrides(runtime)

    def active_overrides(self, runtime: Any) -> dict[str, Any]:
        return _system_active_overrides(runtime)

    def internal_only_fields(self) -> dict[str, str]:
        return {}
