"""Reasoning preferences are independent of a provider's model alias or token budget."""

from contextlib import contextmanager
from contextvars import ContextVar

import httpx

from ...core.config import responses_profile
from .http_api import api_client, inference_model_card

DEFAULT_EFFORT = "high"
EFFORTS = ("low", "medium", "high", "xhigh")
PREFERENCE_KEY = "inference_efforts"
_effort = ContextVar("inference_effort", default=DEFAULT_EFFORT)


def current_efforts(store) -> dict[str, str]:
    saved = store.get(PREFERENCE_KEY, {}) if store is not None else {}
    return {
        key: saved[key] if isinstance(saved, dict) and saved.get(key) in EFFORTS else DEFAULT_EFFORT
        for key in ("chat_effort", "subagent_effort")
    }


def requested_effort() -> str:
    return _effort.get()


@contextmanager
def effort_scope(effort: str):
    """Snapshot one preference per turn or delegated step, including its tool results."""
    if effort not in EFFORTS:
        raise ValueError("未知推理强度")
    token = _effort.set(effort)
    try:
        yield
    finally:
        _effort.reset(token)


async def supported_efforts(settings) -> tuple[str, ...]:
    """Only advertise the choices reported by the configured text engine."""
    config = responses_profile(settings.data["omni"])
    try:
        async with api_client(config, settings.provider_key("omni")) as client:
            card = await inference_model_card(client, config["model"])
    except (httpx.HTTPError, ValueError, RuntimeError):
        return ()
    return card_efforts(card)


def card_efforts(card) -> tuple[str, ...]:
    levels = card.get("reasoning_efforts")
    return tuple(level for level in EFFORTS if level in levels) if isinstance(levels, list) else ()
