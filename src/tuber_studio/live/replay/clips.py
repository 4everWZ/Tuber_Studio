"""Protect sources before extraction and detach verified highlights from the full recording."""

import json
import time

from ...core.replay import MAX_DRIFT_MS
from ...core.video_creation import production_account
from ...infra.media.creative_space import SpaceConflict
from .archive import cut_events, events_for, plan_ranges, set_ranges
from .capture import Media, directory, new_id


class Highlights:
    def can_adapt(self, clip_id, *, automatic=False):
        """Legacy clips require a deliberate owner action. Never infer an account from a title."""
        if not self.store.one("SELECT 1 FROM replay_clips WHERE id=?", (clip_id,)):
            return False
        row = self.store.one("SELECT * FROM replay_owners WHERE owner_id=?", (clip_id,))
        if not row:
            return not automatic
        character = self.runtime.character
        account = production_account(self.runtime)
        return (
            row["character_id"] == character["id"]
            and row["character_version"] == character["version"]
            and (row["account_id"] == account if row["account_id"] else not automatic)
        )

    def _candidate(self, recording, key):
        row = self.store.one(
            "SELECT * FROM replay_candidates WHERE recording_id=? AND id=?", (recording, key)
        )
        if not row or row["state"] in {"saved", "discarded"}:
            raise SpaceConflict("高光候选已处理或不可用")
        return row

    def discard(self, body):
        if self.extraction_lock.locked():
            raise SpaceConflict("正在提取，暂时不能舍弃")
        row = self._candidate(body.recording_id, body.candidate_id)
        self._release_candidate(row["recording_id"], row["id"])
        self.store.execute("UPDATE replay_candidates SET state='discarded' WHERE id=?", (row["id"],))
        return self.status()

    def _release_candidate(self, recording, candidate):
        for segment in self.segments(recording):
            if segment["asset_id"]:
                self.space.reference(segment["asset_id"], "clip:" + candidate, active=False)

    async def save_clip(self, body):
        if self.extraction_lock.locked():
            raise SpaceConflict("正在提取另一个高光")
        async with self.extraction_lock:
            parent = self.store.one("SELECT * FROM replay_clips WHERE id=?", (body.recording_id,))
            if parent:
                if body.candidate_id:
                    raise ValueError("复剪不能套用整场候选")
                segment = {
                    "id": parent["id"],
                    "state": "ready",
                    "start_ms": 0,
                    "end_ms": parent["duration_ms"],
                    "asset_id": parent["asset_id"],
                }
                parts = plan_ranges([segment], body)
                owner = "recut:" + parent["id"]
                try:
                    await self._extract(owner, body, parts, events=json.loads(parent["events"]))
                finally:
                    self.space.reference(parent["asset_id"], "clip:" + owner, active=False)
                return self.status()
            recording = self.record(body.recording_id)
            if recording["state"] not in {"ended", "interrupted"}:
                raise SpaceConflict("请先结束录制再提取")
            parts = plan_ranges(self.segments(body.recording_id), body)
            if body.candidate_id:
                candidate = self._candidate(body.recording_id, body.candidate_id)["id"]
            else:
                failed = self.store.one(
                    "SELECT id FROM replay_candidates WHERE recording_id=? AND start_ms=? AND end_ms=? "
                    "AND title=? AND state='failed'",
                    (body.recording_id, body.start_ms, body.end_ms, body.title),
                )
                candidate = failed["id"] if failed else new_id()
                if not failed:
                    self.store.execute(
                        "INSERT INTO replay_candidates VALUES(?,?,?,?,?,?,'pending')",
                        (candidate, body.recording_id, body.start_ms, body.end_ms, body.title, "手动选段"),
                    )
            with self.space.transaction() as db:
                db.execute(
                    "UPDATE replay_candidates SET state='extracting',start_ms=?,end_ms=?,title=? WHERE id=?",
                    (body.start_ms, body.end_ms, body.title, candidate),
                )
                set_ranges(db, candidate, body.ranges)
            try:
                await self._extract(candidate, body, parts)
            except BaseException:
                self.store.execute(
                    "UPDATE replay_candidates SET state='failed', reason=? WHERE id=?",
                    ("提取未完成，保留原片，可重试或舍弃", candidate),
                )
                raise
            return self.status()

    async def _extract(self, candidate, body, parts, *, events=None):
        key = new_id()
        media = Media(self.runtime.plugins)
        sources = []
        for segment, left, right in parts:
            asset_id = segment["asset_id"]
            self.space.reference(asset_id, "clip:" + candidate)
            path = self.space.path(asset_id)
            sources.append((path, left - segment["start_ms"], right - segment["start_ms"]))
        timeline = cut_events(
            parts, events if events is not None else events_for(self.store, body.recording_id)
        )
        duration = sum(end - start for _, start, end in sources)
        target = directory(self.space, "highlights") / (key + ".mp4")
        token = self.space.reserve(media.estimate(duration), purpose="独立高光")
        registered = False
        try:
            info = await media.run("extract", sources, target)
            for segment, _, _ in parts:
                self.space.path(segment["asset_id"])
            if abs(info.duration_ms - duration) > MAX_DRIFT_MS:
                raise ValueError("独立高光时长校验未通过")
            with self.space.transaction() as db:
                asset = self.space.commit(
                    token, target, category="highlight", source=body.recording_id, protected=True
                )
                db.execute(
                    "INSERT INTO replay_clips VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (
                        key,
                        body.recording_id,
                        candidate,
                        asset,
                        body.title.strip(),
                        body.start_ms,
                        body.end_ms,
                        info.duration_ms,
                        timeline,
                        time.time(),
                    ),
                )
                db.execute(
                    "INSERT INTO replay_owners SELECT ?,account_id,character_id,character_version "
                    "FROM replay_owners WHERE owner_id=?",
                    (key, body.recording_id),
                )
                set_ranges(db, key, body.ranges)
                if events is None:
                    db.execute("UPDATE replay_candidates SET state='saved' WHERE id=?", (candidate,))
                    self._release_candidate(body.recording_id, candidate)
            registered = True
        finally:
            if not registered:
                target.unlink(missing_ok=True)
                self.space.release(token)
