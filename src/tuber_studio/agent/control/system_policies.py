"""Project domain-owned policies onto the system control plane."""

from typing import Any

from ...infra.media.control_specs import CACHE_CONTROL_SPECS
from ...live.facade import REPLAY_CONTROL_SPECS
from ..agenda.control_specs import AGENDA_CONTROL_SPECS
from ..heartbeat.control_specs import HEARTBEAT_CONTROL_SPECS
from ..skills.control_specs import ARTICLE_CONTROL_SPECS, VIDEO_CONTROL_SPECS
from ..social.control_specs import SOCIAL_CONTROL_SPECS

POLICIES = {
    "articles": ARTICLE_CONTROL_SPECS,
    "agenda": AGENDA_CONTROL_SPECS,
    "replays": REPLAY_CONTROL_SPECS,
    "social": SOCIAL_CONTROL_SPECS,
    "heartbeat": HEARTBEAT_CONTROL_SPECS,
    "cache": CACHE_CONTROL_SPECS,
    "remotion_skill": VIDEO_CONTROL_SPECS,
}


def policy_snapshot(runtime: Any) -> dict[str, Any]:
    """Allowlist projected fields. Never serialize a complete service or hidden policy."""
    snapshot = {}
    for service_name, specs in POLICIES.items():
        read = getattr(getattr(runtime, service_name, None), "policy", None)
        if not callable(read):
            continue
        policy = read()
        if hasattr(policy, "model_dump"):
            policy = policy.model_dump(mode="json")
        for spec in specs:
            if spec.risk_tier != "T2":
                key = spec.model_binding.split(".", 1)[1]
                snapshot[spec.target] = policy.get(key) if isinstance(policy, dict) else getattr(policy, key)
    return snapshot
