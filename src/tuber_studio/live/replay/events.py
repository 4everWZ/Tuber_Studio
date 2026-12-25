"""Index live facts only after the public room or the actual player accepted them."""

import logging
import time

from ...core.models import NON_SPEECH_LIVE_TYPES
from ...persona.memory.live_receipts import HANDOFF_PLATFORM, PRIVATE_LIVE_VOICE_PLATFORM
from .capture import new_id

log = logging.getLogger(__name__)


def observe(runtime, method, *args, **kwargs):
    archive = getattr(runtime, "replays", None)
    if not archive or not archive.active or archive.active.get("ended_at"):
        return
    try:
        getattr(archive, method)(*args, **kwargs)
    except Exception:
        archive.warning = "现场记录异常，已中断录制"
        log.exception("录播事件写入失败")


class ProgramEvents:
    def elapsed(self):
        return max(0, round((time.time() - self.active["started_at"]) * 1000))

    def note(self, kind, text, *, at_ms=None, end_ms=None, speaker="", emotion="", source=None):
        if (
            not self.active
            or self.active.get("ended_at")
            or self.runtime.live.session_id != self.active["session_id"]
        ):
            return
        self.store.execute(
            "INSERT OR IGNORE INTO replay_events(recording_id,at_ms,kind,text,speaker,emotion,source,end_ms) "
            "VALUES(?,?,?,?,?,?,?,?)",
            (
                self.active["id"],
                self.elapsed() if at_ms is None else at_ms,
                kind,
                text,
                speaker,
                emotion,
                source or new_id(),
                end_ms,
            ),
        )

    def barrage(self, event, text):
        if event.platform in {HANDOFF_PLATFORM, PRIVATE_LIVE_VOICE_PLATFORM} or event.event_id.startswith(
            "voice:"
        ):
            return
        self.note(
            "barrage",
            text[:240],
            speaker=event.display_name or "",
            source=f"{event.platform}:{event.event_id}",
        )

    def played(self, job_id, playback, *, started, partial=False):
        job = self.store.job(job_id)
        source = self.store.event(job["event_id"])["payload"]
        now = self.elapsed()
        if started:
            self.spoken_start = None
            if self.private_since is not None:
                self.private_intervals.append((self.private_since, now))
                self.private_since = None
            if source.get("platform") in {HANDOFF_PLATFORM, PRIVATE_LIVE_VOICE_PLATFORM} or str(
                source.get("event_id", "")
            ).startswith("voice:"):
                self.private_since = max(0, now - 500)
                return
            self.spoken_start = None if partial else now
            if mood := playback.get("emotion"):
                self.note("emotion", str(mood), emotion=str(mood), at_ms=now)
        elif self.private_since is not None:
            self.private_intervals.append((self.private_since, now + 500))
            self.private_since = None
        elif self.spoken_start is not None:
            is_media = source.get("type") in NON_SPEECH_LIVE_TYPES
            label = "歌曲" if source.get("type") == "song" else "音效"
            text = playback.get("text")
            if is_media and not text:
                text = label
            if text:
                self.note(
                    "media" if is_media else "speech",
                    f"{label}：{text}" if is_media else text,
                    at_ms=self.spoken_start,
                    end_ms=now if now > self.spoken_start else None,
                    emotion=playback.get("emotion") or "",
                    source=f"{job_id}:{playback.get('generation', 0)}:{self.spoken_start}",
                )
            self.spoken_start = None

    def playback_stopped(self):
        self.spoken_start = None
        if self.private_since is not None:
            self.private_intervals.append((self.private_since, self.elapsed() + 500))
            self.private_since = None

    def connected(self):
        if self.overlay_lost:
            self.note("gap", "演出页已重新连接")
            self.overlay_lost = False

    def disconnected(self):
        self.overlay_lost = True
        self.playback_stopped()
        self.note("gap", "演出页已断开")

    def live_ended(self):
        self.playback_stopped()
        self.active["ended_at"] = self.active.get("ended_at") or time.time()
        self.store.execute(
            "UPDATE replay_recordings SET ended_at=? WHERE id=? AND ended_at IS NULL",
            (self.active["ended_at"], self.active["id"]),
        )
