"""Read model and lifecycle for the single public program being recorded by Studio."""

import asyncio
import json
import logging
import time

from ...core.replay import MAX_DRIFT_MS, SEGMENT_SECONDS
from ...core.store import dump
from ...infra.media.creative_space import SpaceConflict
from .archive import events_for, initialize, public_event, ranges_for, set_ranges, slice_plan
from .capture import Capture, new_id
from .clips import Highlights
from .control_specs import REPLAY_CONTROL_SPECS
from .events import ProgramEvents
from .models import (
    MAX_TITLE_CHARS,
    MIN_CLIP_MS,
    CandidateView,
    ClipCreate,
    ClipView,
    RecordingView,
    ReplayPolicy,
    ReplayStatus,
    SegmentView,
)


class ReplayService(Capture, ProgramEvents, Highlights):
    def __init__(self, runtime):
        self.runtime = runtime
        self.store = runtime.store
        self.space = runtime.creative_space
        self.capture_lock = asyncio.Lock()
        self.extraction_lock = asyncio.Lock()
        self.warning = ""
        self.active = None
        self.reserved = None
        self.spoken_start = None
        initialize(self.store)
        self.recover()

    def policy(self):
        return ReplayPolicy.model_validate(self.store.get("replay_policy", {}))

    def configure(self, body):
        with self.space.transaction() as db:
            if body.revision != self.store.get("replay_revision", "initial"):
                raise SpaceConflict("录播设置已更改，请刷新后重试")
            db.executemany(
                "INSERT OR REPLACE INTO kv VALUES(?,?)",
                [
                    ("replay_policy", dump(body.policy.model_dump())),
                    ("replay_revision", dump(new_id())),
                ],
            )
        if self.active and not body.policy.enabled:
            self.warning = "录播已停用，已完成分段仍保留"
            if not self.capture_lock.locked():
                self.finalize(self.active["id"], interrupted=True)
        return self.status()

    def record(self, key):
        row = self.store.one("SELECT * FROM replay_recordings WHERE id=?", (key,))
        if not row:
            raise ValueError("录播不存在")
        return row

    def segments(self, key):
        return self.store.all("SELECT * FROM replay_segments WHERE recording_id=? ORDER BY sequence", (key,))

    def media(self, asset_id):
        if not self.store.one(
            "SELECT asset_id FROM replay_segments WHERE asset_id=? AND state='ready' "
            "UNION SELECT asset_id FROM replay_clips WHERE asset_id=?",
            (asset_id, asset_id),
        ):
            raise FileNotFoundError
        return self.space.path(asset_id)

    def url(self, asset):
        if asset:
            try:
                self.space.path(asset)
                return "/api/v1/live/replays/media/" + asset
            except (ValueError, OSError):
                pass
        return ""

    def segment_view(self, row):
        url = self.url(row["asset_id"])
        missing = not url and row["state"] == "ready"
        return SegmentView(
            id=row["id"],
            asset_id=row["asset_id"],
            state="missing" if missing else row["state"],
            reason="源文件已过期或不可用" if missing else row["reason"],
            start_ms=row["start_ms"],
            end_ms=row["end_ms"],
            url=url,
        )

    def recording_view(self, row):
        key = row["id"]
        segments = [self.segment_view(s) for s in self.segments(key)]
        candidates = self.store.all(
            "SELECT id,title,reason,state,start_ms,end_ms FROM replay_candidates "
            "WHERE recording_id=? ORDER BY start_ms",
            (key,),
        )
        expired = row["expires_at"] and row["expires_at"] <= time.time() and not any(s.url for s in segments)
        return RecordingView(
            id=key,
            session_id=row["session_id"],
            state="expired" if expired else row["state"],
            started_at=row["started_at"],
            expires_at=row["expires_at"],
            reason=row["reason"],
            segments=segments,
            duration_ms=max((s.end_ms for s in segments), default=0),
            events=[public_event(e) for e in events_for(self.store, key)],
            candidates=[CandidateView(**c, ranges=ranges_for(self.store, c["id"])) for c in candidates],
        )

    def get_clip(self, key):
        row = self.store.one("SELECT * FROM replay_clips WHERE id=?", (key,))
        if not row or not (url := self.url(row["asset_id"])):
            raise ValueError("独立高光不存在或素材已失效")
        return self.clip_view(row, url)

    def clip_view(self, r, url):
        return ClipView(
            id=r["id"],
            ranges=ranges_for(self.store, r["id"]),
            asset_id=r["asset_id"],
            recording_id=r["recording_id"],
            title=r["title"],
            url=url,
            start_ms=r["start_ms"],
            end_ms=r["end_ms"],
            duration_ms=r["duration_ms"],
            events=[public_event(e) for e in json.loads(r["events"])],
        )

    def status(self):
        live = self.runtime.live
        recordings = self.store.all("SELECT * FROM replay_recordings ORDER BY started_at DESC")
        clips = self.store.all("SELECT * FROM replay_clips ORDER BY created_at DESC")
        return ReplayStatus(
            max_drift_ms=MAX_DRIFT_MS,
            min_clip_ms=MIN_CLIP_MS,
            max_title_chars=MAX_TITLE_CHARS,
            revision=self.store.get("replay_revision", "initial"),
            policy=self.policy(),
            fields=list(REPLAY_CONTROL_SPECS),
            session_id=live.session_id or "",
            live_state=live.state,
            player_connected=bool(live.overlay),
            streaming=None,
            warning=self.warning,
            space=self.space.status(),
            recordings=[self.recording_view(row) for row in recordings],
            clips=[
                self.clip_view(r, url)
                for r in clips
                if (url := self.url(r["asset_id"]))
            ],
        )

    def propose(self, key, parts):
        events = events_for(self.store, key)
        end = max((s["end_ms"] for s in parts), default=0)
        registry = self.runtime.plugins.get_registry("highlight_selector")
        for plugin in registry.enabled_plugins():

            def proposals():
                items = []
                # Keep malformed ranges and mutations inside this selector's fault boundary.
                for item in plugin.propose([dict(e) for e in events], end):
                    proposal = CandidateView(id=new_id(), state="pending", **item)
                    ClipCreate(
                        recording_id=key,
                        title=proposal.title,
                        start_ms=proposal.start_ms,
                        end_ms=proposal.end_ms,
                        ranges=proposal.ranges,
                    )
                    items.append(proposal)
                return items

            result = registry.run_isolated(plugin.meta.id, proposals, timeout_seconds=None)
            if not result.ok:
                self.warning = "选段插件异常，仍可手动截取"
                continue
            for item in result.result:
                try:
                    for span in item.ranges or [item]:
                        slice_plan(parts, span.start_ms, span.end_ms)
                        if any(
                            e["kind"] == "gap" and span.start_ms <= e["at_ms"] < span.end_ms for e in events
                        ):
                            item.state = "gap"
                except ValueError:
                    item.state = "gap"
                with self.space.transaction() as db:
                    db.execute(
                        "INSERT INTO replay_candidates VALUES(?,?,?,?,?,?,?)",
                        (item.id, key, item.start_ms, item.end_ms, item.title, item.reason, item.state),
                    )
                    set_ranges(db, item.id, item.ranges)

    def finalize(self, key, *, interrupted=False):
        row = self.record(key)
        ended = row["ended_at"] or (row["last_seen"] if interrupted else time.time())
        expires = ended + self.policy().retention_days * 86400
        self.release_hold()
        parts = self.segments(key)
        interrupted = interrupted or not parts or any(s["state"] != "ready" for s in parts)
        reason = self.warning or ("录制中断，已完成的分段可回放" if interrupted else "")
        with self.space.transaction() as db:
            db.execute(
                "UPDATE replay_recordings SET state=?,ended_at=?,expires_at=?,reason=? WHERE id=?",
                ("interrupted" if interrupted else "ended", ended, expires, reason, key),
            )
            for part in parts:
                if asset := part["asset_id"]:
                    try:
                        self.space.expire_at(asset, expires)
                    except ValueError:
                        self.warning = "录播分段的空间登记缺失，请核对资产"
                    self.space.reference(asset, "capture:" + key, active=False)
        self.active = None
        self.spoken_start = None
        self.propose(key, parts)
        self.runtime.agenda.wake()

    def recover(self):
        # Recuts hold a short-lived lease on a saved highlight. Initial extractions
        # retain their source references until an explicit retry or discard.
        with self.space.transaction():
            for clip in self.store.all("SELECT id,asset_id FROM replay_clips"):
                self.space.reference(clip["asset_id"], "clip:recut:" + clip["id"], active=False)
        self.store.execute(
            "UPDATE replay_segments SET state='failed',reason='压缩中断' WHERE state='processing'"
        )
        self.store.execute(
            "UPDATE replay_candidates SET state='failed',reason='提取中断，原片仍受保护' WHERE state='extracting'"
        )
        for row in self.store.all("SELECT id FROM replay_recordings WHERE state='recording'"):
            self.finalize(row["id"], interrupted=True)

    def maintain_safely(self):
        try:
            self.maintain()
        except Exception:
            logging.getLogger(__name__).exception("录播维护失败")
            self.warning = "录播维护失败，请核对创作空间"

    def maintain(self):
        if self.active and not self.capture_lock.locked():
            row = self.record(self.active["id"])
            if time.time() - row["last_seen"] > 3 * SEGMENT_SECONDS:
                self.finalize(row["id"], interrupted=True)
        self.space.maintain()
