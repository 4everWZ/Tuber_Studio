"""Overlay WebSocket lifecycle, playback sync and operator live handoff."""

import asyncio
import json
import logging
import secrets
import time
from uuid import uuid4

from ...core.models import NON_SPEECH_LIVE_TYPES, Event
from ...core.store import dump
from ...persona.memory.live_receipts import PRIVATE_LIVE_VOICE_PLATFORM, spoken_episode
from ..media import inspect_wav
from ..replay.events import observe
from .interaction import confirm_audience_reply
from .poll_director import POLL_CUE_PLATFORM
from .source_validation import validate_event_sources
from .state import HANDOFF_PLATFORM, LIVE_OUTCOMES, TERMINAL


class LiveSessionHandoffMixin:
    async def send_overlay(self, message):
        if self.overlay:
            try:
                await self.overlay.send_json(message)
                return True
            except Exception:
                self.overlay = None
                self.overlay_id = None
        return False

    async def submit_handoff(self, request_id, session_id, text, *, account):
        event = Event(platform=HANDOFF_PLATFORM, room_id=session_id, event_id=request_id, text=text,
                      display_name="本场交接")
        if event_id := self.store.duplicate_event(event):
            job = self.store.one("SELECT id,status FROM jobs WHERE event_id=?", (event_id,))
            return {"job_id": job["id"], "status": job["status"]} if job else {"status": "unavailable"}
        if self.state not in {"live", "paused"} or self.session_id != session_id:
            raise ValueError("本场直播已变化")
        return await self._submit(event, internal=True, handoff_account=account)

    def handoff_result(self, session, job_id):
        job = self.store.job(job_id) if job_id else None
        if not job or job["session_id"] != session:
            return {"status": "unavailable"}
        return {"status": job["status"], "spoken": job["text"] if job["status"] == "completed" else None}

    async def cancel_handoff(self, request_id, session):
        job = self.store.one(
            "SELECT j.id,j.event_id,j.status FROM jobs j JOIN events e ON e.id=j.event_id WHERE e.event_key=?",
            (dump([HANDOFF_PLATFORM, session, request_id]),),
        )
        if not job:
            return
        if job["status"] in TERMINAL:
            return self.handoff_result(session, job["id"])
        reason = "Agent 交接已取消"
        if self.current_id == job["id"]:
            await self.cancel_current(reason)
        elif job["id"] in self.queue:
            self.queue.remove(job["id"])
            self.store.update_job(job["id"], status="cancelled", error=reason)
            self.store.execute("UPDATE events SET status='cancelled',reason=? WHERE id=?", (reason, job["event_id"]))
        result = self.handoff_result(session, job["id"])
        if result["status"] not in TERMINAL:
            raise ValueError("直播交接的停止结果待核对")
        return result

    async def _play(
        self,
        job_id,
        audio,
        character,
        emotion,
        animation,
        *,
        media=None,
        activity=None,
        memory_audit=None,
        final_segment=True,
    ):
        if not media and self.settings.data.get("features", {}).get("live_enabled"):
            try:
                activity = await asyncio.to_thread(inspect_wav, audio.path, envelope=True)
            except ValueError:
                activity = None
        if self.idle_unplayed() and (self.state != "live" or not self.options().idle):
            job = self.store.job(job_id)
            self.store.update_job(job_id, status="cancelled", error="冷场任务已暂停或关闭")
            self.store.execute("UPDATE events SET status='cancelled' WHERE id=?", (job["event_id"],))
            return
        deadline = time.monotonic() + self.settings.data.get("playback_wait_seconds", 45)
        while not self.overlay:
            if time.monotonic() > deadline:
                raise ValueError("没有overlay播放器，未播报；请打开OBS地址或浏览器播放器")
            await asyncio.sleep(0.1)
        job = self.store.job(job_id)
        event = self.store.event(job["event_id"])["payload"]
        if not validate_event_sources(self, event):
            reason = "节目素材的授权或来源无法核验"
            self.store.update_job(job_id, status="cancelled", error=reason)
            self.store.execute("UPDATE events SET status='cancelled',reason=? WHERE id=?", (reason, job["event_id"]))
            return
        poll_fresh, poll_stale_reason = self.poll_director.validate_poll_cue_freshness(self, event)
        if not poll_fresh:
            self.store.update_job(job_id, status="cancelled", error=poll_stale_reason)
            self.store.execute(
                "UPDATE events SET status='cancelled',reason=? WHERE id=?",
                (poll_stale_reason, job["event_id"]),
            )
            return
        self.runtime.validate_memory_delivery(memory_audit)
        token = secrets.token_urlsafe(24)
        self.store.update_job(job_id, playback_token=token)
        self.playback_done.clear()
        self.playback = {
            "job_id": job_id,
            "generation": getattr(self, "utterance_generation", 0),
            "song": media,
            "text": audio.text,
            "animation_id": animation,
            "emotion": emotion,
            "position": 0,
            "duration": audio.duration,
            "paused": False,
            "started": False,
            "final_segment": final_segment,
            "reported_at": time.time(),
            "mouth": 0,
            "played_text": "",
            "played_chars": 0,
            "visual_warning": (
                "缺少独立人声，口型保持待机"
                if media and not activity
                else "缺少角色嘴型素材"
                if media
                and not {"sing_open", "sing_closed"}.issubset(
                    {asset["id"] for asset in self.settings.assets(character)}
                )
                else None
            ),
        }
        sent = await self.send_overlay(
            {
                "type": "play",
                "job_id": job_id,
                "generation": getattr(self, "utterance_generation", 0),
                "playback_token": token,
                "text": audio.text,
                "emotion": emotion,
                "animation_id": animation,
                "audio_ref": self.store.job(job_id)["audio_ref"],
                "duration": audio.duration,
                **self.overlay_character(character),
                "media": media,
                "activity": activity,
                "volume": self.media.config()["volume"] if media else 1,
            }
        )
        if not sent:
            raise ValueError("播放器连接已断开，未重播")
        remaining = audio.duration + 20
        while not self.playback_done.is_set():
            began = time.monotonic()
            self.media_changed.clear()
            try:
                await asyncio.wait_for(self.media_changed.wait(), timeout=min(1, remaining))
            except TimeoutError:
                pass
            if not (self.playback or {}).get("paused"):
                remaining -= time.monotonic() - began
            elif time.time() - self.playback["reported_at"] > 15:
                raise ValueError("暂停时播放器失去心跳")
            if remaining <= 0:
                raise TimeoutError
        if self.store.job(job_id)["status"] == "ready_to_play":
            raise ValueError("播放器未确认开始")

    async def attach_overlay(self, websocket):
        if self.overlay:
            await websocket.send_json({"type": "standby", "reason": "已有播放者；此窗口不重复播报"})
            return None
        owner = str(uuid4())
        self.overlay, self.overlay_id = websocket, owner
        self.last_activity = time.monotonic()
        self.wake.set()
        await websocket.send_json(
            {
                "type": "hello",
                **self.overlay_character(self.runtime.character),
            }
        )
        observe(self.runtime, "connected")
        return owner

    async def detach_overlay(self, owner):
        if owner and owner == self.overlay_id:
            observe(self.runtime, "disconnected")
            self.overlay, self.overlay_id = None, None
            await self.cancel_current("overlay断线，任务取消且不重播")
            self.wake.set()

    async def acknowledge(self, owner, data):
        if not owner or owner != self.overlay_id or data.get("job_id") != self.current_id:
            return False
        job = self.store.job(self.current_id)
        token = job["playback_token"]
        if not token or not secrets.compare_digest(str(data.get("playback_token", "")), token):
            return False
        if data.get("type") == "progress" and job["status"] == "playing" and self.playback:
            position, mouth = data.get("position"), data.get("mouth", 0)
            if (
                type(position) not in {float, int}
                or not 0 <= position <= self.playback["duration"] + 1
                or type(mouth) not in {float, int}
                or not 0 <= mouth <= 1
                or type(data.get("paused")) is not bool
            ):
                return False
            self.playback.update(
                position=position, paused=data["paused"], mouth=mouth, reported_at=time.time()
            )
            if isinstance(data.get("played_text"), str):
                self.playback["played_text"] = data["played_text"][:240]
            if type(data.get("played_chars")) is int and data["played_chars"] >= 0:
                self.playback["played_chars"] = data["played_chars"]
            self.media_changed.set()
            return True
        if data.get("type") == "started" and job["status"] == "ready_to_play":
            self.store.update_job(job["id"], status="playing")
            if self.timings["first_audio_ms"] is None:
                received_at = self.store.event(job["event_id"])["created_at"]
                self.timings["first_audio_ms"] = max(0, round((time.time() - received_at) * 1000))
            if self.playback:
                self.playback["started"] = True
                observe(self.runtime, "played", job["id"], self.playback, started=True)
            return True
        if data.get("type") == "ended" and job["status"] == "playing" and self.playback:
            observe(self.runtime, "played", job["id"], self.playback, started=False)
            self.spoken_parts.append(self.playback["text"])
            if not self.playback["final_segment"]:
                self.store.update_job(job["id"], status="synthesizing", playback_token=None)
                self.playback = None
                self.playback_done.set()
                self.media_changed.set()
                return True
            spoken = "".join(self.spoken_parts)
            if not self.store.complete(job["id"], spoken):
                return False
            event = self.store.event(job["event_id"])["payload"]
            character = self.store.character(job["character_id"], job["character_version"])
            check = json.loads(job["answer_check"]) if job.get("answer_check") else {}
            meta = event.get("metadata") if isinstance(event.get("metadata"), dict) else {}
            if event["type"] == "song":
                media = json.loads(job["media"]) if job.get("media") else {}
                title = (media.get("song") or {}).get("title") or event.get("text") or "歌曲"
                self.record_milestone("song_complete", f"播放完成《{title}》")
                if hasattr(self, "poll_director"):
                    self.poll_director.record_playback_receipt(job["id"], event_type="song", summary=str(title))
            elif event["type"] == "sfx":
                label = str(spoken or meta.get("asset_id") or "音效").strip()[:120]
                self.record_milestone("sfx_complete", f"音效播放完成：{label}")
            elif event["type"] not in (*NON_SPEECH_LIVE_TYPES, "idle") and event["platform"] not in {
                HANDOFF_PLATFORM, PRIVATE_LIVE_VOICE_PLATFORM,
            }:
                if account_id := meta.get("_live_account"):
                    event["account_id"] = account_id
                confirm_audience_reply(self, character, event)
                self._completed_spoken_turns += 1
                if meta.get("_is_owner") or meta.get("_actor_tier") == "bound_owner":
                    self.last_owner_seen_at = time.monotonic()
                    if not self._owner_arrived:
                        self._owner_arrived = True
                        self.record_milestone(
                            "owner_arrival",
                            f"号主 {event.get('display_name') or '号主'} 到场互动",
                        )
                if event["type"] == "gift":
                    gift_ctx = meta.get("gift_context") if isinstance(meta.get("gift_context"), dict) else {}
                    coins = int(
                        gift_ctx.get("coins")
                        or meta.get("price")
                        or meta.get("coin")
                        or meta.get("total_coin")
                        or 0
                    )
                    gift_name = str(
                        gift_ctx.get("gift_name")
                        or meta.get("gift_name")
                        or meta.get("name")
                        or event.get("text")
                        or "礼物"
                    ).strip()
                    if (
                        coins >= 10
                        or gift_ctx.get("executed")
                        or gift_ctx.get("matched_rule_id")
                        or meta.get("paid_support") is True
                    ):
                        self.record_milestone(
                            "gift",
                            f"{event.get('display_name') or '观众'} 送出 {gift_name}（{coins}）",
                        )
                plugin_outcomes = meta.get("plugin_outcomes")
                if isinstance(plugin_outcomes, list) and plugin_outcomes:
                    first_outcome = plugin_outcomes[0] if isinstance(plugin_outcomes[0], dict) else {}
                    self.record_milestone(
                        "live_outcome",
                        str(first_outcome.get("summary") or f"互动结果：{first_outcome.get('kind') or 'event'}"),
                    )
                    outcome_data = first_outcome.get("data") if isinstance(first_outcome.get("data"), dict) else {}
                    if (
                        outcome_data.get("shared_experience") is True
                        and event.get("platform_user_id")
                        and meta.get("_live_account")
                    ):
                        acct = str(meta.get("_live_account") or "")
                        self.runtime.relationships.record_live_experience(
                            job["session_id"],
                            character["id"],
                            event["platform"],
                            event["platform_user_id"],
                            source_id=f"live_exp:{job['session_id']}:{event['event_id']}",
                            kind=str(first_outcome.get("kind")),
                            summary=str(first_outcome.get("summary") or first_outcome.get("kind")),
                            account_id=acct,
                            private_owner=getattr(getattr(self.runtime, "daily_memory", None), "private_owner", None),
                            memory_enabled=self._memory_enabled(character, acct),
                        )
                else:
                    for kind in LIVE_OUTCOMES:
                        if kind in meta:
                            outcome_data = meta[kind] if isinstance(meta[kind], dict) else {}
                            summary = (
                                outcome_data.get("summary")
                                or outcome_data.get("spoken_text")
                                or f"互动事件：{kind}"
                            )
                            self.record_milestone("live_outcome", str(summary))
                            break
                live_scope = "live:" + job["session_id"]
                if str(event.get("text") or "").strip():
                    self.runtime.context.memory.record(
                        live_scope, character, event["event_id"], "user", event["text"]
                    )
                suppress_assistant = bool(
                    check.get("organized_memory") or "memory_preference_revision" in check or check.get("fictional_life")
                )
                if not suppress_assistant and spoken and spoken.strip():
                    self.runtime.context.memory.record(
                        live_scope,
                        character,
                        event["event_id"],
                        "assistant",
                        spoken,
                        kind=check.get("memory_kind") or "role_story",
                    )
                if not check.get("fictional_life") and job["session_id"] == self.session_id and self.record_spoken_observation(
                    job["id"], event, spoken, character,
                ):
                    self.arbiter.push_cognitive_event({"kind": "refresh"})
                fts = getattr(self.runtime, "episodic_fts", None)
                if fts is not None:
                    try:
                        episode = spoken_episode(
                            job_id=job["id"], session_id=job["session_id"], character_id=character.get("id"),
                            event=event, spoken=spoken, check=check, occurred_at=time.time(),
                        )
                        if episode:
                            fts.index_entry(**episode)
                    except Exception:
                        logging.getLogger(__name__).debug("Failed to index live_spoken_episode", exc_info=True)
            if (
                event["type"] == "chat"
                and event["platform"] not in {HANDOFF_PLATFORM, "voice_bridge", "game_delta", POLL_CUE_PLATFORM, "live_interrupt"}
                and not meta.get("_live_entry_welcome")
            ):
                self.observe_relationship(character, event)
            self.last_played = self.store.job(job["id"])
            self.last_activity = time.monotonic()
            self.playback = None
            self.playback_done.set()
            self.media_changed.set()
            return True
        if data.get("type") == "failed" and job["status"] not in TERMINAL:
            observe(self.runtime, "playback_stopped")
            message = "浏览器播放失败，请检查自动播放权限／音频设备"
            self.store.update_job(
                job["id"], status="failed", error=message
            )
            self.store.execute(
                "UPDATE events SET status='failed',reason=? WHERE id=?", (message, job["event_id"])
            )
            self.runtime.error = message
            self.playback = None
            self.playback_done.set()
            self.media_changed.set()
            return True
        return False
