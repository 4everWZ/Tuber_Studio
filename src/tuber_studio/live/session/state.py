"""Live session state container, control lifecycle and timezone/options access."""

import asyncio
import contextlib
import json
import logging
import re
import time
from collections import deque
from collections.abc import Callable
from typing import Any
from uuid import uuid4

from ...core.control_plane import merge_effective_dict
from ...core.models import NON_SPEECH_LIVE_TYPES
from ...core.store import character_card
from ...persona.characters.performance import performance
from ...persona.context.situation import read_situation
from ...persona.memory.live_receipts import (
    HANDOFF_PLATFORM,
    non_speech_live_event_sql,
    non_speech_live_grounded_sql,
    private_live_event_sql,
    private_live_grounded_sql,
    public_playback_sql,
)
from ..replay.events import observe

try:
    from ...persona.control_specs import clear_persona_overrides as _clear_persona_overrides
except ImportError:  # pragma: no cover - allows isolated branch checks before P2-A merge
    _clear_persona_overrides = None
from ..activity_filter import LiveActivityFilter
from ..control_specs import live_runtime_overrides
from ..games.draw_and_guess import DrawAndGuessService
from ..games.game_livestream import GameLivestreamService
from ..games.interactive_rules import InteractiveRulesService
from ..games.roast_radio import RoastRadioService
from ..games.turtle_soup import TurtleSoupService
from ..media import LiveMedia
from ..music.online_songs import OnlineSongs
from ..oc_avatar import VALID_VARIANTS, LiveOcAvatar
from ..options import LiveLookup, LiveOptions
from ..plugins import (
    GiftSemanticsService,
    LivePluginRegistry,
    build_live_room_status,
    register_builtin_live_plugins,
)
from ..scene import LiveScene
from .cognitive_brain import LiveCognitiveBrain
from .cold_director import ColdRoomDirector
from .duplex_arbiter import DuplexArbiter
from .fine_settings import (
    base_fine_settings,
    effective_fine_settings,
    load_fine_settings,
    save_fine_settings,
    validate_fine_settings_patch,
)
from .overrides import LiveOverrideLayer
from .overtime_theater import OvertimeTheater
from .poll_director import POLL_CUE_PLATFORM, LivePollDirector
from .presence import LivePresenceLedger
from .rundown import DrawAndGuessFineSettings, RundownManager, TurtleSoupFineSettings
from .schedules import LiveSchedules
from .voice_bridge import LiveOwnerVoiceBridge

TERMINAL = {"completed", "failed", "cancelled", "expired", "skipped"}
ACTIVE_LIVE_SESSION_KEY = "live_active_context_session_v2"
IDLE_AFTER = 90
IDLE_COOLDOWN = 180
IDLE_WINDOW = 600
LIVE_OUTCOMES = (
    "draw_guess_won",
    "draw_guess_near_miss",
    "draw_guess_start",
    "game_switch",
    "game_action",
    "turtle_soup_start",
    "turtle_soup_qa",
    "turtle_soup_solved",
    "roast_radio_debate",
    "roast_radio_vote",
    "roast_radio_roast",
    "overtime_extended",
    "cold_wakeup",
    "rundown_vote_opened",
    "rundown_vote_progress",
    "rundown_chat_extended",
)


class LiveSessionState:
    def __init__(
        self,
        runtime,
        *,
        singing_provider=None,
        live_scene=None,
        timezone_provider: Callable[[], str] | None = None,
        social_graph=None,
    ):
        self.runtime = runtime
        self.social_graph = social_graph if social_graph is not None else getattr(runtime, "social_graph", None)
        self._timezone_provider = timezone_provider
        self.settings, self.store = runtime.settings, runtime.store
        self.overrides = LiveOverrideLayer(self.store)
        self.oc_avatar = LiveOcAvatar(self.settings, self.store)
        self.interactive_rules = InteractiveRulesService(
            self.store, override_provider=self.overrides.effective_dict
        )
        self.draw_and_guess = DrawAndGuessService(daily_memory=runtime.daily_memory)
        self.turtle_soup = TurtleSoupService(daily_memory=runtime.daily_memory)
        self.roast_radio = RoastRadioService()
        self.game_livestream = GameLivestreamService(interactive_rules=self.interactive_rules, store=self.store)
        self.cold_director = ColdRoomDirector()
        self.overtime_theater = OvertimeTheater()
        self.live_schedules = LiveSchedules(self)
        self.rundown = RundownManager(self)
        self.plugin_registry = LivePluginRegistry(
            self.store, override_provider=self.overrides.effective_dict
        )
        self.gift_catalog = GiftSemanticsService(
            self.store, override_provider=self.overrides.effective_dict
        )
        self._register_builtin_plugins()
        self._draw_guess_fine = DrawAndGuessFineSettings().model_dump()
        self._turtle_soup_fine = TurtleSoupFineSettings().model_dump()
        self._load_fine_settings()
        self.live_scene = live_scene
        self.state = "stopped"
        self.muted = False
        self.session_id = None
        self.queue = []
        self.current_id = None
        self.task = None
        self.worker = None
        self.wake = asyncio.Event()
        self.overlay = None
        self.overlay_id = None
        self.playback_done = asyncio.Event()
        self.last_played = None
        self.timings = {"llm_ms": None, "tts_ms": None, "first_audio_ms": None}
        self.accept_times = {}
        self.submissions = {}
        self.last_gift = False
        self.media = LiveMedia(
            self.settings,
            self.store,
            singing_provider=singing_provider,
            override_provider=self.overrides.effective_dict,
        )
        self.playback = None
        self.spoken_parts = []
        self.media_changed = asyncio.Event()
        self.online_songs = OnlineSongs(runtime)
        self.activity_filter = LiveActivityFilter()
        self.presence = LivePresenceLedger(
            entry_resolver=self.plugin_registry,
            host_provider=lambda: self,
        )
        self.poll_director = LivePollDirector()
        self.poll_timer = None
        self.recent_barrage = deque(maxlen=20)
        self.recent_activities = deque(maxlen=8)
        self.recent_gifts = deque(maxlen=12)
        self.session_milestones: deque[dict[str, Any]] = deque(maxlen=12)
        self._completed_spoken_turns: int = 0
        self._plugin_intent_cooldowns: dict[tuple[str, str], float] = {}
        self._owner_arrived: bool = False
        self.last_owner_seen_at: float | None = None
        self._runner_live_decisions: bool = False
        self.lookup = LiveLookup()
        self.last_activity = time.monotonic()
        self.idle_attempts = deque(maxlen=2)
        self.idle_prompt_index = 0
        self._wind_down: dict[str, Any] | None = None
        self._last_farewell_text: str | None = None
        self.utterance_generation: int = 0
        self.interrupt_count: int = 0
        self.interrupted_spoken: str | None = None
        self.cognitive_brain = LiveCognitiveBrain(
            self.settings,
            self.store,
            lambda: getattr(self.runtime, "operation_llm", None),
            generation_slot=lambda: self.runtime.offline_generation("background"),
        )
        self.voice_bridge = LiveOwnerVoiceBridge(self)
        self.arbiter = DuplexArbiter(self)
        self.game_livestream.set_on_delta(self._handle_game_delta_event)
        self.arbiter.set_game_executor_hook(self._dispatch_game_from_arbiter)

    def _register_builtin_plugins(self) -> None:
        register_builtin_live_plugins(self.plugin_registry, game_livestream=self.game_livestream)

    @property
    def busy(self):
        return bool(self.current_id or self.queue)

    def overlay_character(self, character):
        show = performance(self.store)
        return {
            "character": character_card(character), "performance": show,
            "assets": self.settings.assets(character) if show["pets_enabled"] else [],
        }

    def _clear_session_world_state(self) -> None:
        self.plugin_registry.cancel_scoped_actions()
        self.session_milestones.clear()
        self._completed_spoken_turns = 0
        self._plugin_intent_cooldowns.clear()
        self._owner_arrived = False
        self.last_owner_seen_at = None
        self._runner_live_decisions = False
        self.interrupted_spoken = None
        self.presence.reset(None)
        self.media.clear_situational_decoration()
        self.poll_director.reset()
        self.cognitive_brain.invalidate()
        if hasattr(self, "arbiter"):
            self.arbiter.clear_pending()

    def _memory_enabled(self, character: dict[str, Any] | None = None, account_id: str = "") -> bool:
        dm = getattr(self.runtime, "daily_memory", None)
        if dm is None or not hasattr(dm, "preference"):
            return True
        char = character or self.runtime.character
        return bool(dm.preference((str(account_id or ""), char["id"], char.get("version", 1)))["enabled"])

    def consume_interrupted_spoken(self) -> str | None:
        """Return and clear single-shot interrupted partial spoken text after P0_INTERRUPT."""
        value = self.interrupted_spoken
        self.interrupted_spoken = None
        return value

    def _handle_game_delta_event(self, event: Any) -> None:
        """Route GameDeltaEvent into DuplexArbiter perception and EpisodicFtsIndex."""
        ev = event.model_dump() if hasattr(event, "model_dump") else dict(event or {})
        urgency = str(ev.get("urgency") or "normal")
        summary = str(ev.get("proactive_cue") or ev.get("summary") or "").strip()
        if hasattr(self, "arbiter"):
            if urgency == "critical":
                self.arbiter.push_perception(
                    {
                        "kind": "p0_interrupt",
                        "reason": str(ev.get("kind") or "game_critical_delta"),
                        "text": summary,
                        "speaker_name": "游戏急报",
                        "event_id": ev.get("event_id"),
                        "metadata": {
                            "_duplex_priority": "P0_INTERRUPT",
                            "_is_owner": False,
                            "_actor_tier": "system",
                            "_game_delta": ev,
                        },
                    }
                )
            else:
                notable = bool(ev.get("proactive_cue") or ev.get("milestone") or urgency == "high")
                self.arbiter.push_game_delta(ev, notable=notable, summary=summary)

        if ev.get("milestone") and str(ev.get("summary") or "").strip():
            fts = getattr(self.runtime, "episodic_fts", None)
            if fts is not None:
                try:
                    char_fn = getattr(self.runtime, "character", None)
                    char = char_fn if isinstance(char_fn, dict) else {}
                    game_id = str(ev.get("game_id") or "")
                    source_key = str(ev.get("event_id") or f"{game_id or 'game'}:{int(time.time() * 1000)}")
                    fts.index_entry(
                        source_kind="game_milestone",
                        source_key=source_key,
                        scope="public",
                        character_id=str(char.get("id") or ""),
                        title=game_id,
                        content=str(ev.get("summary") or "").strip(),
                        metadata={
                            "origin": "game_milestone",
                            "game_id": game_id,
                            "kind": str(ev.get("kind") or "milestone"),
                            "epoch": ev.get("epoch"),
                            **dict(ev.get("delta") or {}),
                        },
                        occurred_at=float(ev.get("created_at") or time.time()),
                    )
                except Exception:
                    logging.getLogger(__name__).debug("Failed to index game_milestone in FTS5", exc_info=True)

    async def _dispatch_game_from_arbiter(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Execute CognitiveBrief game_directives or step planner when dispatched by DuplexArbiter."""
        if not self.game_livestream.is_active() and not payload.get("force"):
            return {"skipped": True, "reason": "game_inactive"}
        runtime_llm = getattr(self.runtime, "llm", None)
        if self.game_livestream.llm is None and runtime_llm is not None:
            self.game_livestream.attach_llm(runtime_llm)

        kind = str(payload.get("kind") or "brief_directives")
        if kind == "step_planner":
            return await self.game_livestream.step_planner_once(
                llm=runtime_llm,
                execute=bool(payload.get("execute", True)),
            )

        directives = list(payload.get("directives") or [])
        adapter = self.game_livestream.get_active_adapter()
        adapter_actions = getattr(adapter, "actions", frozenset())
        results: list[dict[str, Any]] = []
        for idx, item in enumerate(directives):
            if isinstance(item, dict):
                res = await self.game_livestream.enqueue_or_execute(
                    item,
                    execute_now=bool(payload.get("execute_now", True)),
                    session_id=self.session_id or "",
                )
                results.append(res)
            elif isinstance(item, str) and item.strip():
                raw = item.strip()
                action_name = raw.split(":", 1)[0].strip()
                if action_name in adapter_actions:
                    rev = payload.get("revision", 0)
                    res = await self.game_livestream.enqueue_or_execute(
                        {
                            "action_id": f"brief:{rev}:{idx}:{action_name}",
                            "game_id": self.game_livestream.active_game_id,
                            "action": action_name,
                            "epoch": self.game_livestream.control_version,
                            "reason": str(payload.get("active_goal") or raw)[:300],
                        },
                        execute_now=bool(payload.get("execute_now", True)),
                        session_id=self.session_id or "",
                    )
                    results.append(res)
        if not results:
            return await self.game_livestream.step_planner_once(llm=runtime_llm, execute=True)
        return {"dispatched": len(results), "results": results}

    def brain_status(self) -> dict[str, Any]:
        """Return current CognitiveBrief, 131K window metrics, duplex counters, and voice bridge state."""
        brain = self.cognitive_brain.status()
        arbiter = self.arbiter.status()
        bridge = self.voice_bridge.status()
        return {
            "session_id": self.session_id,
            "state": self.state,
            "brief": brain["brief"],
            "cognitive_brain": brain,
            "arbiter": arbiter,
            "generation": self.utterance_generation,
            "interrupt_count": self.interrupt_count,
            "interrupted_spoken": self.interrupted_spoken,
            "voice_bridge": bridge,
        }

    def record_milestone(self, kind: str, summary: str, *, at: float | None = None) -> dict[str, Any]:
        clean_kind = str(kind or "event").strip()[:48] or "event"
        clean_summary = " ".join(str(summary or "").split())[:120]
        entry = {
            "kind": clean_kind,
            "summary": clean_summary,
            "at": float(time.time() if at is None else at),
        }
        self.session_milestones.append(entry)
        return entry

    def _has_session_history(self) -> bool:
        if self._completed_spoken_turns > 0:
            return True
        if not self.session_id:
            return False
        if self.store.one(
            "SELECT 1 FROM jobs j JOIN events e ON e.id=j.event_id "
            f"WHERE j.session_id=? AND {public_playback_sql()} LIMIT 1",
            (self.session_id,),
        ):
            return True
        return bool(
            self.store.one(
                "SELECT 1 FROM grounded_memory WHERE scope=? "
                f"AND NOT ({private_live_grounded_sql('grounded_memory.scope', 'grounded_memory.event_id')}) "
                f"AND NOT ({non_speech_live_grounded_sql('grounded_memory.scope', 'grounded_memory.event_id')}) LIMIT 1",
                ("live:" + self.session_id,),
            )
        )

    def project_world_state(self, event=None, *, scene=None) -> dict[str, Any]:
        """Return a strictly read-only snapshot of current live session world state."""
        plugins_snap = build_live_room_status(
            self, "plugins", registry=self.plugin_registry, gift_catalog=self.gift_catalog
        ).get("plugins", {})
        music_snap = build_live_room_status(
            self, "music", registry=self.plugin_registry, gift_catalog=self.gift_catalog
        ).get("music", {})
        schedule_snap = build_live_room_status(
            self, "schedule", registry=self.plugin_registry, gift_catalog=self.gift_catalog
        ).get("schedule", {})
        room_ctx = self.room_context(event)
        plugin_contexts = self.plugin_registry.collect_prompt_contexts(self, event)
        milestones = [dict(item) for item in self.session_milestones]
        meta = (event.get("metadata") or {}) if isinstance(event, dict) else {}
        owner_recently_present = (
            self.last_owner_seen_at is not None
            and (time.monotonic() - self.last_owner_seen_at) <= 600.0
        )
        owner_present = bool(
            owner_recently_present
            or meta.get("_is_owner")
            or meta.get("_actor_tier") == "bound_owner"
        )
        visual_scene = None
        if isinstance(scene, LiveScene) and self.session_id and scene.current(self.session_id):
            visual_scene = scene.state
        room = (
            (str(event.get("platform") or ""), str(event.get("room_id") or ""))
            if isinstance(event, dict) and event.get("platform") and event.get("room_id")
            else None
        )
        active_poll = self.activity_filter.public_poll()
        projected = {
            "session_id": self.session_id,
            "state": self.state,
            "situation": read_situation(getattr(self.runtime, "plugins", None), self.timezone()),
            "muted": bool(self.muted),
            "owner_present": owner_present,
            "plugins": plugins_snap,
            "music": music_snap,
            "schedule": schedule_snap,
            "room_context": room_ctx,
            "room_presence": self.presence.room_summary(room=room),
            "gift_leaderboard": self.presence.gift_leaderboard(limit=8, room=room),
            "poll_state": self.poll_director.build_preference_context(self, active_poll) if active_poll else None,
            "plugin_contexts": plugin_contexts,
            "session_milestones": milestones,
            "visual_scene": visual_scene,
        }
        if isinstance(event, dict) and event.get("platform_user_id"):
            projected.update(self.runtime.world_state.live_context(self.runtime.character, self.session_id, event))
        if (
            isinstance(event, dict)
            and event.get("platform") not in {HANDOFF_PLATFORM, POLL_CUE_PLATFORM, "game_delta", "live_interrupt"}
            and (event.get("platform_user_id") or event.get("display_name"))
        ):
            account_id = str(meta.get("_live_account") or event.get("account_id") or "")
            private_owner = getattr(getattr(self.runtime, "daily_memory", None), "private_owner", None)
            mem_on = self._memory_enabled(self.runtime.character, account_id)
            rel_view = (
                self.runtime.relationships.live_view(
                    self.session_id,
                    self.runtime.character["id"],
                    str(event.get("platform") or ""),
                    event.get("platform_user_id"),
                    account_id=account_id,
                    private_owner=private_owner,
                    memory_enabled=mem_on,
                )
                if event.get("platform_user_id")
                else {}
            )
            impression = (
                self.runtime.relationships.live_impression(
                    self.runtime.character["id"],
                    str(event.get("platform") or ""),
                    event.get("platform_user_id"),
                    account_id=account_id,
                    private_owner=private_owner,
                    memory_enabled=mem_on,
                )
                if event.get("platform_user_id")
                else {}
            )
            projected["current_viewer"] = self.presence.viewer_snapshot(
                str(event.get("platform") or ""),
                str(event.get("room_id") or ""),
                event.get("platform_user_id"),
                display_name=str(event.get("display_name") or ""),
                relationship_view=rel_view,
                impression=impression,
            )
        if viewer := projected.get("current_viewer"):
            # Entry claims refer only to the exact verified, still-recent source.
            viewer["greeting_opportunity"] = (
                "verified_entry" if meta.get("_live_entry_welcome") and viewer["can_claim_just_entered"]
                and viewer["entry_event_id"] == event.get("event_id") else
                "first_chat" if meta.get("_first_viewer_chat") else "ordinary"
            )
        if self.game_livestream.is_active():
            game_snap = self.game_livestream.planner.get_snapshot(self.game_livestream.active_game_id)
            if (
                "game_livestream" in (plugins_snap.get("enabled_plugins") or ())
                or self.game_livestream.executor.pending_count() > 0
                or self.game_livestream.executor.recent_deltas(limit=1)
                or (game_snap is not None and game_snap.active_goal)
            ):
                projected["game_state"] = self.game_livestream.snapshot_for_world_state()
        return projected

    def recall_session_history(self, query: str, *, limit: int = 4) -> dict[str, Any]:
        """Zero-network recall combining GroundedMemory and completed session jobs/events."""
        bounded_limit = max(1, min(int(limit), 10))
        cleaned_query = str(query or "").strip()
        if not self.session_id or not cleaned_query:
            return {
                "query": cleaned_query,
                "session_id": self.session_id,
                "memory_evidence": [],
                "turns": [],
            }
        mem = self.runtime.context.memory.retrieve(
            "live:" + self.session_id,
            self.runtime.character,
            cleaned_query,
            limit=bounded_limit,
        )
        terms = set(re.findall(r"[A-Za-z0-9_]{2,}", cleaned_query.lower()))
        for run in re.findall(r"[\u4e00-\u9fff]+", cleaned_query):
            if len(run) == 1:
                terms.add(run)
            else:
                terms.update(run[i : i + 2] for i in range(len(run) - 1))
        character = self.runtime.character
        rows = self.store.all(
            "SELECT j.id AS job_id, j.text AS spoken_text, j.updated_at AS completed_at, "
            "json_type(j.answer_check, '$.fictional_life.public')='true' AS fictional_context, "
            "e.event_id AS event_id, e.payload AS payload "
            "FROM jobs j JOIN events e ON e.id = j.event_id "
            "WHERE j.session_id=? AND j.character_id=? AND j.character_version=? "
            f"AND {public_playback_sql()} "
            "AND COALESCE(json_extract(e.payload, '$.type'), '') != 'idle'",
            (self.session_id, character["id"], character["version"]),
        )
        scored: list[tuple[int, float, dict[str, Any]]] = []
        q_lower = cleaned_query.lower()
        for row in rows:
            try:
                payload = json.loads(row["payload"]) if isinstance(row["payload"], str) else dict(row["payload"] or {})
            except (TypeError, ValueError):
                continue
            user_text = str(payload.get("text") or "")
            speaker = str(payload.get("display_name") or "观众")
            spoken_text = str(row.get("spoken_text") or "")
            ev_id = str(payload.get("event_id") or row.get("event_id") or "")
            haystack = f"{speaker}\n{user_text}\n{spoken_text}\n{ev_id}".lower()
            score = sum(1 for term in terms if term in haystack)
            if len(q_lower) >= 2 and q_lower in haystack:
                score += 5
            if score <= 0:
                continue
            scored.append(
                (
                    score,
                    float(row.get("completed_at") or 0.0),
                    {
                        "event_id": ev_id,
                        "type": payload.get("type"),
                        "speaker": speaker,
                        "user_text": user_text[:160],
                        "spoken_text": spoken_text[:160],
                        "fictional_context": bool(row.get("fictional_context")),
                        "at": float(row.get("completed_at") or 0.0),
                    },
                )
            )
        scored.sort(key=lambda item: (item[0], item[1]), reverse=True)
        return {
            "query": cleaned_query,
            "session_id": self.session_id,
            "memory_evidence": mem.get("evidence", [])[:bounded_limit],
            "turns": [item[2] for item in scored[:bounded_limit]],
        }

    def new_session(self, *, recover=False):
        self._clear_session_world_state()
        self.online_songs.choices.clear()
        self.reset_poll()
        self.recent_barrage.clear()
        self.recent_activities.clear()
        self.recent_gifts.clear()
        self.accept_times.clear()
        self.last_played = None
        self.timings = dict.fromkeys(self.timings)
        self.idle_attempts.clear()
        self.idle_prompt_index = 0
        self._wind_down = None
        self._last_farewell_text = None
        self.utterance_generation = 0
        self.interrupt_count = 0
        self.interrupted_spoken = None
        self.voice_bridge.detach()
        self.plugin_registry.clear_runtime_slots()
        self.cold_director.reset()
        self.runtime.relationships.clear_live()
        self.last_activity = time.monotonic()
        character = self.runtime.character
        saved = self.store.get(ACTIVE_LIVE_SESSION_KEY, None) if recover else None
        resumed = saved and self.store.one(
            "SELECT id FROM sessions WHERE id=? AND character_id=? AND character_version=?",
            (saved, character["id"], character["version"]),
        )
        self.session_id = resumed["id"] if resumed else str(uuid4())
        if not resumed:
            self.store.execute(
                "INSERT INTO sessions VALUES(?,?,?,?,?)",
                (self.session_id, character["id"], character["version"], time.time(), ""),
            )
        self.store.set(ACTIVE_LIVE_SESSION_KEY, self.session_id)
        self.presence.reset(self.session_id)
        self.poll_director.reset()
        self.cognitive_brain.bind_scope(self.session_id, character, session_id=self.session_id)
        if resumed:
            receipts = self.store.all(
                "SELECT j.id, j.text, e.payload FROM jobs j JOIN events e ON e.id=j.event_id "
                "WHERE j.session_id=? AND j.character_id=? AND j.character_version=? AND j.status='completed' "
                f"AND NOT ({private_live_event_sql('e.payload')}) "
                "AND json_extract(j.answer_check, '$.fictional_life') IS NULL "
                f"AND NOT ({non_speech_live_event_sql('e.payload')}) "
                "AND COALESCE(json_extract(e.payload, '$.type'), '') != 'idle' "
                "AND COALESCE(json_extract(e.payload, '$.platform'), '')!=? ORDER BY j.updated_at, j.id",
                (self.session_id, character["id"], character["version"], HANDOFF_PLATFORM),
            )
            for receipt in receipts:
                self.record_spoken_observation(receipt["id"], json.loads(receipt["payload"]), receipt["text"] or "", character)
            if self.cognitive_brain.has_pending_observations:
                self.arbiter.push_cognitive_event({"kind": "refresh", "reason": "force"})

    def record_spoken_observation(self, job_id, event, spoken, character):
        if event.get("type") in NON_SPEECH_LIVE_TYPES:
            return False
        meta = event.get("metadata") or {}
        owner = bool(meta.get("_is_owner") or meta.get("_actor_tier") == "bound_owner")
        high_value = event.get("type") == "gift" and bool(
            meta.get("paid_support") or (meta.get("gift_context") or {}).get("executed")
        )
        return self.cognitive_brain.record_spoken_receipt(
            event_id=f"spoken:{job_id}",
            speaker=event.get("display_name") or "观众",
            user_text=str(event.get("text") or ""),
            spoken_text=spoken,
            character=character,
            event_type=event.get("type") or "chat",
            is_owner=owner,
            high_value=high_value,
            metadata={"session_id": self.session_id, "event_id": event.get("event_id"), "job_id": job_id},
        )

    def blocking_tasks(self) -> list[dict[str, Any]]:
        """Return currently running/queued non-idle tasks and active plugin boundaries."""
        items: list[dict[str, Any]] = []
        active_ids = ([self.current_id] if self.current_id else []) + list(self.queue)
        for job_id in active_ids:
            job = self.store.job(job_id)
            if not job:
                continue
            ev = self.store.event(job["event_id"])
            ev_type = (ev or {}).get("payload", {}).get("type", "chat")
            if ev_type == "idle":
                continue
            items.append(
                {
                    "kind": "job",
                    "id": job_id,
                    "name": f"直播任务({ev_type})",
                    "boundary": "song_end" if ev_type == "song" else "immediate",
                }
            )
        items.extend(self.plugin_registry.has_blocking_tasks(self))
        return items

    def wind_down_status(self) -> dict[str, Any]:
        wd = dict(self._wind_down or {})
        deadline = wd.get("deadline_at")
        remaining = (
            max(0.0, round(float(deadline) - time.time(), 1))
            if deadline is not None and self.state == "winding_down"
            else None
        )
        return {
            "active": self.state == "winding_down",
            "state": self.state,
            "reason": wd.get("reason", ""),
            "source": wd.get("source", ""),
            "started_at": wd.get("started_at"),
            "deadline_at": deadline,
            "remaining_timeout_seconds": remaining,
            "blocking_tasks": self.blocking_tasks() if self.state != "stopped" else [],
            "farewell_queued": bool(wd.get("farewell_queued")),
            "farewell_done": bool(wd.get("farewell_done")),
            "last_farewell_text": self._last_farewell_text,
        }

    def room_status_snapshot(self, section: str = "all") -> dict[str, Any]:
        return build_live_room_status(
            self,
            section,  # type: ignore[arg-type]
            registry=self.plugin_registry,
            gift_catalog=self.gift_catalog,
        )

    async def request_wind_down(self, reason: str = "", *, source: str = "manual") -> dict[str, Any]:
        """Enter graceful winding_down state, blocking new starts while active tasks finish."""
        if self.state == "stopped":
            return self.wind_down_status()
        if self.state != "winding_down":
            timeout_min = int(self.options().wind_down_timeout_minutes or 0)
            now_ts = time.time()
            deadline = (now_ts + timeout_min * 60.0) if timeout_min > 0 else None
            self.state = "winding_down"
            self.plugin_registry.cancel_scoped_actions()
            if self.rundown.active and not self.rundown.paused:
                self.rundown.pause()
            if self.idle_unplayed() or self.poll_cue_unplayed():
                await self.cancel_current("开始收尾下播")
            self._wind_down = {
                "active": True,
                "reason": reason or "直播收尾下播",
                "source": source,
                "started_at": now_ts,
                "deadline_at": deadline,
                "farewell_queued": False,
                "farewell_done": False,
            }
            self.record_milestone("wind_down", reason or "直播收尾下播")
            self.wake.set()
            self.online_songs.sync()
        return self.wind_down_status()

    async def control(self, action):
        if action in {"media-pause", "media-resume"}:
            if not self.playback or not self.playback.get("song"):
                raise ValueError("当前没有可暂停的歌曲")
            if self.store.job(self.current_id)["status"] != "playing":
                raise ValueError("请等待歌曲实际开始播放")
            paused = action == "media-pause"
            await self.send_overlay({"type": "media-control", "job_id": self.current_id, "paused": paused})
            return self.runtime.status()
        if action in {"start", "resume"} and not self.settings.data.get("features", {}).get(
            "live_enabled", False
        ):
            raise ValueError("直播功能已后置；当前使用非直播工作台")
        if action == "resume" and self.state == "stopped":
            raise ValueError("请先启动Mock会话")
        if action == "resume" and self.state == "winding_down":
            raise ValueError("直播正在收尾下播，无法恢复")
        if action == "wind_down":
            self.arbiter.clear_pending()
            await self.request_wind_down(reason="人工触发收尾下播", source="manual")
        elif action == "start":
            was_stopped = self.state == "stopped"
            if was_stopped:
                self.new_session(recover=self.session_id is None)
            self._wind_down = None
            self.state = "live"
            self.runtime.error = None
            self.cold_director.reset()
            self.overrides.activate_staged()
            if was_stopped or not self.session_milestones:
                self.record_milestone("session_start", "直播会话启动")
            if self.online_songs.config()["enabled"]:
                with contextlib.suppress(ValueError):
                    await self.online_songs.open()
            await self.send_overlay({"type": "scene", "scene": self.media.scene()})
        elif action == "pause":
            if self.state not in {"stopped", "winding_down"}:
                self.state = "paused"
                self.plugin_registry.cancel_scoped_actions()
                if self.rundown.active and not self.rundown.paused:
                    self.rundown.pause()
                if self.idle_unplayed() or self.poll_cue_unplayed():
                    await self.cancel_current("已暂停冷场或投票插话任务")
        elif action == "resume":
            self.state = "live"
            self.runtime.error = None
            if self.rundown.active and self.rundown.paused:
                self.rundown.resume()
        elif action == "stop":
            observe(self.runtime, "live_ended")
            self.state = "stopped"
            self.store.set(ACTIVE_LIVE_SESSION_KEY, None)
            self._wind_down = None
            self._clear_session_world_state()
            self.online_songs.choices.clear()
            self.reset_poll()
            self.recent_barrage.clear()
            self.recent_activities.clear()
            self.recent_gifts.clear()
            self.runtime.relationships.clear_live()
            if self.overtime_theater.active:
                self.overtime_theater.stop()
            if self.rundown.active:
                self.rundown.stop()
            if self.draw_and_guess.is_active():
                self.draw_and_guess.stop_round(reason="停止会话")
            self.draw_and_guess.state = "idle"
            if self.turtle_soup.is_active():
                self.turtle_soup.reveal_and_stop()
            self.turtle_soup.state = "idle"
            if self.roast_radio.is_active():
                self.roast_radio.stop()
            self.plugin_registry.clear_runtime_slots()
            self.cold_director.reset()
            self.live_schedules.on_manual_stop()
            self.overrides.clear()
            if callable(_clear_persona_overrides):
                _clear_persona_overrides(self.store)
            await self.voice_bridge.stop()
            await self.cognitive_brain.cancel_pending()
            self.arbiter.clear_pending()
            await self.send_overlay({"type": "scene"})
            self.clear_queue()
            await self.cancel_current("停止会话")
        elif action == "mute":
            self.muted = True
            self.arbiter.clear_pending()
            await self.cancel_current("紧急静音")
        elif action == "unmute":
            self.muted = False
        elif action == "skip":
            await self.cancel_current("跳过当前任务")
        elif action == "clear":
            self.clear_queue()
        else:
            raise ValueError("未知控制命令")
        self.last_activity = time.monotonic()
        self.wake.set()
        self.online_songs.sync()
        if agenda := getattr(self.runtime, "agenda", None):
            agenda.wake()
        return self.runtime.status()

    async def activate(self, character_id, version=None):
        self.settings.voice(self.store.managed_character(character_id, version)["voice_profile"])
        previous_state = self.state
        self.cognitive_brain.invalidate()
        if previous_state == "live":
            self.state = "paused"
            self.plugin_registry.cancel_scoped_actions()
        try:
            self.clear_queue("角色切换")
            await self.cancel_current("角色切换")
            self.clear_queue("角色切换期间入队")
            result = self.store.activate(character_id, version)
        finally:
            self.state = previous_state
        if self.state != "stopped":
            self.new_session()
        else:
            self.cognitive_brain.bind_scope(None, result)
        await self.send_overlay(
            {"type": "character", **self.overlay_character(result)}
        )
        self.wake.set()
        return result

    def base_options(self):
        return LiveOptions.model_validate(self.store.get("live_options", {}))

    def options(self):
        base = self.base_options()
        overrides = self.overrides.effective_dict()
        opts_ov = overrides.get("options")
        runtime_opts = live_runtime_overrides(overrides)
        if not opts_ov and not runtime_opts:
            return base
        try:
            return LiveOptions.model_validate(merge_effective_dict(base.model_dump(), opts_ov or {}) | runtime_opts)
        except Exception:
            return base

    def set_options(self, options):
        if options.weather and self.settings.data.get("commercial_mode"):
            raise ValueError("当前免费天气来源用于非商业直播")
        self.store.set("live_options", options.model_dump())
        self.wake.set()
        return self.options()

    def oc_variant(self) -> str:
        scene_ov = self.overrides.effective_dict().get("scene")
        if isinstance(scene_ov, dict) and scene_ov.get("oc_variant") in VALID_VARIANTS:
            return str(scene_ov["oc_variant"])
        return self.oc_avatar.get_variant()

    def set_oc_variant(self, variant: str, *, persistent: bool = True) -> dict[str, str]:
        if variant not in VALID_VARIANTS:
            raise ValueError("仅支持 mature 或 q 版本 OC 形象")
        if persistent:
            return self.oc_avatar.set_variant(variant)
        self.overrides.apply_session_patch({"scene.oc_variant": variant})
        return {"variant": variant}

    def oc_projection(self, character_id: str | None = None) -> dict[str, Any]:
        cid = character_id or self.runtime.character["id"]
        return self.oc_avatar.projection(cid, variant_override=self.oc_variant())

    def layout_state(self) -> dict[str, Any]:
        return self.media.layout_state()

    def effective_scene(self, layout: str | None = None) -> dict[str, Any]:
        return self.media.scene(layout=layout)

    def timezone(self):
        return (
            self.options().timezone
            or (self._timezone_provider() if self._timezone_provider else None)
            or "Asia/Taipei"
        )

    def _load_fine_settings(self) -> None:
        load_fine_settings(self)

    def base_fine_settings(self) -> dict:
        return base_fine_settings(self)

    def fine_settings(self) -> dict:
        return effective_fine_settings(self)

    def validate_fine_settings_patch(self, patch: dict[str, Any]) -> dict[str, Any]:
        return validate_fine_settings_patch(self, patch)

    def save_fine_settings(self, patch: dict) -> dict:
        return save_fine_settings(self, patch)
