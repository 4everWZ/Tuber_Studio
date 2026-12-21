"""Runtime container and bootstrap wiring for L2 persona FSM, affect buffer, compiler, and observer."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from .affect import AffectRingBuffer
from .compiler import PersonaPromptCompiler
from .models import FSMRules, ObserverResult, ObserverSettings
from .observer import NeutralObserverService
from .rules_loader import load_fsm_rules

PERSONA_MEMORY_DREAMING_ENABLED_KEY = "persona_memory_dreaming_enabled"
DEFAULT_MEMORY_DREAMING_ENABLED = True


def read_memory_dreaming_enabled(store: Any) -> bool:
    """The current boolean takes precedence; old installations used a dotted name."""
    if callable(getattr(store, "get", None)):
        for key in (PERSONA_MEMORY_DREAMING_ENABLED_KEY, "persona.memory_dreaming_enabled"):
            raw = store.get(key, None)
            if type(raw) is bool:
                return raw
    return DEFAULT_MEMORY_DREAMING_ENABLED


OBSERVER_ENABLED_STORE_KEY = "persona_observer_enabled"
DEFAULT_OBSERVER_ENABLED = True


def read_observer_enabled(store: Any) -> bool:
    """Read persistent observer.enabled flag from store without importing L2 control_overrides."""
    if store is None or not callable(getattr(store, "get", None)):
        return DEFAULT_OBSERVER_ENABLED
    raw = store.get(OBSERVER_ENABLED_STORE_KEY, DEFAULT_OBSERVER_ENABLED)
    return raw if type(raw) is bool else DEFAULT_OBSERVER_ENABLED


@dataclass
class PersonaRuntime:
    """Coordinated L2 persona runtime services attached to app Runtime."""

    rules: FSMRules
    affect: AffectRingBuffer
    compiler: PersonaPromptCompiler
    observer: NeutralObserverService


def build_persona_runtime(
    settings: Any,
    store: Any,
    *,
    llm_provider: Any = None,
    observer_enabled: bool | None = None,
) -> PersonaRuntime:
    """Instantiate AffectRingBuffer, PersonaPromptCompiler, and NeutralObserverService."""
    del settings
    rules = load_fsm_rules()
    affect = AffectRingBuffer(rules=rules)
    compiler = PersonaPromptCompiler(rules=rules)
    effective_provider = (
        llm_provider
        if llm_provider is not None and getattr(llm_provider, "supports_memory_organization", True)
        else None
    )
    enabled = read_observer_enabled(store) if observer_enabled is None else bool(observer_enabled)
    observer = NeutralObserverService(
        provider=effective_provider,
        settings=ObserverSettings(enabled=enabled),
        rules=rules,
    )
    return PersonaRuntime(
        rules=rules,
        affect=affect,
        compiler=compiler,
        observer=observer,
    )


def schedule_runtime_post_turn(
    runtime: Any,
    *,
    channel: str,
    character_id: str,
    platform: str,
    uid: str | None,
    display_name: str = "",
    account_id: str = "",
    user_text: str,
    assistant_text: str,
    source_id: str | None = None,
    context_summary: str | None = None,
    authorized: Callable[[], bool] | None = None,
    affect_key: str | None = None,
) -> asyncio.Task[ObserverResult | None] | None:
    """Observe authenticated inbound evidence only. An operation draft has no delivery receipt."""
    uid_str = str(uid or "").strip()
    if not (uid_str and source_id and user_text.strip() and assistant_text.strip()):
        return None
    persona_rt = getattr(runtime, "persona_runtime", None)
    observer = getattr(persona_rt, "observer", None)
    if observer is None or not callable(getattr(observer, "schedule_post_turn", None)):
        return None
    rels = runtime.relationships
    scope = (account_id, character_id, platform, uid_str)
    revision = rels.profile_revision(*scope)
    if (authorized and not authorized()) or not rels.view(character_id, platform, uid_str, account_id=account_id):
        return None
    affect = getattr(persona_rt, "affect", None)
    key = affect_key or f"{account_id or ''}:{character_id}:{platform}:{uid_str}"

    def _on_result(result: ObserverResult) -> None:
        if (authorized and not authorized()) or revision != rels.profile_revision(*scope):
            return
        if result.events or result.candidate_beliefs or (channel == "owner_chat" and authorized):
            rels.apply_semantic_events(
                character_id, platform, uid_str, display_name, result.events,
                account_id=account_id, source_id=source_id, channel=channel, user_text=user_text,
                candidate_beliefs=result.candidate_beliefs,
                on_accepted=(lambda event: affect.ingest_event(key, event)) if affect is not None else None,
            )

    from ...core.turns import model_request_guard

    def eligible():
        if authorized and not authorized():
            return False
        ops = getattr(runtime, "operations", None)
        window = getattr(ops, "autonomous_window_open", None)
        return channel == "owner_chat" or not callable(window) or (ops.accepting_work and window())

    def check():
        if not eligible():
            raise ValueError("本轮互动观察已结束")

    if not eligible():
        return None
    with model_request_guard(check):
        return observer.schedule_post_turn(
            channel=channel,
            user_text=user_text,
            assistant_text=assistant_text if channel == "owner_chat" and authorized is not None else "",
            source_id=source_id,
            context_summary=context_summary,
            on_result=_on_result,
        )
