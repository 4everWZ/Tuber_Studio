"""Run one interruptible video stage per agenda turn. Publication remains a separate operation."""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass
from typing import Any

from ...core.activity import ActivityContext, ActivityOffer
from ...core.plugins import PluginMeta
from ...operations.facade import latest_completed_video
from . import remotion_planner
from .remotion_video import RemotionVideoSkill


@dataclass(frozen=True)
class _Work:
    phase: str
    bvid: str
    job_id: str = ""
    revision: float = 0
    watched: dict[str, Any] | None = None


def _scope(ctx: ActivityContext) -> tuple[str, str, int]:
    return ctx.account_id, ctx.character_id, ctx.character_version


class VideoActivityPlugin:
    meta = PluginMeta(
        id="video",
        name="Code to Video",
        domain="activity",
        capabilities=["production"],
        description="依据公开观看记录选题，按脚本、配音工程、成片质检分阶段推进到待审核。",
    )

    def __init__(self, runtime: Any) -> None:
        self.runtime = runtime
        self.store = runtime.store
        self._task: asyncio.Task | None = None
        self._active: ActivityOffer | None = None
        self._active_scope: tuple[str, str, int] | None = None
        with self.store.db:
            self.store.db.execute("""
                CREATE TABLE IF NOT EXISTS video_activity_progress(
                    account_id TEXT NOT NULL, character_id TEXT NOT NULL, character_version INTEGER NOT NULL,
                    bvid TEXT NOT NULL, occurrence TEXT NOT NULL, job_id TEXT NOT NULL,
                    revision REAL NOT NULL, checkpoint TEXT NOT NULL,
                    PRIMARY KEY(account_id, character_id, character_version, bvid)
                )
            """)

    @property
    def skill(self) -> RemotionVideoSkill:
        return self.runtime.remotion_skill

    def _matches(self, ctx: ActivityContext) -> bool:
        char = self.skill._current_character()
        return bool(ctx.account_id and ctx.character_id) and _scope(ctx) == (
            self.skill._account_id(),
            str(char.get("id") or ""),
            int(char.get("version") or 1),
        )

    def _checkpoint(self, ctx: ActivityContext, work: _Work, stage: str, job_id: str) -> None:
        job = self.skill.get_job(job_id) if job_id else None
        revision = float(job["updated_at"]) if job else 0
        with self.store.db:
            self.store.db.execute(
                """
                INSERT INTO video_activity_progress VALUES(?,?,?,?,?,?,?,?)
                ON CONFLICT(account_id, character_id, character_version, bvid) DO UPDATE SET
                    occurrence=excluded.occurrence, job_id=excluded.job_id,
                    revision=excluded.revision, checkpoint=excluded.checkpoint
            """,
                (*_scope(ctx), work.bvid, ctx.occurrence, job_id, revision, stage),
            )

    def _next(self, ctx: ActivityContext) -> tuple[_Work | None, str, str]:
        # Ownership ends on any manual edit, deletion, regeneration or review. A process
        # interrupted during encoding can only restart from the already prepared project.
        row = self.store.one(
            """
            SELECT v.bvid, v.job_id, v.revision, v.checkpoint
            FROM video_activity_progress v JOIN remotion_video_jobs j ON j.id=v.job_id
            WHERE v.account_id=? AND v.character_id=? AND v.character_version=?
              AND j.account_id=v.account_id AND j.character_id=v.character_id
              AND j.character_version=v.character_version AND j.updated_at=v.revision
              AND v.checkpoint=j.status AND v.checkpoint IN ('script_planned','project_ready','rendering')
            ORDER BY v.revision LIMIT 1
        """,
            _scope(ctx),
        )
        if row:
            phase = "preparing" if row["checkpoint"] == "script_planned" else "rendering"
            return _Work(phase, row["bvid"], row["job_id"], row["revision"]), "", ""
        watched = latest_completed_video(
            getattr(self.runtime, "browsing_repository", None),
            account_id=ctx.account_id,
            character_id=ctx.character_id,
            as_of=ctx.now,
        )
        bvid = str((watched or {}).get("bvid") or "")
        if not re.fullmatch(r"BV[A-Za-z0-9]{10}", bvid):
            return None, "idle", "暂无新的公开观看素材"
        prior = self.store.one(
            """
            SELECT checkpoint FROM video_activity_progress
            WHERE account_id=? AND character_id=? AND character_version=?
              AND (bvid=? OR (occurrence<>'' AND occurrence=?))
        """,
            (*_scope(ctx), bvid, ctx.occurrence),
        )
        if prior:
            if prior["checkpoint"] == "failed":
                return None, "failed", "上次制片未通过，保留现有工程，等待新素材或手动处理"
            return None, "idle", "本次场次或该素材已处理"
        return _Work("planning", bvid, watched=watched), "", ""

    def _missing(self, phase: str) -> str:
        skill = self.skill
        if phase == "planning":
            if not callable(skill.planner_fn) and not skill.environment_status()["omni_llm"]["ready"]:
                return "视频策划服务未就绪"
        elif phase == "preparing":
            if not callable(skill.tts_fn) and not skill.environment_status()["omni_tts"]["ready"]:
                return "视频配音服务未就绪"
        elif not callable(skill.subprocess_runner):
            env = skill.environment_status()
            missing = [
                name for name in ("node", "remotion_studio", "ffmpeg", "ffprobe") if not env[name]["ready"]
            ]
            if missing:
                return "渲染环境未就绪 " + "、".join(missing)
        return ""

    def _proposal(self, ctx: ActivityContext) -> tuple[ActivityOffer, _Work | None]:
        manual = [key for key, exe in self.skill.render_executions.items() if not exe.scheduled]
        if manual:
            return ActivityOffer(
                available=True,
                active=True,
                manual=True,
                phase="manual_rendering",
                checkpoint=manual[0],
                resources=["attention", "render"],
            ), None
        if self._task and not self._task.done() and self._active:
            if _scope(ctx) != self._active_scope:
                return ActivityOffer(
                    available=False,
                    active=True,
                    demand=False,
                    phase="pausing",
                    reason="账号或角色已切换，等待释放",
                ), None
            return self._active, None
        if self.skill.active_job_ids or self.skill.active_publication_ids:
            return ActivityOffer(available=False, demand=False, reason="正在处理其他视频任务"), None
        if not self._matches(ctx):
            return ActivityOffer(available=False, demand=False, reason="制片账号或角色未就绪"), None
        work, phase, reason = self._next(ctx)
        if not work:
            return ActivityOffer(available=True, demand=False, phase=phase, reason=reason), None
        missing = self._missing(work.phase)
        rendering = work.phase == "rendering"
        return ActivityOffer(
            available=not missing,
            phase=work.phase,
            checkpoint=work.job_id,
            reason=missing,
            resources=["attention", "render"] if rendering else ["attention"],
            minimum_seconds=self.skill.render_minimum_seconds(self.skill.get_job(work.job_id))
            if rendering
            else 1,
        ), work

    def inspect(self, ctx: ActivityContext) -> ActivityOffer:
        return self._proposal(ctx)[0]

    async def advance(self, ctx: ActivityContext) -> None:
        if not ctx.allowed:
            return
        offer, work = self._proposal(ctx)
        if not work or not offer.available:
            return
        remaining = None if ctx.deadline is None else ctx.deadline - ctx.now
        if remaining is not None and remaining < offer.minimum_seconds:
            return
        self._active = offer.model_copy(update={"active": True})
        self._active_scope = _scope(ctx)
        registry = self.runtime.plugins.get_registry(self.meta.domain)
        self._task = asyncio.create_task(
            registry.arun_isolated(
                self.meta.id,
                self._run,
                ctx,
                work,
                timeout_seconds=None,
            ),
            name="video-activity-" + work.phase,
        )
        if wake := getattr(getattr(self.runtime, "agenda", None), "wake", None):
            self._task.add_done_callback(lambda _: wake())

    @staticmethod
    def _cancel(task: asyncio.Task) -> None:
        if not task.done() and not task.cancelling():
            task.cancel()

    async def _plan(self, work: _Work) -> dict[str, Any]:
        idea = remotion_planner.pitch_video_ideas(
            candidates=[work.watched],
            public_memories=[],
            character=self.skill._current_character(),
            max_ideas=1,
        )[0]
        if idea["channel"] != "video" or idea["source_refs"] != [work.bvid]:
            raise ValueError("视频选题未绑定观看来源")
        policy = self.skill.policy()
        return await self.skill.plan_video_script(
            {
                "topic": idea["topic"],
                "candidate_bvids": [work.bvid],
                "video_mode": idea["video_mode"],
                "duration_preset": idea["duration_preset"],
                "fps": policy.default_fps,
                "aspect_ratio": "9:16" if policy.default_height > policy.default_width else "16:9",
                "include_avatar": policy.default_include_avatar,
                "bgm_enabled": policy.default_bgm_enabled,
                "line_pause_seconds": policy.default_line_pause_seconds,
                "scene_pause_seconds": policy.default_scene_pause_seconds,
            },
            watched=work.watched,
        )

    async def _run(self, ctx: ActivityContext, work: _Work) -> None:
        # The owner may edit or switch cards between admission and the first event loop turn.
        if not self._matches(ctx) or self._next(ctx)[0] != work or self.skill.active_job_ids:
            return
        job_id = work.job_id
        try:
            if work.phase == "planning":
                result = await self._plan(work)
                job_id = result["job_id"]
                if result["planner_source"] == "fallback":
                    raise ValueError("策划已降级，保留脚本供人工处理")
            elif work.phase == "preparing":
                result = await self.skill.generate_remotion_project({"job_id": job_id})
            else:
                render = self.skill.enqueue_render({"job_id": job_id}, scheduled=True)
                self._checkpoint(ctx, work, "rendering", job_id)
                try:
                    result = await asyncio.shield(render.task)
                except asyncio.CancelledError:
                    await self.skill.pause_renders(include_manual=False)
                    current = self.skill.get_job(job_id)
                    if (
                        current
                        and current["status"] == "project_ready"
                        and current["updated_at"] == render.paused_revision
                    ):
                        self._checkpoint(ctx, work, "project_ready", job_id)
                    raise
            if not result["ok"]:
                raise ValueError("成片未通过质检")
            self._checkpoint(ctx, work, result["status"], job_id)
        except Exception:
            self._checkpoint(ctx, work, "failed", job_id)
            raise RuntimeError(f"视频制片阶段 {work.phase} 失败，已释放时段") from None

    async def _stop(self, *, include_manual: bool) -> None:
        if self._task and not self._task.done():
            self._cancel(self._task)
            await asyncio.gather(self._task, return_exceptions=True)
        await self.skill.pause_renders(include_manual=include_manual)

    async def pause(self, ctx: ActivityContext, reason: str) -> None:
        await self._stop(include_manual=reason == "resource")

    async def close(self) -> None:
        await self._stop(include_manual=True)
