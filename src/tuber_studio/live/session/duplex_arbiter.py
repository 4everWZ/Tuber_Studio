"""4-loop non-blocking Dual-Brain DuplexArbiter coordinating live perception, fast speech, slow cognition, and game dispatch."""

from __future__ import annotations

import asyncio
import inspect
import logging
import time
from collections.abc import Callable
from typing import Any
from uuid import uuid4

from ...core.models import Event
from ..replay.events import observe
from .poll_director import POLL_CUE_PLATFORM

LOGGER = logging.getLogger(__name__)

P0_INTERRUPT = 0
P1_HIGH = 1
P2_NORMAL = 2
P3_PROACTIVE = 3

PRIORITY_LABELS: dict[int, str] = {
    P0_INTERRUPT: "P0_INTERRUPT",
    P1_HIGH: "P1_HIGH",
    P2_NORMAL: "P2_NORMAL",
    P3_PROACTIVE: "P3_PROACTIVE",
}
_LABEL_TO_PRIORITY: dict[str, int] = {label: prio for prio, label in PRIORITY_LABELS.items()}


def _bounded_text(text: str, limit: int = 120) -> str:
    cleaned = (text or "").strip()
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: limit - 1].rstrip() + "…"


class DuplexArbiter:
    """Coordinates 4 concurrent loops: Perception, Fast Speech, Slow Cognitive, and Game Dispatch."""

    def __init__(
        self,
        session,
        *,
        proactive_cooldown_seconds: float | None = None,
    ) -> None:
        self.session = session
        self.proactive_cooldown_seconds = proactive_cooldown_seconds
        self.job_priorities: dict[str, int] = {}
        self._perception_queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=256)
        self._cognitive_queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=256)
        self._game_queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=128)
        self._game_executor_hook: Callable[[dict[str, Any]], Any] | None = None
        self._tasks: dict[str, asyncio.Task] = {}
        self._running = False
        self._last_proactive_at: float = 0.0
        self._proactive_count: int = 0
        self._game_dispatches_executed: int = 0
        self._game_dispatch_errors: int = 0

    def _proactive_cooldown(self) -> float:
        seconds = self.proactive_cooldown_seconds
        if seconds is None:
            seconds = self.session.options().proactive_commentary_cooldown_seconds
        return max(0.0, float(seconds))

    def classify_priority(self, event_or_payload: Any) -> int:
        """Classify an incoming live event or perception signal into P0..P3."""
        if isinstance(event_or_payload, dict):
            ev_type = str(event_or_payload.get("type") or "chat")
            platform = str(event_or_payload.get("platform") or "")
            meta = event_or_payload.get("metadata")
        else:
            ev_type = str(getattr(event_or_payload, "type", "chat") or "chat")
            platform = str(getattr(event_or_payload, "platform", "") or "")
            meta = getattr(event_or_payload, "metadata", None)
        meta = meta if isinstance(meta, dict) else {}

        explicit = meta.get("_duplex_priority")
        if isinstance(explicit, int) and explicit in PRIORITY_LABELS:
            return explicit
        if isinstance(explicit, str) and explicit in _LABEL_TO_PRIORITY:
            return _LABEL_TO_PRIORITY[explicit]

        if ev_type in {"interrupt", "preempt", "owner_voice"}:
            return P0_INTERRUPT
        if meta.get("_is_owner") or meta.get("_actor_tier") == "bound_owner" or platform == "operator_handoff":
            return P1_HIGH
        if ev_type == "gift":
            gift_ctx = meta.get("gift_context") if isinstance(meta.get("gift_context"), dict) else {}
            coins = int(
                gift_ctx.get("coins")
                or meta.get("price")
                or meta.get("coin")
                or meta.get("total_coin")
                or 0
            )
            if coins >= 10 or meta.get("paid_support") is True or gift_ctx.get("executed"):
                return P1_HIGH
            return P2_NORMAL
        if ev_type in {"idle", "proactive"}:
            return P3_PROACTIVE
        return P2_NORMAL

    def register_job_priority(self, job_id: str, event_or_payload: Any) -> int:
        prio = self.classify_priority(event_or_payload)
        self.job_priorities[job_id] = prio
        if prio == P0_INTERRUPT and job_id in self.session.queue:
            self.session.queue.remove(job_id)
            self.session.queue.insert(0, job_id)
        return prio

    def pop_next_job(self) -> str:
        """Pick the highest-priority queued job (P0 > P1 > P2 > P3), preserving gift/chat alternation."""
        queue = self.session.queue
        best_priority = min(self.job_priorities.get(jid, P2_NORMAL) for jid in queue)
        candidates = [i for i, jid in enumerate(queue) if self.job_priorities.get(jid, P2_NORMAL) == best_priority]

        selected = candidates[0]
        for idx in candidates:
            job = self.session.store.job(queue[idx])
            payload = self.session.store.event(job["event_id"])["payload"]
            meta = payload.get("metadata") or {}
            if meta.get("_is_owner") or meta.get("_actor_tier") == "bound_owner":
                selected = idx
                break
        else:
            if not self.session.last_gift:
                for idx in candidates:
                    job = self.session.store.job(queue[idx])
                    if self.session.store.event(job["event_id"])["payload"]["type"] == "gift":
                        selected = idx
                        break

        job_id = queue.pop(selected)
        self.job_priorities.pop(job_id, None)
        job = self.session.store.job(job_id)
        if job:
            self.session.last_gift = (
                self.session.store.event(job["event_id"])["payload"]["type"] == "gift"
            )
        return job_id

    def set_game_executor_hook(self, hook: Callable[[dict[str, Any]], Any] | None) -> None:
        """Attach or clear the async/sync GameExecutor dispatch hook for D4 integration."""
        self._game_executor_hook = hook

    def enqueue_game_dispatch(self, payload: dict[str, Any]) -> bool:
        """Queue a game execution payload for the Game Executor Dispatch loop."""
        return self._put_nonblocking(self._game_queue, self._bound_signal(payload))

    @staticmethod
    def _put_nonblocking(q: asyncio.Queue[dict[str, Any]], item: dict[str, Any]) -> bool:
        try:
            q.put_nowait(item)
            return True
        except asyncio.QueueFull:
            try:
                q.get_nowait()
                q.put_nowait(item)
                return True
            except Exception:
                return False

    def clear_pending(self) -> None:
        """Drop pending perception/proactive/game signals when stopping or muting."""
        self.job_priorities.clear()
        for q in (self._perception_queue, self._game_queue):
            while not q.empty():
                try:
                    q.get_nowait()
                except asyncio.QueueEmpty:
                    break

    def push_perception(self, signal: dict[str, Any]) -> bool:
        """Enqueue a public perception event or a structured director signal."""
        return self._put_nonblocking(self._perception_queue, self._bound_signal(signal))

    def push_cognitive_event(self, item: dict[str, Any]) -> bool:
        """Feed a public receipt, director activity, or delta to the Slow Cognitive Loop."""
        return self._put_nonblocking(self._cognitive_queue, self._bound_signal(item))

    def _bound_signal(self, signal: dict[str, Any]) -> dict[str, Any]:
        brain = self.session.cognitive_brain
        return {"brain_binding": brain.binding, **signal}

    def push_game_delta(
        self,
        delta: dict[str, Any] | str,
        *,
        notable: bool = True,
        summary: str = "",
    ) -> bool:
        """Ingest a game state delta for Slow Brain update and optional P3 proactive commentary."""
        return self.push_perception(
            {
                "kind": "game_delta",
                "delta": delta,
                "notable": bool(notable),
                "summary": str(summary or "").strip(),
                "at": time.monotonic(),
            }
        )

    async def trigger_p0_interrupt(
        self,
        *,
        reason: str = "P0_INTERRUPT",
        text: str = "",
        speaker_name: str = "号主",
        event_id: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Preempt current utterance immediately, capture interrupted_spoken, and queue P0 reply."""
        preempt_info = await self.session.preempt_current(reason=reason)
        job_id = None
        if text and text.strip() and self.session.state in {"live", "paused"} and not self.session.muted:
            meta = dict(metadata or {})
            meta["_duplex_priority"] = "P0_INTERRUPT"
            meta.setdefault("_is_owner", True)
            meta.setdefault("_actor_tier", "bound_owner")
            event = Event(
                platform="live_interrupt",
                room_id=self.session.session_id or "live",
                event_id=event_id or f"p0:{uuid4().hex[:12]}",
                display_name=speaker_name,
                type="chat",
                text=text.strip()[:500],
                metadata=meta,
            )
            res = await self.session._submit(event, internal=True)
            job_id = res.get("job_id")
            if job_id:
                self.register_job_priority(job_id, {"type": "interrupt", "metadata": meta})
                self.session.wake.set()
        return {**preempt_info, "job_id": job_id}

    def start(self) -> asyncio.Task:
        """Start the 4 concurrent duplex loops and return the Fast Speech worker task."""
        self._running = True
        loop_specs = (
            ("perception", self._perception_loop),
            ("fast_speech", self._fast_speech_loop),
            ("slow_cognitive", self._slow_cognitive_loop),
            ("game_dispatch", self._game_dispatch_loop),
        )
        for name, coro in loop_specs:
            existing = self._tasks.get(name)
            if existing is None or existing.done():
                self._tasks[name] = asyncio.create_task(coro(), name=f"duplex:{name}")
        return self._tasks["fast_speech"]

    async def stop(self) -> None:
        """Cancel and await all 4 concurrent duplex loops cleanly."""
        self._running = False
        self.clear_pending()
        tasks = [task for task in self._tasks.values() if task is not None and not task.done()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._tasks.clear()

    async def _maybe_trigger_proactive_commentary(self, signal: dict[str, Any]) -> None:
        if (
            self.session.state != "live"
            or self.session.muted
            or self.session.busy
            or self.session.runtime.generation_lock.locked()
        ):
            return
        now = time.monotonic()
        if (now - self._last_proactive_at) < self._proactive_cooldown():
            return
        summary = str(signal.get("summary") or "").strip()
        delta = signal.get("delta")
        delta_text = summary or (delta if isinstance(delta, str) else str(delta or ""))
        if not delta_text.strip():
            return
        self._last_proactive_at = now
        self._proactive_count += 1
        event = Event(
            platform="game_delta",
            room_id=self.session.session_id or "live",
            event_id=f"proactive:{uuid4().hex[:12]}",
            display_name="游戏实况",
            type="chat",
            text=_bounded_text(delta_text, limit=240),
            metadata={
                "_duplex_priority": "P3_PROACTIVE",
                "_proactive_game_delta": delta if isinstance(delta, dict) else {"summary": delta_text},
            },
        )
        await self.session._submit(event, internal=True)

    async def _maybe_trigger_poll_interjection(self) -> None:
        director = getattr(self.session, "poll_director", None)
        if (
            director is None
            or self.session.state != "live"
            or self.session.muted
            or self.session.overlay is None
        ):
            return
        cue = director.evaluate_poll_trigger(self.session)
        if cue is None:
            return
        topic = str(cue.get("topic") or "直播间投票")
        kind = str(cue.get("trigger_kind") or "vote_shift")
        rem = cue.get("remaining_seconds", 0)
        leader = cue.get("leader")
        if cue.get("is_tied"):
            status_desc = "目前平票"
        elif leader:
            status_desc = f"目前「{leader}」领先"
        else:
            status_desc = "目前暂无有效票数"
        summary = f"投票「{topic}」({kind})：{status_desc}，剩余约{rem}秒。"
        event = Event(
            platform=POLL_CUE_PLATFORM,
            room_id=self.session.session_id or "live",
            event_id=f"poll_cue:{cue['poll_id']}:{kind}:{cue['seq']}",
            display_name="投票实况",
            type="chat",
            text=_bounded_text(summary, limit=240),
            metadata={
                "_duplex_priority": "P2_NORMAL",
                "_live_poll_cue": cue,
            },
        )
        await self.session._submit(event, internal=True)

    async def _perception_loop(self) -> None:
        while self._running:
            try:
                signal = None
                try:
                    signal = await asyncio.wait_for(self._perception_queue.get(), timeout=0.25)
                except TimeoutError:
                    signal = None

                if signal is not None:
                    if signal["brain_binding"] != self.session.cognitive_brain.binding:
                        continue
                    kind = str(signal.get("kind") or "")
                    if kind == "game_delta":
                        self.push_cognitive_event(signal)
                        if signal.get("notable"):
                            await self._maybe_trigger_proactive_commentary(signal)
                    elif kind in {"spoken_receipt", "owner_voice_activity", "high_value_gift", "scene"}:
                        self.push_cognitive_event(signal)
                    elif kind == "p0_interrupt":
                        await self.trigger_p0_interrupt(
                            reason=str(signal.get("reason") or "P0_INTERRUPT"),
                            text=str(signal.get("text") or ""),
                            speaker_name=str(signal.get("speaker_name") or "号主"),
                            event_id=signal.get("event_id"),
                            metadata=signal.get("metadata"),
                        )
                    elif kind == "poll_update":
                        await self._maybe_trigger_poll_interjection()

                if self.session.state == "live":
                    await self._maybe_trigger_poll_interjection()
                    if self.session.overtime_theater.active:
                        ot_cue = self.session.overtime_theater.tick()
                        if ot_cue and ot_cue.get("kind") == "window_ended":
                            await self.session.request_wind_down(
                                reason="加班小剧场已到结束时间", source="overtime"
                            )
                    if self.session.state == "live" and self.session.rundown.active and not self.session.rundown.paused:
                        transition = await self.session.rundown.tick()
                        if transition and transition.get("scene_changed"):
                            await self.session.send_overlay(
                                {"type": "scene", "scene": self.session.media.scene()}
                            )
                    if self.session.state == "live":
                        await self.session.plugin_registry.tick_plugins(self.session)

                    idle_at = self.session.idle_deadline()
                    if not self.session.queue and idle_at is not None and time.monotonic() >= idle_at:
                        if self.session.runtime.generation_lock.locked():
                            self.session.last_activity = time.monotonic()
                        else:
                            await self.session._submit_idle_segment()
            except asyncio.CancelledError:
                raise
            except Exception:
                LOGGER.debug("Perception loop tick error", exc_info=True)

    async def _fast_speech_loop(self) -> None:
        while self._running:
            deadline = self.session.idle_deadline()
            delay = max(0.001, deadline - time.monotonic()) if deadline is not None else None
            if self.session.rundown.active and not self.session.rundown.paused and self.session.state == "live":
                rundown_delay = self.session.rundown.next_wake_delay()
                if rundown_delay is not None:
                    delay = rundown_delay if delay is None else min(delay, rundown_delay)
            if self.session.state == "winding_down":
                delay = 0.05 if delay is None else min(delay, 0.05)
            if not self.session.queue or self.session.state not in {"live", "winding_down"} or self.session.muted:
                try:
                    await asyncio.wait_for(self.session.wake.wait(), timeout=delay)
                except TimeoutError:
                    pass
            self.session.wake.clear()
            while self.session.queue and self.session.state in {"live", "winding_down"} and not self.session.muted:
                self.session.current_id = self.pop_next_job()
                self.session.online_songs.sync()
                self.session.task = asyncio.create_task(self.session._process(self.session.current_id))
                try:
                    await self.session.task
                except asyncio.CancelledError:
                    if asyncio.current_task().cancelling():
                        raise
                finally:
                    self.session.current_id, self.session.task = None, None
                    if self.session.playback:
                        observe(self.session.runtime, "playback_stopped")
                    self.session.playback = None
                    self.session.online_songs.sync()
            if self.session.state == "winding_down":
                await self.session._advance_wind_down()

    async def _slow_cognitive_loop(self) -> None:
        while self._running:
            try:
                item = await self._cognitive_queue.get()
                brain = getattr(self.session, "cognitive_brain", None)
                if brain is None or self.session.state == "stopped" or item["brain_binding"] != brain.binding:
                    continue
                char = self.session.runtime.character
                kind = str(item.get("kind") or "")
                reason = str(item.get("reason") or "auto")
                if kind == "spoken_receipt":
                    brain.record_spoken_receipt(
                        event_id=str(item.get("event_id") or ""),
                        speaker=str(item.get("speaker") or ""),
                        user_text=str(item.get("user_text") or ""),
                        spoken_text=str(item.get("spoken_text") or ""),
                        character=char,
                        event_type=str(item.get("event_type") or "chat"),
                        is_owner=bool(item.get("is_owner")),
                        high_value=bool(item.get("high_value")),
                        metadata=item.get("metadata"),
                    )
                    reason = (
                        "owner_message"
                        if item.get("is_owner")
                        else ("high_value_gift" if item.get("high_value") else "spoken_receipt")
                    )
                elif kind == "owner_voice_activity":
                    brain.record_event(
                        "director_activity",
                        "owner_present",
                        character=char,
                        reason="owner_message",
                    )
                    reason = "owner_message"
                elif kind == "high_value_gift":
                    brain.record_event(
                        "high_value_gift",
                        str(item.get("text") or ""),
                        character=char,
                        event_id=str(item.get("event_id") or ""),
                        speaker=str(item.get("speaker") or ""),
                        metadata=item.get("metadata"),
                        reason="high_value_gift",
                    )
                    reason = "high_value_gift"
                elif kind == "game_delta":
                    brain.record_game_delta(
                        item.get("delta") if item.get("delta") is not None else str(item.get("summary") or ""),
                        character=char,
                        event_id=str(item.get("event_id") or ""),
                    )
                    reason = "game_delta"
                elif kind == "scene":
                    brain.record_event(
                        "scene",
                        str(item.get("state") or ""),
                        character=char,
                        reason="spoken_receipt",
                    )

                previous_revision = brain.brief.revision
                brief = await brain.maybe_refresh(reason=reason, character=char)
                if (
                    item["brain_binding"] == brain.binding
                    and brief.game_directives
                    and brief.revision > previous_revision
                    and self.session.state == "live"
                ):
                    self.enqueue_game_dispatch(
                        {
                            "kind": "brief_directives",
                            "revision": brief.revision,
                            "directives": list(brief.game_directives),
                            "active_goal": brief.active_goal,
                            "brain_binding": brain.binding,
                        }
                    )
            except asyncio.CancelledError:
                raise
            except Exception:
                LOGGER.debug("Slow cognitive loop error", exc_info=True)

    async def _game_dispatch_loop(self) -> None:
        while self._running:
            try:
                payload = await self._game_queue.get()
                hook = self._game_executor_hook
                if (
                    hook is None or self.session.state != "live" or self.session.muted
                    or payload["brain_binding"] != self.session.cognitive_brain.binding
                ):
                    continue
                res = hook(payload)
                if inspect.isawaitable(res):
                    await res
                self._game_dispatches_executed += 1
            except asyncio.CancelledError:
                raise
            except Exception:
                self._game_dispatch_errors += 1
                LOGGER.debug("Game dispatch hook error", exc_info=True)

    def status(self) -> dict[str, Any]:
        """Return live status of all 4 duplex loops, counters, and queues."""
        return {
            "running": self._running,
            "loops": {
                name: bool(task is not None and not task.done())
                for name, task in (
                    ("perception", self._tasks.get("perception")),
                    ("fast_speech", self._tasks.get("fast_speech")),
                    ("slow_cognitive", self._tasks.get("slow_cognitive")),
                    ("game_dispatch", self._tasks.get("game_dispatch")),
                )
            },
            "generation": self.session.utterance_generation,
            "interrupt_count": self.session.interrupt_count,
            "interrupted_spoken_pending": self.session.interrupted_spoken is not None,
            "proactive_cooldown_seconds": self._proactive_cooldown(),
            "proactive_count": self._proactive_count,
            "perception_queue_depth": self._perception_queue.qsize(),
            "cognitive_queue_depth": self._cognitive_queue.qsize(),
            "game_queue_depth": self._game_queue.qsize(),
            "game_executor_hook_attached": self._game_executor_hook is not None,
            "game_dispatches_executed": self._game_dispatches_executed,
            "game_dispatch_errors": self._game_dispatch_errors,
        }


__all__ = [
    "DuplexArbiter",
    "P0_INTERRUPT",
    "P1_HIGH",
    "P2_NORMAL",
    "P3_PROACTIVE",
    "PRIORITY_LABELS",
]
