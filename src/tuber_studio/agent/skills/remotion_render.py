"""Shared render admission, interruption and media verification for all callers."""

from __future__ import annotations

import asyncio
import json
import math
import os
import shutil
import signal
import subprocess
from collections.abc import Sequence
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal
from uuid import uuid4

from pydantic import Field

from ...core.models import StrictModel
from ...core.store import dump
from ...core.validation import linked
from . import remotion_assets as _ra
from . import remotion_audio_qc as _raqc
from .remotion_inputs import inspect_render_inputs
from .remotion_review import cut_version, file_digest


class RenderRemotionVideoArgs(StrictModel):
    job_id: str = Field(min_length=1, max_length=80, description="已生成 Remotion 工程的任务 ID。")
    composition_id: str = Field(
        default="AquaVideo", pattern=r"^[A-Za-z][A-Za-z0-9_-]{0,40}$", description="Remotion 合成组件 ID。"
    )
    concurrency: int = Field(default=4, ge=1, le=4, description="Remotion 渲染并发线程数。")
    preset: Literal["final", "preview_720p"] = Field(
        default="final", description="渲染分辨率预设：final（1080p 成片）或 preview_720p（720p 快速预览）。"
    )
    transparent: bool = Field(
        default=False, description="是否保留透明通道；默认不透明合成启用 JPEG 加速编码。"
    )
    dry_run: bool = Field(default=False, description="跳过真实 npx/ffmpeg 子进程，输出干跑校验结果。")


class RenderDeferred(ValueError):
    """A live reservation is temporary. The prepared project remains reusable."""


@dataclass
class RenderExecution:
    task: asyncio.Task
    scheduled: bool
    paused: bool = False
    paused_revision: float | None = None
    space_token: str | None = None


async def _terminate_tree(proc: asyncio.subprocess.Process) -> None:
    # Remotion starts Chromium and FFmpeg. Stopping just the Node parent leaks their resources.
    if os.name == "nt":
        if proc.returncode is None:
            with suppress(OSError):
                killer = await asyncio.create_subprocess_exec(
                    "taskkill.exe",
                    "/PID",
                    str(proc.pid),
                    "/T",
                    "/F",
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,
                    creationflags=subprocess.CREATE_NO_WINDOW,
                )
                await killer.wait()
    else:
        with suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)
    if proc.returncode is None:
        with suppress(ProcessLookupError):
            proc.kill()
    await proc.communicate()


class VideoRenderMixin:
    def render_minimum_seconds(self, job: dict) -> int:
        """Reserve at least one real-time playback plus encoder startup, capped by timeout."""
        duration = (job.get("manifest") or {}).get("total_duration_seconds") or 0
        return min(math.ceil(self.policy().render_timeout_seconds), 30 + math.ceil(float(duration)))

    def check_render_slot(self, job: dict) -> None:
        agenda = getattr(self.runtime, "agenda", None)
        if agenda and (reason := agenda.block_reason("video", self.render_minimum_seconds(job))):
            raise RenderDeferred(reason)

    def enqueue_render(
        self,
        arguments: RenderRemotionVideoArgs | dict[str, Any],
        *,
        scheduled: bool = False,
    ) -> RenderExecution:
        """Reserve synchronously so dashboard, agent tools and agenda see the same active job."""
        args = (
            arguments
            if isinstance(arguments, RenderRemotionVideoArgs)
            else RenderRemotionVideoArgs.model_validate(arguments)
        )
        job = self.get_job(args.job_id)
        if job is None or not job.get("project_dir") or not job.get("manifest"):
            raise ValueError("找不到已完成工程准备的视频任务")
        self.require_project_available(job)
        if job.get("status") == "script_planned":
            raise ValueError("脚本已变更，请先更新配音与工程")
        self.verify_topic_source(job)
        self.verify_original_media(job["plan"])
        project_dir = Path(job["project_dir"])
        if not project_dir.resolve().is_relative_to(self.renders_root.resolve()) or linked(project_dir):
            raise ValueError("视频工程目录不在受控范围内")
        if not (props_path := project_dir / "props.json").is_file() or linked(props_path):
            raise ValueError("视频工程缺少 props.json")
        if not scheduled:
            self.check_render_slot(job)
        space = getattr(self.runtime, "creative_space", None)
        token = None
        if space:
            # At normalization both the encoded file and a second copy coexist.
            # The project and an earlier output are already in the inventory.
            seconds = max(1, math.ceil(float(job["manifest"].get("total_duration_seconds") or 1)))
            encoded = min(_raqc.MAX_RENDERED_VIDEO_BYTES, seconds * 2 * 1024**2)
            token = space.reserve(encoded * 2 + 16 * 1024**2, purpose="video:render")
        try:
            self._update_job(args.job_id, status="rendering", qc_json=None, error=None)
            self.active_job_ids.add(args.job_id)
            task = asyncio.create_task(self._render(job, args, project_dir, props_path, scheduled))
        except BaseException:
            if token:
                space.release(token)
            self.active_job_ids.discard(args.job_id)
            raise
        execution = RenderExecution(task, scheduled, space_token=token)
        self.render_executions[args.job_id] = execution
        task.add_done_callback(lambda done: self._release_render(args.job_id, execution))
        return execution

    def _release_render(self, job_id: str, execution: RenderExecution) -> None:
        # A task cancelled before its first await never runs its own finally block.
        if execution.space_token:
            self.runtime.creative_space.release(execution.space_token)
        self.render_executions.pop(job_id, None)
        self.active_job_ids.discard(job_id)
        task = execution.task
        error = None if task.cancelled() else task.exception()
        if not task.cancelled() and not error:
            return
        current = self.get_job(job_id)
        if not current or current["status"] != "rendering":
            return
        if execution.paused or isinstance(error, RenderDeferred):
            self._update_job(
                job_id,
                status="project_ready",
                output_path="",
                cover_path="",
                qc_json=None,
                error="已暂停渲染，保留配音和工程，可重新渲染",
            )
            execution.paused_revision = self.get_job(job_id)["updated_at"]
        else:
            detail = _ra._sanitize_diagnostic(str(error)) or "渲染失败"
            self._update_job(
                job_id, status="render_failed", error="渲染已取消" if task.cancelled() else detail
            )

    async def pause_renders(self, *, include_manual: bool) -> None:
        pending = []
        for execution in self.render_executions.values():
            if (include_manual or execution.scheduled) and not execution.task.done():
                if not execution.paused:
                    execution.paused = True
                    execution.task.cancel()
                pending.append(execution.task)
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)

    async def render_remotion_video(
        self, arguments: RenderRemotionVideoArgs | dict[str, Any]
    ) -> dict[str, Any]:
        args = (
            arguments
            if isinstance(arguments, RenderRemotionVideoArgs)
            else RenderRemotionVideoArgs.model_validate(arguments)
        )
        execution = None
        try:
            execution = self.enqueue_render(args)
            return await execution.task
        except RenderDeferred as exc:
            reason = str(exc)
        except asyncio.CancelledError:
            if not execution or not execution.paused:
                raise
            reason = "已暂停渲染，可手动续渲"
        job = self.get_job(args.job_id) or {}
        return {
            "ok": False,
            "job_id": args.job_id,
            "status": job.get("status"),
            "paused": True,
            "error": reason,
            "revision": execution.paused_revision if execution else job.get("updated_at"),
        }

    async def _run_exec(self, cmd: list[str], *, cwd: Path, timeout: float) -> tuple[int, str, str]:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=str(cwd),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=os.name != "nt",
        )
        try:
            stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        except BaseException:
            await _terminate_tree(proc)
            raise
        return (
            proc.returncode if proc.returncode is not None else -1,
            stdout_b.decode("utf-8", errors="replace"),
            stderr_b.decode("utf-8", errors="replace"),
        )

    async def _postprocess_render(
        self,
        output_path: Path,
        project_dir: Path,
        *,
        expected_duration: float,
        scenes: Sequence[dict[str, Any]] = (),
        fps: int = 30,
    ) -> tuple[bool, Path | None, Path | None, list[dict[str, Any]]]:
        if not (ffmpeg := shutil.which("ffmpeg")) or not output_path.is_file():
            return False, None, None, []
        loudnorm_applied, norm_tmp = False, project_dir / "output.loudnorm.mp4"
        try:
            code, _, _ = await self._run_exec(
                [
                    ffmpeg,
                    "-y",
                    "-hide_banner",
                    "-i",
                    str(output_path),
                    "-c:v",
                    "copy",
                    "-af",
                    "loudnorm=I=-16:TP=-1.5:LRA=11",
                    "-c:a",
                    "aac",
                    "-b:a",
                    "192k",
                    "-movflags",
                    "+faststart",
                    str(norm_tmp),
                ],
                cwd=project_dir,
                timeout=120.0,
            )
            if code == 0 and norm_tmp.is_file() and norm_tmp.stat().st_size > 0:
                norm_tmp.replace(output_path)
                loudnorm_applied = True
        finally:
            norm_tmp.unlink(missing_ok=True)
        cover_path = project_dir / "cover.png"
        ccode, _, _ = await self._run_exec(
            [
                ffmpeg,
                "-y",
                "-hide_banner",
                "-ss",
                f"{min(1.0, max(0.0, expected_duration * 0.35)):.2f}",
                "-i",
                str(output_path),
                "-frames:v",
                "1",
                str(cover_path),
            ],
            cwd=project_dir,
            timeout=30.0,
        )
        sheet_path, scene_frames = await _raqc.extract_scene_contact_sheet(
            output_path, scenes, fps=fps, project_dir=project_dir, run_exec=self._run_exec, ffmpeg_bin=ffmpeg
        )
        return (
            loudnorm_applied,
            (cover_path if ccode == 0 and cover_path.is_file() else None),
            sheet_path,
            scene_frames,
        )

    async def _render(
        self,
        job: dict,
        args: RenderRemotionVideoArgs,
        project_dir: Path,
        props_path: Path,
        scheduled: bool,
    ) -> dict[str, Any]:
        is_preview = args.preset == "preview_720p"
        finished_path = project_dir / ("output.preview_720p.mp4" if is_preview else "output.mp4")
        output_path = finished_path.with_suffix(".partial.mp4")
        try:
            return await self._encode(
                job, args, project_dir, props_path, scheduled, output_path, finished_path
            )
        finally:
            output_path.unlink(missing_ok=True)

    async def _encode(
        self,
        job: dict,
        args: RenderRemotionVideoArgs,
        project_dir: Path,
        props_path: Path,
        scheduled: bool,
        output_path: Path,
        finished_path: Path,
    ) -> dict[str, Any]:
        is_preview = args.preset == "preview_720p"
        props_data = json.loads(props_path.read_text(encoding="utf-8"))
        manifest = job["manifest"]
        report = await asyncio.to_thread(inspect_render_inputs, project_dir, manifest, props_data)
        report |= {
            "render_version": uuid4().hex, "project_hash": job.get("project_hash"),
            "composition_id": args.composition_id, "preset": args.preset, "dry_run": args.dry_run,
            "generated": False, "passed": False,
        }
        if report["issues"]:
            return self._failed_qc(args.job_id, report)
        base_w, base_h = int(props_data.get("width") or 1920), int(props_data.get("height") or 1080)
        prev_w, prev_h = (720, 1280) if base_h > base_w else (1280, 720)
        effective_props_path = props_path
        if is_preview:
            props_data["width"], props_data["height"] = prev_w, prev_h
            effective_props_path = project_dir / "props.preview_720p.json"
            _ra._write_json(effective_props_path, props_data)
        policy, public_dir = self.policy(), project_dir / "public"
        cmd = [
            "npx",
            "remotion",
            "render",
            args.composition_id,
            str(output_path),
            f"--props={effective_props_path}",
            f"--concurrency={min(args.concurrency, policy.max_render_concurrency)}",
        ]
        if not args.transparent:
            cmd.extend(["--image-format=jpeg", "--jpeg-quality=88"])
        async with self._get_semaphore():
            if not scheduled:
                self.check_render_slot(job)
            if callable(self.subprocess_runner):
                code, _out, stderr = await self.subprocess_runner(
                    cmd, project_dir, policy.render_timeout_seconds
                )
            elif args.dry_run:
                output_path.write_bytes(b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom")
                code, stderr = 0, ""
            else:
                studio = (self.studio_dir if self._shared_studio_installed() else project_dir).resolve()
                cli = studio / "node_modules/@remotion/cli/remotion-cli.js"
                if not (node_bin := shutil.which("node")) or not cli.is_file():
                    error = "渲染工程缺少本地 Node.js 或 Remotion CLI"
                    self._update_job(args.job_id, status="render_failed", error=error)
                    raise ValueError(error)
                real_cmd = [
                    node_bin,
                    str(cli),
                    "render",
                    str(studio / "src/index.ts"),
                    *cmd[3:],
                    *([f"--public-dir={public_dir}"] if public_dir.is_dir() else []),
                ]
                if browser_path := _ra._detect_browser_executable()[0]:
                    real_cmd.append(f"--browser-executable={browser_path}")
                code, _out, stderr = await self._run_exec(
                    real_cmd, cwd=studio, timeout=policy.render_timeout_seconds
                )
            if code != 0:
                err_msg = _ra._sanitize_diagnostic(stderr) or "Remotion 渲染失败"
                self._update_job(args.job_id, status="render_failed", error=err_msg)
                raise ValueError(f"Remotion 渲染失败: {err_msg[:200]}")
        expected = float(manifest.get("total_duration_seconds") or 0.0)
        scenes_meta = manifest.get("scenes") or (job.get("plan") or {}).get("scenes") or ()
        if not args.dry_run and not callable(self.subprocess_runner):
            loudnorm_applied, cover_path, sheet_path, scene_frames = await self._postprocess_render(
                output_path,
                project_dir,
                expected_duration=expected,
                scenes=scenes_meta,
                fps=int(manifest.get("fps") or 30),
            )
        else:
            loudnorm_applied, cover_path, sheet_path, scene_frames = False, None, None, []
        try:
            probe = await _raqc.probe_rendered_video(
                output_path,
                expected_duration=expected,
                dry_run=args.dry_run,
                ffprobe_runner=self.ffprobe_runner,
                run_exec=self._run_exec,
                width=prev_w if is_preview else base_w,
                height=prev_h if is_preview else base_h,
            )
            qc_report = report | _raqc.validate_qc_probe(
                probe, output_path, expected, expected_frames=manifest["total_frames"],
            )
        except (OSError, ValueError, TimeoutError) as error:
            # The encoder completed. Keep this cut available for diagnosis if the probe failed.
            detail = _ra._sanitize_diagnostic(str(error)) or "质检未完成"
            qc_report = report | {
                "issues": [detail], "size_bytes": output_path.stat().st_size if output_path.is_file() else 0,
            }
        qc_report |= {
            "generated": not args.dry_run and qc_report["size_bytes"] > 0,
            "cover_hash": file_digest(cover_path) if cover_path else None,
            "loudnorm_applied": loudnorm_applied,
            "cover_generated": cover_path is not None,
            "contact_sheet_generated": sheet_path is not None,
            "scene_frames": len(scene_frames),
        }
        self.verify_topic_source(job)
        self.verify_original_media(job["plan"])
        file_sha256 = ""
        if output_path.is_file():
            file_sha256 = await asyncio.to_thread(file_digest, output_path)
            output_path.replace(finished_path)
            output_path = finished_path
        if not qc_report["passed"]:
            return self._failed_qc(args.job_id, qc_report, output_path, cover_path, file_sha256)
        next_status = (
            "ready_for_review" if scheduled or policy.publish_mode == "preview_review" else "rendered"
        )
        self._update_job(
            args.job_id,
            status=next_status,
            qc_json=dump(qc_report),
            output_path=str(output_path),
            cover_path=str(cover_path or ""),
            content_hash=file_sha256,
            error=None,
        )
        self._touch_video_cache(project_dir, lease_seconds=1800, enforce=True)
        return {
            "ok": True,
            "job_id": args.job_id,
            "status": next_status,
            "output_path": str(output_path),
            "cover_path": str(cover_path or ""),
            "content_hash": file_sha256,
            "version": cut_version(self.get_job(args.job_id)),
            "qc_report": qc_report,
        }

    def _failed_qc(self, job_id, report, output=None, cover=None, digest=""):
        error = "；".join(report["issues"])
        self._update_job(
            job_id, status="qc_failed", qc_json=dump(report), content_hash=digest,
            output_path=str(output or ""), cover_path=str(cover or ""), error=error,
        )
        return {
            "ok": False, "job_id": job_id, "status": "qc_failed", "qc_report": report, "error": error,
            "output_path": str(output or ""), "cover_path": str(cover or ""),
        }
