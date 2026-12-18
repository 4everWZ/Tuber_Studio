"""Fault-isolated, zero-persona post-turn semantic observer integrated with L0 PluginRegistry."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from typing import Any, get_args

from ...core.plugins import PluginHealth, PluginMeta, PluginRegistry
from .models import FSMRules, ObserverResult, ObserverSettings, SemanticEventType
from .rules_loader import load_fsm_rules

INTERACTIVE_CHANNEL_ALLOWLIST: frozenset[str] = frozenset(
    {"owner_chat", "operator_chat", "direct_message", "comment_reply", "live"}
)

_EVENT_ENUM: tuple[SemanticEventType, ...] = get_args(SemanticEventType)

OBSERVER_SYSTEM_PROMPT = (
    "You are an objective post-turn interaction analyst. "
    "Analyze the conversation turn neutrally without any character persona, roleplay, or style quirks. "
    "Extract only predefined semantic interaction events and candidate factual beliefs about the speaker. "
    "Evidence must quote the user's exact words. A correction of a past mistake is CORRECTION_RECEIVED. "
    "AGREEMENT_MADE requires an explicit mutual agreement, AGREEMENT_KEPT requires the user's confirmation "
    "of its fulfillment. Omit guesses, requests alone, draft actions and third-party statements. "
    "Output a single JSON object conforming strictly to the provided JSON Schema."
)

OBSERVER_JSON_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["events", "candidate_beliefs"],
    "properties": {
        "events": {
            "type": "array",
            "maxItems": 8,
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["event_type", "confidence", "evidence"],
                "properties": {
                    "event_type": {"type": "string", "enum": list(_EVENT_ENUM)},
                    "confidence": {"type": "number", "minimum": 0.0, "maximum": 1.0},
                    "evidence": {"type": "string", "maxLength": 240},
                },
            },
        },
        "candidate_beliefs": {
            "type": "array",
            "maxItems": 8,
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["subject", "claim", "confidence", "explicit_user_stated"],
                "properties": {
                    "subject": {"type": "string", "minLength": 1, "maxLength": 64},
                    "claim": {"type": "string", "minLength": 1, "maxLength": 240},
                    "confidence": {"type": "number", "minimum": 0.0, "maximum": 1.0},
                    "explicit_user_stated": {"type": "boolean"},
                },
            },
        },
    },
}


class _NeutralObserverPlugin:
    meta = PluginMeta(
        id="neutral_observer",
        domain="observation",
        name="Neutral Post-Turn Observer",
        version="2.0.0",
        description="Zero-persona semantic event and candidate belief extractor.",
        capabilities=["post_turn_observation", "structured_json"],
    )


class NeutralObserverService:
    """Zero-persona semantic observer wrapped with PluginRegistry fault isolation."""

    plugin_id = "neutral_observer"

    def __init__(
        self,
        *,
        provider: Any = None,
        settings: ObserverSettings | None = None,
        rules: FSMRules | None = None,
        registry: PluginRegistry[Any] | None = None,
        timeout_seconds: float = 15.0,
        max_tokens: int = 512,
    ) -> None:
        self._provider = provider
        self.settings = settings or ObserverSettings()
        self.rules = rules or load_fsm_rules()
        self._timeout_seconds = float(timeout_seconds)
        self._max_tokens = int(max_tokens)
        self._registry = registry or PluginRegistry("observation")
        if self._registry.get(self.plugin_id) is None:
            self._registry.register(_NeutralObserverPlugin())
        self._pending_tasks: set[asyncio.Task[Any]] = set()

    def health(self) -> PluginHealth:
        """Return current PluginHealth tracked for the neutral observer."""
        entries = self._registry.list_health()
        for entry in entries:
            if entry.plugin_id == self.plugin_id:
                return entry
        return PluginHealth(
            plugin_id=self.plugin_id,
            domain="observation",
            enabled=self.settings.enabled,
            status="ready" if self.settings.enabled else "disabled",
        )

    @staticmethod
    def build_messages(
        *,
        channel: str,
        user_text: str,
        assistant_text: str,
        context_summary: str | None = None,
    ) -> list[dict[str, str]]:
        """Build a zero-persona prompt packet for structured post-turn extraction."""
        payload = {
            "channel": channel,
            "user_text": user_text,
            "assistant_text": assistant_text,
            **({"context": context_summary} if context_summary else {}),
        }
        return [
            {"role": "system", "content": OBSERVER_SYSTEM_PROMPT},
            {"role": "user", "content": json.dumps(payload, ensure_ascii=False)},
        ]

    async def observe_turn(
        self,
        *,
        channel: str,
        user_text: str,
        assistant_text: str,
        provider: Any = None,
        source_id: str | None = None,
        context_summary: str | None = None,
    ) -> ObserverResult | None:
        """Run one isolated post-turn observation; returns None and marks degraded on fault."""
        if not self.settings.enabled:
            return None
        normalized_channel = (channel or "").strip().lower()
        if normalized_channel not in INTERACTIVE_CHANNEL_ALLOWLIST:
            return None
        active_provider = provider if provider is not None else self._provider
        if active_provider is None or not hasattr(active_provider, "generate_json"):
            return None

        messages = self.build_messages(
            channel=normalized_channel,
            user_text=user_text,
            assistant_text=assistant_text,
            context_summary=context_summary,
        )

        async def _call() -> ObserverResult:
            raw = await active_provider.generate_json(
                messages,
                OBSERVER_JSON_SCHEMA,
                max_tokens=self._max_tokens,
            )
            parsed = ObserverResult.model_validate(raw)
            enriched_events = [
                ev.model_copy(update={"channel": normalized_channel, "source_id": source_id})
                for ev in parsed.events
                if ev.event_type in self.rules.events
            ]
            enriched_beliefs = [
                bel.model_copy(update={"source_id": source_id})
                for bel in parsed.candidate_beliefs
            ]
            return ObserverResult(events=enriched_events, candidate_beliefs=enriched_beliefs)

        iso = await self._registry.arun_isolated(
            self.plugin_id,
            _call,
            timeout_seconds=self._timeout_seconds,
        )
        if not iso.ok:
            self._registry.record_health(
                self.plugin_id,
                "degraded",
                reason="observer_fault_isolated",
                last_error=iso.error,
                enabled=True,
            )
            return None
        return iso.result

    def schedule_post_turn(
        self,
        *,
        channel: str,
        user_text: str,
        assistant_text: str,
        provider: Any = None,
        source_id: str | None = None,
        context_summary: str | None = None,
        on_result: Callable[[ObserverResult], Any] | None = None,
    ) -> asyncio.Task[ObserverResult | None] | None:
        """Schedule non-blocking post-turn observation when enabled and channel is allowlisted."""
        if not self.settings.enabled:
            return None
        normalized_channel = (channel or "").strip().lower()
        if normalized_channel not in INTERACTIVE_CHANNEL_ALLOWLIST:
            return None
        active_provider = provider if provider is not None else self._provider
        if active_provider is None or not hasattr(active_provider, "generate_json"):
            return None

        async def _runner() -> ObserverResult | None:
            result = await self.observe_turn(
                channel=normalized_channel,
                user_text=user_text,
                assistant_text=assistant_text,
                provider=active_provider,
                source_id=source_id,
                context_summary=context_summary,
            )
            if result is not None and on_result is not None:
                try:
                    outcome = on_result(result)
                    if asyncio.iscoroutine(outcome) or hasattr(outcome, "__await__"):
                        await outcome
                except Exception as exc:
                    self._registry.record_health(
                        self.plugin_id,
                        "degraded",
                        reason="observer_callback_failed",
                        last_error=f"{type(exc).__name__}: {exc}",
                        enabled=True,
                    )
            return result

        task = asyncio.create_task(_runner())
        self._pending_tasks.add(task)
        task.add_done_callback(self._finalize_task)
        return task

    def _finalize_task(self, task: asyncio.Task[Any]) -> None:
        self._pending_tasks.discard(task)
        if not task.cancelled():
            task.exception()
