"""Segment admission and transport. Only the administrator-selected program output is accepted."""

import time
from uuid import uuid4

from ...core.replay import MAX_DRIFT_MS, SEGMENT_BYTES, SEGMENT_SECONDS
from ...core.validation import linked
from ...core.video_creation import production_account
from ...infra.media.creative_space import SpaceConflict, SpaceInsufficient
from .models import CaptureTicket


def new_id():
    return uuid4().hex


def directory(space, name):
    path = space.root / name
    if linked(space.root) or linked(path):
        raise ValueError("录播目录不可使用链接")
    path.mkdir(exist_ok=True)
    return path


class Media:
    def __init__(self, hub):
        self.registry = hub.get_registry("replay_media")
        self.plugin = next(iter(self.registry.enabled_plugins()), None)
        if not self.plugin:
            raise ValueError("未启用录播媒体插件")

    def estimate(self, duration):
        res = self.registry.run_isolated(
            self.plugin.meta.id,
            self.plugin.estimate_bytes,
            duration,
            timeout_seconds=None,
            mark_success=False,
        )
        if not res.ok:
            raise ValueError("无法估算录播空间")
        return res.result

    async def run(self, method, *args):
        key = self.plugin.meta.id
        if not self.registry.is_enabled(key):
            raise ValueError("录播媒体插件已关闭")
        res = await self.registry.arun_isolated(
            key, getattr(self.plugin, method), *args, timeout_seconds=None
        )
        if not res.ok:
            raise ValueError("音画处理失败，请检查媒体轨道、时码和编解码器")
        return res.result


class Capture:
    def begin(self, session_id):
        live = self.runtime.live
        if not self.policy().enabled:
            raise ValueError("请先启用录播")
        if not live.live_schedules.live_enabled() or live.state != "live" or live.session_id != session_id:
            raise SpaceConflict("本地直播场次已变化或尚未开始")
        if self.active:
            raise SpaceConflict("已有录制正在进行")
        media = Media(self.runtime.plugins)
        required = SEGMENT_BYTES + media.estimate(SEGMENT_SECONDS * 1000 + 1500)
        key, now = new_id(), time.time()
        try:
            self.reserved = self.space.reserve(required, purpose="录播首段")
        except SpaceInsufficient:
            self.warning = "空间不足，无法开始录制。直播不受影响"
            raise
        try:
            character = self.runtime.character
            with self.space.transaction() as db:
                db.execute(
                    "INSERT INTO replay_owners VALUES(?,?,?,?)",
                    (key, production_account(self.runtime), character["id"], character["version"]),
                )
                db.execute(
                    "INSERT INTO replay_recordings(id,session_id,started_at,state,last_seen) VALUES(?,?,?,'recording',?)",
                    (key, session_id, now, now),
                )
        except BaseException:
            self.release_hold()
            raise
        self.active = self.record(key)
        self.warning = ""
        self.overlay_lost = False
        self.private_since = None
        self.private_intervals = []
        # If a private response is already in progress the first affected segment is unusable.
        playback = live.playback or {}
        if playback.get("started") and live.current_id:
            try:
                self.played(live.current_id, playback, started=True, partial=True)
            except Exception:
                self.warning = "无法核对正在播放的来源，录制已中止"
                self.finalize(key, interrupted=True)
                raise SpaceConflict(self.warning) from None
        return CaptureTicket(
            recording_id=key, started_at=now, segment_seconds=SEGMENT_SECONDS, max_bytes=SEGMENT_BYTES
        )

    def release_hold(self):
        if self.reserved:
            self.space.release(self.reserved)
            self.reserved = None

    def signal(self):
        live = self.runtime.live
        return {
            "recording_id": self.active["id"] if self.active else "",
            "session_id": live.session_id or "",
            "continue_recording": bool(
                self.active
                and self.policy().enabled
                and live.state != "stopped"
                and self.active["session_id"] == live.session_id
                and not self.warning
            ),
            "warning": self.warning,
        }

    def require_recording(self, key):
        if not self.active or self.active["id"] != key:
            raise SpaceConflict("录制已结束或会话不匹配")

    def remaining(self, start):
        live = self.runtime.live
        if live.session_id and live.session_id != self.active["session_id"]:
            raise SpaceConflict("录播场次已切换")
        end = self.active.get("ended_at")
        if end is None:
            if live.state == "stopped":
                raise SpaceConflict("场次已结束，缺少下播时间")
            return None
        remaining = int((end - self.active["started_at"]) * 1000) - start
        if remaining <= 0:
            raise SpaceConflict("分段已超出下播时间")
        return remaining

    def private_overlap(self, start, end):
        return (self.private_since is not None and self.private_since < end) or any(
            a < end and b > start for a, b in self.private_intervals
        )

    async def ingest(self, key, sequence, start, duration, stream, length):
        if not 0 < length <= SEGMENT_BYTES or not 0 < duration <= SEGMENT_SECONDS * 2000 or start < 0:
            raise ValueError("分段大小或时码无效")
        async with self.capture_lock:
            self.require_recording(key)
            if not self.policy().enabled:
                raise SpaceConflict("录播已停用")
            last = self.store.one(
                "SELECT * FROM replay_segments WHERE recording_id=? ORDER BY sequence DESC LIMIT 1", (key,)
            )
            if sequence == 0 and start <= MAX_DRIFT_MS:
                start = 0
            if last and last["sequence"] == sequence and last["start_ms"] == start:
                return self.segment_view(last)
            if sequence != (last["sequence"] + 1 if last else 0) or (
                last and start < last["end_ms"] - MAX_DRIFT_MS
            ):
                raise SpaceConflict("分段顺序不连续或时码倒退")
            self.remaining(start)
            if start + duration > self.elapsed() + 1500:
                raise ValueError("分段超出现场时间")
            if start - (last["end_ms"] if last else 0) > MAX_DRIFT_MS:
                self.note("gap", "录播中断后恢复", at_ms=last["end_ms"] if last else 0)
            sid = new_id()
            self.store.execute(
                "INSERT INTO replay_segments(id,recording_id,sequence,start_ms,end_ms,state) VALUES(?,?,?,?,?,'processing')",
                (sid, key, sequence, start, start + duration),
            )
            try:
                if self.private_overlap(start, start + duration):
                    self.isolate(sid, start)
                else:
                    await self._write(stream, key, sid, start, duration, length)
            except BaseException as exc:
                self.warning = (
                    "空间不足，录播已中断，直播继续"
                    if isinstance(exc, SpaceInsufficient)
                    else "该段写入或压缩失败，录播已中断"
                )
                self.fail_segment(sid, start, self.warning)
                raise
            finally:
                self.release_hold()
                self.store.execute("UPDATE replay_recordings SET last_seen=? WHERE id=?", (time.time(), key))
            return self.segment_view(self.store.one("SELECT * FROM replay_segments WHERE id=?", (sid,)))

    async def _write(self, stream, key, sid, start, duration, length):
        media = Media(self.runtime.plugins)
        if duration > SEGMENT_SECONDS * 1000:
            self.release_hold()
        if not self.reserved:
            self.reserved = self.space.reserve(length + media.estimate(duration + 1500), purpose="录播压缩")
        source = directory(self.space, "temporary") / (sid + ".source")
        target = directory(self.space, "recordings") / (sid + ".mp4")
        committed = False
        try:
            count = 0
            with source.open("xb") as file:
                async for chunk in stream:
                    count += len(chunk)
                    if count > length:
                        raise ValueError("录播分段超出申报长度")
                    file.write(chunk)
            if count != length:
                raise ValueError("分段传输不完整")
            measured = await media.run("probe", source)
            if abs(measured.duration_ms - duration) > 1500:
                raise ValueError("上传媒体时长与现场时码不符")
            remaining = self.remaining(start)
            if remaining is not None and remaining < measured.duration_ms:
                # The browser sees stop on its next heartbeat. Trim the tail at
                # the server's boundary before the file can enter the archive.
                result = await media.run("extract", [(source, 0, remaining)], target)
            else:
                result = await media.run("compress", source, target)
            remaining = self.remaining(start)
            if remaining is not None and result.duration_ms > remaining + MAX_DRIFT_MS:
                raise SpaceConflict("实际音画超出下播时间")
            retained = result.duration_ms if remaining is None else min(remaining, result.duration_ms)
            if not self.policy().enabled:
                raise SpaceConflict("录播已停用")
            if self.private_overlap(start, start + result.duration_ms):
                self.isolate(sid, start)
                return
            source.unlink()
            with self.space.transaction() as db:
                asset = self.space.commit(self.reserved, target, category="recording", source=key)
                self.space.reference(asset, "capture:" + key)
                db.execute(
                    "UPDATE replay_segments SET end_ms=?,asset_id=?,state='ready' WHERE id=?",
                    (start + retained, asset, sid),
                )
            committed = True
            self.reserved = None
        finally:
            source.unlink(missing_ok=True)
            if not committed:
                target.unlink(missing_ok=True)

    def isolate(self, sid, start):
        reason = "片段包含非公开内容，已隔离"
        self.store.execute("UPDATE replay_segments SET state='isolated', reason=? WHERE id=?", (reason, sid))
        self.note("gap", reason, at_ms=start)

    def fail_segment(self, sid, start, reason):
        self.store.execute("UPDATE replay_segments SET state='failed', reason=? WHERE id=?", (reason, sid))
        self.note("gap", reason, at_ms=start)

    async def finish(self, key, *, interrupted=False):
        async with self.capture_lock:
            self.require_recording(key)
            self.finalize(key, interrupted=interrupted or bool(self.warning))
            return self.status()
