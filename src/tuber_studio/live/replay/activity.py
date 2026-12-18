"""Post-live highlights participate in the same admission and release lifecycle as video."""

import asyncio
import time

from ...core.activity import ActivityOffer
from ...core.plugins import PluginMeta
from .archive import ranges_for
from .models import ClipCreate


class HighlightActivity:
    meta = PluginMeta(
        id="highlights",
        domain="activity",
        name="高光切片",
        capabilities=["production"],
        description="下播后根据复问和已播反应自动提取独立高光，保存为受保护的本地素材。",
    )

    def __init__(self, runtime):
        self.runtime = runtime
        self.task = None
        self.checkpoint = ""

    def pending(self, ctx):
        return self.runtime.store.one(
            "SELECT c.* FROM replay_candidates c JOIN replay_recordings r ON r.id=c.recording_id "
            "JOIN replay_owners s ON r.id=s.owner_id WHERE c.state='pending' AND s.character_id=? AND s.character_version=? "
            "AND s.account_id=? "
            "AND r.state='ended' AND r.expires_at>? ORDER BY r.started_at,c.start_ms LIMIT 1",
            (ctx.character_id, ctx.character_version, ctx.account_id, time.time()),
        )

    def inspect(self, ctx):
        archive = self.runtime.replays
        if self.task and not self.task.done():
            return ActivityOffer(
                available=True,
                active=True,
                phase="rendering",
                resources=["render"],
                checkpoint=self.checkpoint,
            )
        if (
            not archive.policy().enabled
            or not self.runtime.plugins.get_registry("replay_media").enabled_plugins()
        ):
            return ActivityOffer(available=False, reason="录播或媒体插件未开启")
        if self.runtime.live.state != "stopped" or archive.extraction_lock.locked():
            return ActivityOffer(available=False, reason="等待直播或当前提取结束")
        row = self.pending(ctx)
        if not row:
            return ActivityOffer(available=True, demand=False, reason="暂无待处理的高光")
        spans = ranges_for(self.runtime.store, row["id"]) or [row]
        length = sum(span["end_ms"] - span["start_ms"] for span in spans)
        return ActivityOffer(
            available=True,
            phase="ready",
            resources=["render"],
            checkpoint=row["id"],
            minimum_seconds=max(1, length // 1000),
        )

    async def advance(self, ctx):
        if not ctx.allowed or (self.task and not self.task.done()):
            return
        if row := self.pending(ctx):
            self.checkpoint = row["id"]
            body = ClipCreate(
                recording_id=row["recording_id"],
                candidate_id=row["id"],
                title=row["title"],
                ranges=ranges_for(self.runtime.store, row["id"]),
                start_ms=row["start_ms"],
                end_ms=row["end_ms"],
            )
            self.task = asyncio.create_task(
                self.runtime.plugins.get_registry("activity").arun_isolated(
                    self.meta.id, self.runtime.replays.save_clip, body, timeout_seconds=None
                )
            )
            self.task.add_done_callback(lambda _: self.runtime.agenda.wake())

    async def pause(self, ctx, reason):
        await self.close()

    async def close(self):
        if self.task and not self.task.done():
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
