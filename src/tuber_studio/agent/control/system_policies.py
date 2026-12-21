"""Project domain-owned policies onto the system control plane."""

import inspect
from typing import Any

from ...infra.media.control_specs import CACHE_CONTROL_SPECS
from ...live.facade import REPLAY_CONTROL_SPECS
from ..agenda.control_specs import AGENDA_CONTROL_SPECS
from ..heartbeat.control_specs import HEARTBEAT_CONTROL_SPECS
from ..skills.control_specs import ARTICLE_CONTROL_SPECS, VIDEO_CONTROL_SPECS
from ..social.control_specs import SOCIAL_CONTROL_SPECS
from ..voice.control_specs import PRIVATE_CALL_CONTROL_SPECS

POLICIES = {
    "articles": ARTICLE_CONTROL_SPECS,
    "agenda": AGENDA_CONTROL_SPECS,
    "replays": REPLAY_CONTROL_SPECS,
    "social": SOCIAL_CONTROL_SPECS,
    "heartbeat": HEARTBEAT_CONTROL_SPECS,
    "private_call": PRIVATE_CALL_CONTROL_SPECS,
    "cache": CACHE_CONTROL_SPECS,
    "remotion_skill": VIDEO_CONTROL_SPECS,
}


def policy_snapshot(runtime: Any, *, scope: str = "persistent") -> dict[str, Any]:
    """Allowlist projected fields. Never serialize a complete service or hidden policy."""
    snapshot = {}
    for service_name, specs in POLICIES.items():
        service = getattr(runtime, service_name, None)
        read = (
            getattr(service, "effective_policy", None)
            if scope == "session" and callable(getattr(service, "effective_policy", None))
            else getattr(service, "policy", None)
        )
        if not callable(read):
            continue
        try:
            policy = read()
        except ValueError:
            continue
        if hasattr(policy, "model_dump"):
            policy = policy.model_dump(mode="json")
        for spec in specs:
            if spec.risk_tier != "T2":
                key = spec.model_binding.split(".", 1)[1]
                snapshot[spec.target] = policy.get(key) if isinstance(policy, dict) else getattr(policy, key)
    return snapshot


def apply_policy_field(runtime: Any, service_name: str, field: str, value: Any, *, scope: str = "persistent") -> Any:
    service = getattr(runtime, service_name)
    configure = service.configure_policy
    params = inspect.signature(configure).parameters
    if "scope" in params:
        updated = configure({field: value}, scope=scope)
    else:
        updated = configure({field: value})
    return getattr(updated, field)


def system_active_overrides(runtime: Any) -> dict[str, Any]:
    social = getattr(runtime, "social", None)
    if social is not None and callable(getattr(social, "active_overrides", None)):
        try:
            return social.active_overrides()
        except ValueError:
            pass
    return {"active": False, "count": 0, "overrides": {}}


def clear_system_overrides(runtime: Any) -> dict[str, Any]:
    social = getattr(runtime, "social", None)
    if social is not None and callable(getattr(social, "clear_overrides", None)):
        try:
            return social.clear_overrides()
        except ValueError:
            pass
    return {"active": False, "count": 0, "overrides": {}}
