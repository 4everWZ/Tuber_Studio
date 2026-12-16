"""Bounded LRU thread-safe ephemeral affect buffer with exponential decay and threshold projection."""

from __future__ import annotations

import threading
import time
from collections import OrderedDict

from .models import AffectProjection, AffectSnapshot, FSMRules, SemanticEvent
from .rules_loader import load_fsm_rules

_OVERRIDE_PROJECTIONS: dict[str, AffectProjection] = {
    "user_fatigue": AffectProjection(
        tone_hint="对方疲惫，收起调侃放柔，简短陪伴。",
        override_skill="user_fatigue",
        avatar_emotion="shy",
        avatar_animation="talk",
    ),
    "troll_defense": AffectProjection(
        tone_hint="遇挑衅或刷屏，冷静简短收住，不缠斗。",
        override_skill="troll_defense",
        avatar_emotion="angry",
        avatar_animation="angry",
    ),
    "barge_in_recovery": AffectProjection(
        tone_hint="刚才被打断，简短承接最新话头。",
        override_skill="barge_in_recovery",
        avatar_emotion="confused",
        avatar_animation="confused",
    ),
}


class AffectRingBuffer:
    """Thread-safe bounded LRU buffer holding decaying per-conversation affect snapshots."""

    def __init__(self, rules: FSMRules | None = None, *, max_keys: int = 256) -> None:
        if max_keys < 1:
            raise ValueError("max_keys 必须为正整数")
        self._rules = rules or load_fsm_rules()
        self._max_keys = max_keys
        self._lock = threading.RLock()
        self._entries: OrderedDict[str, AffectSnapshot] = OrderedDict()

    def _decay_snapshot(self, snapshot: AffectSnapshot, now: float, rules: FSMRules) -> AffectSnapshot:
        dt = max(0.0, float(now) - snapshot.updated_at)
        hl = rules.affect_decay.half_life_seconds
        valence = snapshot.valence * (0.5 ** (dt / hl.valence))
        arousal = snapshot.arousal * (0.5 ** (dt / hl.arousal))
        annoyance = snapshot.annoyance * (0.5 ** (dt / hl.annoyance))
        active_override = snapshot.active_override
        override_expires_at = snapshot.override_expires_at
        if override_expires_at is not None and now >= override_expires_at:
            active_override = None
            override_expires_at = None
        return AffectSnapshot(
            valence=valence,
            arousal=arousal,
            annoyance=annoyance,
            active_override=active_override,
            override_expires_at=override_expires_at,
            updated_at=float(now),
        )

    def _touch_store(self, key: str, snapshot: AffectSnapshot) -> None:
        self._entries[key] = snapshot
        self._entries.move_to_end(key)
        while len(self._entries) > self._max_keys:
            self._entries.popitem(last=False)

    def get_snapshot(
        self,
        key: str,
        now: float | None = None,
        *,
        rules: FSMRules | None = None,
    ) -> AffectSnapshot:
        """Read and decay the current affect snapshot for key without creating new state."""
        ts = float(time.time() if now is None else now)
        active_rules = rules or self._rules
        with self._lock:
            existing = self._entries.get(key)
            if existing is None:
                return AffectSnapshot(updated_at=ts)
            decayed = self._decay_snapshot(existing, ts, active_rules)
            self._touch_store(key, decayed)
            return decayed.model_copy(deep=True)

    def record_signal(
        self,
        key: str,
        *,
        valence_delta: float = 0.0,
        arousal_delta: float = 0.0,
        annoyance_delta: float = 0.0,
        override_skill: str | None = None,
        now: float | None = None,
        rules: FSMRules | None = None,
    ) -> AffectSnapshot:
        """Decay any prior state to `now` and apply bounded affect deltas and optional override."""
        ts = float(time.time() if now is None else now)
        active_rules = rules or self._rules
        with self._lock:
            base = self._entries.get(key)
            current = self._decay_snapshot(base, ts, active_rules) if base is not None else AffectSnapshot(updated_at=ts)
            active_override = override_skill or current.active_override
            override_expires_at = (
                ts + active_rules.affect_decay.override_ttl_seconds
                if override_skill
                else current.override_expires_at
            )
            updated = AffectSnapshot(
                valence=current.valence + valence_delta,
                arousal=current.arousal + arousal_delta,
                annoyance=current.annoyance + annoyance_delta,
                active_override=active_override,
                override_expires_at=override_expires_at,
                updated_at=ts,
            )
            self._touch_store(key, updated)
            return updated.model_copy(deep=True)

    def ingest_event(
        self,
        key: str,
        event: SemanticEvent,
        rules: FSMRules | None = None,
        now: float | None = None,
    ) -> AffectSnapshot:
        """Fast-path ingestion of a SemanticEvent into the ephemeral affect ring buffer."""
        active_rules = rules or self._rules
        rule = active_rules.events.get(event.event_type)
        ts = float(time.time() if now is None else now)
        if rule is None or event.confidence < rule.min_confidence:
            return self.get_snapshot(key, ts, rules=active_rules)
        signal = rule.affect_signal
        return self.record_signal(
            key,
            valence_delta=signal.valence if signal is not None else 0.0,
            arousal_delta=signal.arousal if signal is not None else 0.0,
            annoyance_delta=signal.annoyance if signal is not None else 0.0,
            override_skill=rule.override_trigger,
            now=ts,
            rules=active_rules,
        )

    def trigger_override(
        self,
        key: str,
        override_skill: str,
        now: float | None = None,
    ) -> AffectSnapshot:
        """Activate a transient override skill (such as `barge_in_recovery`) with TTL."""
        return self.record_signal(key, override_skill=override_skill, now=now)

    def project_directive(
        self,
        key: str,
        now: float | None = None,
        *,
        rules: FSMRules | None = None,
    ) -> AffectProjection:
        """Project continuous decayed affect into discrete tone hints and avatar tags (zero raw floats)."""
        active_rules = rules or self._rules
        snap = self.get_snapshot(key, now=now, rules=active_rules)
        thresh = active_rules.affect_decay.projection_thresholds

        if snap.active_override and snap.active_override in _OVERRIDE_PROJECTIONS:
            return _OVERRIDE_PROJECTIONS[snap.active_override].model_copy(deep=True)
        if snap.annoyance >= thresh.annoyance_high:
            return _OVERRIDE_PROJECTIONS["troll_defense"].model_copy(deep=True)
        if snap.annoyance >= thresh.annoyance_mild:
            return AffectProjection(
                tone_hint="语气略收紧，保留克制分寸。",
                avatar_emotion="confused",
                avatar_animation="talk",
            )
        if snap.valence >= thresh.valence_high and snap.arousal >= thresh.arousal_high:
            return AffectProjection(
                tone_hint="状态轻快雀跃，接梗更快。",
                avatar_emotion="excited",
                avatar_animation="talk_happy",
            )
        if snap.valence >= thresh.valence_warm:
            return AffectProjection(
                tone_hint="心情愉悦，语气轻松自然。",
                avatar_emotion="cheerful",
                avatar_animation="talk_happy",
            )
        if snap.valence <= thresh.valence_low:
            return AffectProjection(
                tone_hint="情绪略低，简短平实回应。",
                avatar_emotion="idle",
                avatar_animation="talk",
            )
        return AffectProjection()

    def clear(self, key: str | None = None) -> None:
        with self._lock:
            if key is None:
                self._entries.clear()
            else:
                self._entries.pop(key, None)

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)
