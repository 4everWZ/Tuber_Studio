"""Background live session worker loop, job picking and playback dispatching."""

import asyncio
import json
import logging
import time
from datetime import datetime
from typing import get_args

from ...core.live_plugins import LIVE_SOURCE_PROOF_KEY, live_action_acknowledged
from ...core.models import Animation, Emotion, Event, Reply
from ...infra.inference.omni_speech import sentences
from ...infra.inference.providers import public_error
from ...persona.memory.daily import MemoryChanged
from ...persona.memory.live_receipts import PRIVATE_LIVE_VOICE_PLATFORM
from ..media import approved_reaction_assets
from ..replay.events import observe
from .interaction import audience_reply
from .poll_director import POLL_CUE_PLATFORM
from .source_validation import validate_event_sources
from .state import (
    ACTIVE_LIVE_SESSION_KEY,
    HANDOFF_PLATFORM,
    IDLE_AFTER,
    IDLE_COOLDOWN,
    IDLE_WINDOW,
    LIVE_OUTCOMES,
    TERMINAL,
    _clear_persona_overrides,
)

LOGGER = logging.getLogger(__name__)
PLUGIN_INTENT_COOLDOWN_SECONDS = 90.0


def _bounded_spoken(text: str, limit: int = 120) -> str:
    cleaned = (text or "").strip()
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: limit - 1].rstrip() + "…"


class LiveSessionRunnerMixin:
    def start_worker(self):
        self.worker = self.arbiter.start()

    async def stop_worker(self):
        self.reset_poll()
        await self.cognitive_brain.cancel_pending()
        await self.arbiter.stop()
        self.worker = None

    async def preempt_current(self, reason="P0_INTERRUPT"):
        """Preempt live playback/synthesis on P0_INTERRUPT and capture partial played text."""
        self.utterance_generation += 1
        self.interrupt_count += 1
        generation = self.utterance_generation
        job_id = self.current_id

        partial_spoken = None
        pb = self.playback
        if pb:
            played_text = str(pb.get("played_text") or "").strip()
            full_text = str(pb.get("text") or "")
            prefix_parts = "".join(self.spoken_parts)
            if played_text:
                partial_spoken = (prefix_parts + played_text).strip()[:240]
            elif pb.get("played_chars"):
                chars = max(0, int(pb["played_chars"]))
                if chars > 0:
                    partial_spoken = (prefix_parts + full_text[:chars]).strip()[:240]
            elif (pb.get("position") or 0) > 0 and (pb.get("duration") or 0) > 0 and full_text:
                ratio = min(1.0, max(0.0, float(pb["position"]) / float(pb["duration"])))
                cut = max(1, round(len(full_text) * ratio))
                partial_spoken = (prefix_parts + full_text[:cut]).strip()[:240]
            elif pb.get("started") and prefix_parts:
                partial_spoken = prefix_parts.strip()[:240]
        if partial_spoken:
            self.interrupted_spoken = partial_spoken

        if job_id:
            job = self.store.job(job_id)
            if job and job["status"] not in TERMINAL:
                update_kwargs = {"status": "cancelled", "error": reason}
                if partial_spoken:
                    update_kwargs["text"] = partial_spoken
                self.store.update_job(job_id, **update_kwargs)
                self.store.execute(
                    "UPDATE events SET status='cancelled',reason=? WHERE id=?", (reason, job["event_id"])
                )

        task = self.task
        if task and not task.done():
            task.cancel()
        self.playback_done.set()
        observe(self.runtime, "playback_stopped")
        self.playback = None
        self.media_changed.set()
        self.online_songs.sync()
        await self.send_overlay({"type": "preempt", "job_id": job_id, "generation": generation})
        if task:
            await asyncio.gather(task, return_exceptions=True)
        return {
            "preempted": bool(job_id),
            "preempted_job_id": job_id,
            "generation": generation,
            "interrupted_spoken": self.interrupted_spoken,
        }

    async def cancel_current(self, reason="人工取消"):
        job_id = self.current_id
        if job_id:
            job = self.store.job(job_id)
            if job and job["status"] not in TERMINAL:
                self.store.update_job(job_id, status="cancelled", error=reason)
                self.store.execute(
                    "UPDATE events SET status='cancelled',reason=? WHERE id=?", (reason, job["event_id"])
                )
        # Cancel the producer before yielding so a late synthesis cannot emit another play instruction.
        task = self.task
        if task and not task.done():
            task.cancel()
        self.playback_done.set()
        observe(self.runtime, "playback_stopped")
        self.playback = None
        self.media_changed.set()
        self.online_songs.sync()
        await self.send_overlay({"type": "stop", "job_id": job_id})
        if task:
            await asyncio.gather(task, return_exceptions=True)

    def clear_queue(self, reason="清空待播队列"):
        for job_id in self.queue:
            job = self.store.job(job_id)
            self.store.update_job(job_id, status="cancelled", error=reason)
            self.store.execute(
                "UPDATE events SET status='cancelled',reason=? WHERE id=?", (reason, job["event_id"])
            )
        self.queue.clear()
        self.online_songs.sync()

    def current_is_online(self):
        job = self.store.job(self.current_id) if self.current_id else None
        return bool(job and job.get("media") and json.loads(job["media"]).get("online"))

    def clear_online_queue(self):
        for identity in list(self.queue):
            job = self.store.job(identity)
            if job.get("media") and json.loads(job["media"]).get("online"):
                self.queue.remove(identity)
                self.store.update_job(identity, status="cancelled", error="关闭／重新配置在线点歌组件")
                self.store.execute(
                    "UPDATE events SET status='cancelled',reason=? WHERE id=?",
                    ("在线点歌组件关闭／重配", job["event_id"]),
                )

    def idle_deadline(self):
        if self.state != "live" or self.muted or not self.overlay or not self.options().idle:
            return None
        if self.last_activity < self.cold_director.last_viewer_activity:
            self.cold_director.last_viewer_activity = self.last_activity
        if self.cold_director.current_tier() >= 2:
            due = self.cold_director.next_action_due()
        else:
            due = self.last_activity + IDLE_AFTER
        if self.idle_attempts:
            due = max(due, self.idle_attempts[-1] + IDLE_COOLDOWN)
        if len(self.idle_attempts) == self.idle_attempts.maxlen:
            due = max(due, self.idle_attempts[0] + IDLE_WINDOW)
        return due

    def idle_unplayed(self):
        job = self.store.job(self.current_id) if self.current_id else None
        return bool(
            job and job["status"] not in TERMINAL | {"playing"}
            and self.store.event(job["event_id"])["payload"]["type"] == "idle"
        )

    def poll_cue_unplayed(self):
        job = self.store.job(self.current_id) if self.current_id else None
        if not job or job["status"] in TERMINAL | {"playing"}:
            return False
        payload = self.store.event(job["event_id"])["payload"]
        return payload.get("platform") == POLL_CUE_PLATFORM or bool(
            (payload.get("metadata") or {}).get("_live_poll_cue")
        )

    def pick(self):
        return self.arbiter.pop_next_job()

    async def _submit_idle_segment(self):
        now_mono = time.monotonic()
        if self.last_activity < self.cold_director.last_viewer_activity:
            self.cold_director.last_viewer_activity = self.last_activity
        if (
            self.cold_director.last_action_at is not None
            and self.idle_attempts
            and self.idle_attempts[-1] < self.cold_director.last_action_at
        ):
            self.cold_director.last_action_at = None
        self.idle_attempts.append(now_mono)
        custom_line = self.options().idle_text.strip()
        proof = None
        if custom_line:
            line = custom_line
        else:
            due = self.cold_director.next_action_due(now_mono)
            director_now = max(now_mono, due) if due is not None else now_mono
            segment = await self.cold_director.next_segment(
                now=director_now,
                llm=self.runtime.llm,
                draw_and_guess=self.draw_and_guess,
                turtle_soup=self.turtle_soup,
                roast_radio=self.roast_radio,
                options=self.options(),
            )
            line = (segment or {}).get("spoken_text") or "想聊的话，随时在弹幕里说。"
            proof = ((segment or {}).get("payload") or {}).get("source_proof")
        await self._submit(Event(type="idle", text=_bounded_spoken(line),
                                 metadata={LIVE_SOURCE_PROOF_KEY: proof} if proof is not None else {}), internal=True)

    async def _generate_headless_farewell(self) -> str:
        fallback = "今天的直播就到这里啦，感谢大家的陪伴，我们下次见！"
        event = Event(
            type="farewell",
            display_name="系统收尾",
            text="本场直播即将结束，请自然地向观众道别并感谢陪伴。",
            metadata={"farewell_reason": (self._wind_down or {}).get("reason", "")},
        ).model_dump(mode="json")
        event["live_outcome"] = {
            "kind": "farewell",
            "reason": event["metadata"].get("farewell_reason", ""),
            "summary": "自然地向观众道别并感谢今天的陪伴",
        }
        character = self.store.persona_defaults(self.runtime.character)
        try:
            async with self.runtime.generation_lock:
                reply, _ = await self.runtime.generate_reply(
                    "live:" + (self.session_id or "wind_down"),
                    character,
                    event,
                    {},
                )
            return _bounded_spoken(reply.spoken_text)
        except Exception:
            return fallback

    async def _complete_wind_down_immediately(self) -> None:
        if self.state != "winding_down" or not self._wind_down:
            return
        if not self._wind_down.get("farewell_done"):
            self._wind_down["farewell_queued"] = True
            self._last_farewell_text = await self._generate_headless_farewell()
            self._wind_down["farewell_done"] = True
        await self._finalize_wind_down()

    async def _advance_wind_down(self) -> None:
        if self.state != "winding_down" or not self._wind_down:
            return
        deadline = self._wind_down.get("deadline_at")
        if deadline is not None and time.time() >= float(deadline):
            await self.plugin_registry.deactivate_plugins(self, graceful=False, blocking_only=True)
            for job_id in list(self.queue):
                job = self.store.job(job_id)
                ev = self.store.event(job["event_id"]) if job else None
                if (ev or {}).get("payload", {}).get("type") != "farewell":
                    self.queue.remove(job_id)
                    self.store.update_job(job_id, status="cancelled", error="收尾等待超时")
                    if job:
                        self.store.execute(
                            "UPDATE events SET status='cancelled',reason=? WHERE id=?",
                            ("收尾等待超时", job["event_id"]),
                        )

        if self.blocking_tasks() or self.busy:
            return

        if not self._wind_down.get("farewell_queued"):
            self._wind_down["farewell_queued"] = True
            if self.overlay is not None and not self.muted:
                farewell_ev = Event(
                    type="farewell",
                    display_name="系统收尾",
                    text="本场直播即将结束，请自然地向观众道别并感谢陪伴。",
                    metadata={"farewell_reason": self._wind_down.get("reason", "")},
                )
                await self._submit(farewell_ev, internal=True)
                return
            self._last_farewell_text = await self._generate_headless_farewell()
            self._wind_down["farewell_done"] = True
        elif not self.busy:
            self._wind_down["farewell_done"] = True

        if self._wind_down.get("farewell_done"):
            await self._finalize_wind_down()

    async def _execute_live_plugin_intent(self, intent, *, silent=False) -> None:
        plugin_id = str(getattr(intent, "plugin_id", "") or "").strip()
        action = str(getattr(intent, "action", "") or "").strip()
        params = dict(getattr(intent, "params", None) or {})
        if not plugin_id or not action or self.state != "live":
            return
        plugin = self.plugin_registry.get(plugin_id)
        if plugin is None:
            return
        cfg = self.plugin_registry.config()
        if plugin_id not in cfg.enabled_plugins:
            return
        spec = next((item for item in plugin.manifest.actions if item.action == action), None)
        if spec is None or not spec.supports_live or spec.requires_confirmation or silent and not spec.supports_silent:
            return
        key = (plugin_id, action)
        now_mono = time.monotonic()
        last_at = self._plugin_intent_cooldowns.get(key)
        if last_at is not None and (now_mono - last_at) < PLUGIN_INTENT_COOLDOWN_SECONDS:
            return
        before_scene = self.media.scene()
        try:
            outcome = await self.plugin_registry.execute_plugin_action(self, plugin_id, action, params)
        except Exception:
            LOGGER.warning(
                "执行直播 plugin_intent(%s.%s) 失败，已忽略并继续播报",
                plugin_id,
                action,
                exc_info=True,
            )
            return
        self._plugin_intent_cooldowns[key] = time.monotonic()
        if not live_action_acknowledged(outcome):
            return
        self.record_milestone("plugin_action", str(outcome.get("summary") or f"直播插件返回 {plugin.manifest.name}:{spec.label}"))
        after_scene = self.media.scene()
        if after_scene != before_scene:
            await self.send_overlay({"type": "scene", "scene": after_scene})

    async def _finalize_wind_down(self) -> None:
        observe(self.runtime, "live_ended")
        self.state = "stopped"
        self.store.set(ACTIVE_LIVE_SESSION_KEY, None)
        self.cognitive_brain.invalidate()
        self._wind_down = None
        self.online_songs.choices.clear()
        self.reset_poll()
        self.presence.reset(None)
        self.poll_director.reset()
        if self.overtime_theater.active:
            self.overtime_theater.stop()
        if self.rundown.active:
            self.rundown.stop()
        self.cold_director.reset()
        await self.plugin_registry.deactivate_plugins(self, graceful=True, blocking_only=False)
        self.plugin_registry.clear_runtime_slots()
        await self.live_schedules.on_wind_down_completed()
        self.overrides.clear()
        if callable(_clear_persona_overrides):
            _clear_persona_overrides(self.store)
        await self.voice_bridge.stop()
        await self.cognitive_brain.cancel_pending()
        self.arbiter.clear_pending()
        self.clear_queue("收尾下播清理")
        await self.send_overlay({"type": "scene"})
        self.online_songs.sync()
        self.wake.set()

    async def _process(self, job_id):
        try:
            self.utterance_generation += 1
            answer_check = None
            self.timings = dict.fromkeys(self.timings)
            self.spoken_parts.clear()
            job = self.store.job(job_id)
            row = self.store.event(job["event_id"])
            event = row["payload"]
            if not validate_event_sources(self, event):
                reason = "节目素材的授权或来源无法核验"
                self.store.update_job(job_id, status="cancelled", error=reason)
                self.store.execute("UPDATE events SET status='cancelled',reason=? WHERE id=?", (reason, row["id"]))
                return
            poll_fresh, poll_stale_reason = self.poll_director.validate_poll_cue_freshness(self, event)
            if not poll_fresh:
                self.store.update_job(job_id, status="cancelled", error=poll_stale_reason)
                self.store.execute(
                    "UPDATE events SET status='cancelled',reason=? WHERE id=?",
                    (poll_stale_reason, row["id"]),
                )
                return
            if event.get("platform") == PRIVATE_LIVE_VOICE_PLATFORM:
                reason = "历史导播记录仅供来源审计"
                self.store.update_job(job_id, status="cancelled", error=reason)
                self.store.execute("UPDATE events SET status='cancelled',reason=? WHERE id=?", (reason, row["id"]))
                return
            account_id = event["metadata"].get("_live_account")
            if account_id:
                event["account_id"] = account_id
            if event["type"] == "song":
                await self._process_song(job_id, job)
                return
            age = time.time() - datetime.fromisoformat(event["timestamp"]).timestamp()
            if age > self.settings.data["event_ttl_seconds"]:
                self.store.update_job(job_id, status="expired", error="排队期间过期")
                self.store.execute("UPDATE events SET status='expired' WHERE id=?", (row["id"],))
                return
            character = self.store.persona_defaults(self.store.character(job["character_id"], job["character_version"]))
            parts = []
            async with self.runtime.generation_lock:
                if event["type"] == "sfx":
                    asset = next(
                        (
                            a
                            for a in self.settings.assets(character)
                            if a["id"] == event["metadata"].get("asset_id") and a["path"].endswith(".wav")
                        ),
                        None,
                    )
                    if asset is None:
                        raise ValueError("指定的预录音效不存在")
                    if event["platform"] == "live_reaction" and asset["id"] not in {
                        item["asset_id"] for item in approved_reaction_assets(self.settings, character)
                    }:
                        raise ValueError("当前角色音效授权已变化")
                    if self.settings.data.get("commercial_mode"):
                        raise ValueError("当前原型预录资产未配置商业授权")
                    self.store.update_job(job_id, status="synthesizing")
                    audio = await self.runtime.voices.prerecorded(
                        asset["path"], asset.get("text", "预录音效")
                    )
                    meta = event.get("metadata") or {}
                    emotion = meta.get("reaction_emotion", "idle")
                    animation = meta.get("reaction_animation_id", "idle")
                    emotion = emotion if emotion in get_args(Emotion) else "idle"
                    animation = animation if animation in get_args(Animation) else "idle"
                else:
                    self.store.update_job(job_id, status="generating")
                    meta = event.get("metadata") or {}
                    if event["type"] == "idle":
                        reply = Reply(spoken_text=_bounded_spoken(event["text"]), emotion="cheerful", animation_id="talk")
                        answer_check = None
                        self.timings["llm_ms"] = 0
                    else:
                        if "gift_context" in meta:
                            event["gift_context"] = meta["gift_context"]
                        plugin_outcomes = list(meta.get("plugin_outcomes") or ())
                        if event["type"] == "farewell":
                            event["live_outcome"] = {
                                "kind": "farewell",
                                "reason": meta.get("farewell_reason", ""),
                                "summary": "自然地向观众道别并感谢今天的陪伴",
                            }
                        elif plugin_outcomes:
                            primary = plugin_outcomes[0]
                            event["live_outcome"] = {
                                "kind": primary.get("kind"),
                                "plugin_id": primary.get("plugin_id"),
                                "summary": primary.get("summary", ""),
                                **dict(primary.get("data") or {}),
                            }
                            if len(plugin_outcomes) > 1:
                                event["live_outcome"]["outcomes"] = plugin_outcomes
                        else:
                            for kind in LIVE_OUTCOMES:
                                if kind in meta:
                                    event["live_outcome"] = {"kind": kind, **dict(meta[kind] or {})}
                                    break

                        needs_llm = True
                        if plugin_outcomes and all(
                            item.get("needs_llm_reply") is False for item in plugin_outcomes
                        ):
                            needs_llm = False

                        fallback_text = None
                        for outcome in plugin_outcomes:
                            candidate = outcome.get("fallback_text") or (outcome.get("data") or {}).get("spoken_text") or (outcome.get("data") or {}).get("roast")
                            if candidate:
                                fallback_text = str(candidate)
                                break
                        if fallback_text is None:
                            for kind in LIVE_OUTCOMES:
                                if kind in meta and isinstance(meta[kind], dict):
                                    candidate = meta[kind].get("spoken_text") or meta[kind].get("roast")
                                    if candidate:
                                        fallback_text = str(candidate)
                                        break
                        if fallback_text is None and isinstance(meta.get("gift_context"), dict):
                            if meta["gift_context"].get("executed") and meta["gift_context"].get("meaning"):
                                fallback_text = str(meta["gift_context"]["meaning"])
                        if fallback_text is None and event["type"] == "farewell":
                            fallback_text = "今天的直播就到这里啦，感谢大家的陪伴，我们下次见！"

                        if not needs_llm:
                            reply = Reply(
                                spoken_text=_bounded_spoken(fallback_text or event["text"]),
                                emotion="cheerful",
                                animation_id="talk",
                                reply_to=[event["event_id"]],
                            )
                            answer_check = None
                            self.timings["llm_ms"] = 0
                        else:
                            started = time.perf_counter()
                            try:
                                self._runner_live_decisions = event["type"] in {"chat", "gift"}
                                try:
                                    reply, answer_check = await self.runtime.generate_reply(
                                        "live:" + self.session_id,
                                        character,
                                        event,
                                        {} if event["platform"] == HANDOFF_PLATFORM else self.runtime.relationships.live_view(
                                            self.session_id, character["id"], event["platform"],
                                            event["platform_user_id"], account_id=account_id or "",
                                        ),
                                    )
                                finally:
                                    self._runner_live_decisions = False
                            except (asyncio.CancelledError, MemoryChanged):
                                raise
                            except Exception:
                                if not fallback_text:
                                    raise
                                reply = Reply(
                                    spoken_text=_bounded_spoken(fallback_text),
                                    emotion="cheerful",
                                    animation_id="talk",
                                    reply_to=[event["event_id"]],
                                )
                                answer_check = None
                            self.timings["llm_ms"] = round((time.perf_counter() - started) * 1000)
                        reply = audience_reply(self, character, event, reply)
                        if getattr(reply, "skip", False):
                            if intent := getattr(reply, "plugin_intent", None):
                                await self._execute_live_plugin_intent(intent, silent=True)
                            reason = str(getattr(reply, "reason", "") or "模型判断无需回复")[:120]
                            self.store.update_job(
                                job_id,
                                status="skipped",
                                error=reason,
                                llm_ms=self.timings["llm_ms"],
                                answer_check=answer_check,
                            )
                            self.store.execute(
                                "UPDATE events SET status='skipped',reason=? WHERE id=?",
                                (reason, row["id"]),
                            )
                            return
                        intent = getattr(reply, "plugin_intent", None)
                        if intent is not None:
                            await self._execute_live_plugin_intent(intent)
                        if event["type"] == "farewell":
                            self._last_farewell_text = reply.spoken_text
                        poll_fresh, poll_stale_reason = self.poll_director.validate_poll_cue_freshness(self, event)
                        if not poll_fresh:
                            self.store.update_job(
                                job_id,
                                status="cancelled",
                                error=poll_stale_reason,
                                llm_ms=self.timings["llm_ms"],
                                answer_check=answer_check,
                            )
                            self.store.execute(
                                "UPDATE events SET status='cancelled',reason=? WHERE id=?",
                                (poll_stale_reason, row["id"]),
                            )
                            return
                    self.store.update_job(
                        job_id,
                        status="synthesizing",
                        text=reply.spoken_text,
                        emotion=reply.emotion,
                        animation_id=reply.animation_id,
                        llm_ms=self.timings["llm_ms"],
                        answer_check=answer_check,
                    )
                    parts = [reply.spoken_text] if event["type"] == "idle" else sentences(reply.spoken_text)
                    if len(parts) == 1:
                        started = time.perf_counter()
                        audio = await self.runtime.voices.synthesize_live(
                            reply.spoken_text, character["voice_profile"]
                        )
                        self.timings["tts_ms"] = round((time.perf_counter() - started) * 1000)
                        self.store.update_job(job_id, tts_ms=self.timings["tts_ms"])
                    emotion, animation = reply.emotion, reply.animation_id
            if len(parts) > 1:
                await self._play_live_parts(job_id, parts, character, reply, answer_check)
                return
            self.store.update_job(
                job_id,
                status="ready_to_play",
                text=audio.text,
                emotion=emotion,
                animation_id=animation,
                audio_ref=audio.ref,
                error=(answer_check or {}).get("warning"),
            )
            await self._play(job_id, audio, character, emotion, animation, memory_audit=answer_check)
        except MemoryChanged:
            if self.state in {"live", "paused"} and not self.spoken_parts:
                self.store.update_job(job_id, status="queued", text="", audio_ref=None, answer_check=None)
                self.queue.insert(0, job_id)
                self.wake.set()
            else:
                job = self.store.job(job_id)
                error = "记忆已变更，后续台词未播出"
                self.store.update_job(job_id, status="cancelled", error=error, text="".join(self.spoken_parts))
                self.store.execute("UPDATE events SET status='cancelled',reason=? WHERE id=?", (error, job["event_id"]))
        except asyncio.CancelledError:
            raise
        except Exception as error:
            message = public_error(error)
            if isinstance(error, TimeoutError):
                message = "播放确认超时；不视为已播报，不自动重播"
            job = self.store.job(job_id)
            if job["status"] not in TERMINAL:
                self.store.update_job(job_id, status="failed", error=message)
                self.store.execute(
                    "UPDATE events SET status='failed',reason=? WHERE id=?", (message, job["event_id"])
                )
                await self.send_overlay({"type": "stop", "job_id": job_id})
            self.runtime.error = message

    async def _play_live_parts(self, job_id, parts, character, reply, answer_check):
        async def synthesize(part):
            async with self.runtime.generation_lock:
                started = time.perf_counter()
                audio = await self.runtime.voices.synthesize_live(part, character["voice_profile"])
                return audio, round((time.perf_counter() - started) * 1000)

        pending = None
        tts_ms = 0
        try:
            for index, part in enumerate(parts):
                audio, elapsed = await (pending if pending is not None else synthesize(part))
                tts_ms += elapsed
                self.timings["tts_ms"] = tts_ms
                self.store.update_job(
                    job_id,
                    status="ready_to_play",
                    tts_ms=tts_ms,
                    audio_ref=audio.ref,
                    error=(answer_check or {}).get("warning"),
                )
                final_segment = index == len(parts) - 1
                pending = None if final_segment else asyncio.create_task(synthesize(parts[index + 1]))
                await self._play(
                    job_id,
                    audio,
                    character,
                    reply.emotion,
                    reply.animation_id,
                    memory_audit=answer_check,
                    final_segment=final_segment,
                )
                if self.store.job(job_id)["status"] in TERMINAL:
                    return
        finally:
            if pending is not None:
                pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)

    async def _process_song(self, job_id, job):
        snapshot = json.loads(job["media"])
        if time.time() - job["created_at"] > snapshot["ttl"]:
            raise ValueError("点歌排队已过期")
        self.store.update_job(job_id, status="synthesizing")
        character = self.store.character(job["character_id"], job["character_version"])
        if snapshot.get("online"):
            snapshot = await self.online_songs.prepared(job_id)
            self.store.update_job(job_id, media=snapshot)
            audio, activity = await asyncio.to_thread(self.media.prepare, snapshot)
        elif snapshot["mode"] == "sing":
            async with self.runtime.generation_lock:
                audio, activity = await self.media.singing.prepare(snapshot, character)
        else:
            audio, activity = await asyncio.to_thread(self.media.prepare, snapshot)
        ref = "/media/music/" + audio.path.stem
        self.store.update_job(job_id, status="ready_to_play", text=audio.text, audio_ref=ref)
        await self._play(job_id, audio, character, "cheerful", "idle", media=snapshot, activity=activity)
