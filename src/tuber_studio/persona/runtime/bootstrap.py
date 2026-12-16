"""Runtime container and bootstrap wiring for L2 persona FSM, affect buffer, compiler, and observer."""

from __future__ import annotations

import asyncio
import inspect
from dataclasses import dataclass
from typing import Any

from .affect import AffectRingBuffer
from .compiler import PersonaPromptCompiler
from .models import FSMRules, ObserverResult, ObserverSettings
from .observer import NeutralObserverService
from .rules_loader import load_fsm_rules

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
) -> asyncio.Task[ObserverResult | None] | None:
    """Dispatch non-blocking post-turn neutral observation when persona_runtime is attached."""
    if not (assistant_text or "").strip():
        return None
    persona_rt = getattr(runtime, "persona_runtime", None)
    observer = getattr(persona_rt, "observer", None)
    if observer is None or not callable(getattr(observer, "schedule_post_turn", None)):
        return None

    affect = getattr(persona_rt, "affect", None)
    rules = getattr(persona_rt, "rules", None) or getattr(observer, "rules", None)
    uid_str = str(uid or "").strip()
    affect_key = f"{account_id or ''}:{character_id}:{platform}:{uid_str}"

    def _on_result(result: ObserverResult) -> None:
        if affect is not None and result.events:
            for ev in result.events:
                affect.ingest_event(affect_key, ev, rules=rules)
        rels = getattr(runtime, "relationships", None)
        apply_fn = getattr(rels, "apply_semantic_events", None)
        if not (uid_str and callable(apply_fn) and (result.events or result.candidate_beliefs)):
            return
        kwargs: dict[str, Any] = {
            "account_id": str(account_id or ""),
            "source_id": str(source_id or ""),
        }
        try:
            params = inspect.signature(apply_fn).parameters
            accepts_candidates = "candidate_beliefs" in params or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
            )
        except (TypeError, ValueError):
            accepts_candidates = False
        if accepts_candidates:
            kwargs["candidate_beliefs"] = result.candidate_beliefs
        apply_fn(
            character_id,
            platform,
            uid_str,
            display_name,
            result.events,
            **kwargs,
        )

    return observer.schedule_post_turn(
        channel=channel,
        user_text=user_text,
        assistant_text=assistant_text,
        source_id=source_id,
        context_summary=context_summary,
        on_result=_on_result,
    )
