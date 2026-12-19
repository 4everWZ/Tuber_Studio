"""Version-bound owner review. A successful encode is independent of this decision."""

from __future__ import annotations

import hashlib
import time
from typing import Literal

from pydantic import Field, model_validator

from ...core.models import StrictModel, content_hash

REVIEWABLE_STATUSES = frozenset({"rendered", "ready_for_review", "publish_failed"})


class VideoCutReviewArgs(StrictModel):
    expected_content_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    version: str = Field(pattern=r"^[0-9a-f]{64}$")
    decision: Literal["approved", "returned"]
    narrative: bool = Field(strict=True)
    visuals: bool = Field(strict=True)
    audio: bool = Field(strict=True)
    note: str = Field(default="", max_length=2000)

    @model_validator(mode="after")
    def check_approval(self):
        if self.decision == "approved" and not (self.narrative and self.visuals and self.audio):
            raise ValueError("通过审核前请确认叙事、画面和声音三项均已复看通过")
        if self.decision == "returned" and not self.note.strip():
            raise ValueError("请记录退回原因")
        return self


def file_digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def cut_version(job):
    """Include the submitted metadata, even if a metadata edit reuses the encode."""
    qc = job.get("qc_report") or {}
    return content_hash({
        "job_id": job["id"], "plan": job.get("plan"), "project": job.get("project_hash"),
        "render": qc.get("render_version"), "video": job.get("content_hash"), "cover": qc.get("cover_hash"),
    })


class VideoReviewMixin:
    def _install_review_storage(self):
        self.store.db.execute(
            """CREATE TABLE IF NOT EXISTS remotion_cut_reviews(
                id INTEGER PRIMARY KEY, job_id TEXT NOT NULL REFERENCES remotion_video_jobs(id) ON DELETE CASCADE,
                version TEXT NOT NULL, content_hash TEXT NOT NULL, decision TEXT NOT NULL, note TEXT NOT NULL,
                narrative INTEGER NOT NULL, visuals INTEGER NOT NULL, audio INTEGER NOT NULL, reviewed_at REAL NOT NULL
            )"""
        )
        self.store.db.execute(
            "CREATE INDEX IF NOT EXISTS idx_remotion_cut_reviews_job ON remotion_cut_reviews(job_id,id DESC)"
        )

    def review_state(self, job, *, check_sources=True):
        version = cut_version(job)
        history = self.store.all(
            "SELECT version,content_hash,decision,note,narrative,visuals,audio,reviewed_at "
            "FROM remotion_cut_reviews WHERE job_id=? ORDER BY id DESC", (job["id"],),
        )
        for entry in history:
            for key in ("narrative", "visuals", "audio"):
                entry[key] = bool(entry[key])
        latest = history[0] if history else None
        qc = job.get("qc_report") or {}
        ready = bool(qc.get("passed") and not qc.get("dry_run") and job.get("output_path"))
        status = "pending" if ready else "unavailable"
        if latest:
            status = latest["decision"] if ready and latest["version"] == version else "stale"
        can_review = (ready and job["status"] in REVIEWABLE_STATUSES and not job.get("receipt")
                      and job["id"] not in self.active_job_ids and job["id"] not in self.active_publication_ids)
        source_error = None
        if (can_review and (evolution := getattr(self.runtime, "video_evolution", None))
                and hasattr(evolution, "matches") and not evolution.matches(job)):
            can_review = False
        if check_sources and ready and job["status"] in REVIEWABLE_STATUSES and not job.get("receipt"):
            try:
                self.verify_project_sources(job)
            except ValueError as exc:
                source_error = str(exc)
        return {
            "status": status, "version": version, "content_hash": job.get("content_hash"),
            "history": history, "latest": latest, "can_review": can_review,
            "source_error": source_error, "deliverable": status == "approved" and not source_error,
        }

    def cut_files(self, job):
        try:
            video = self.resolve_job_media(job["id"], "video")[0]
            cover = self.resolve_job_media(job["id"], "cover")[0] if job.get("cover_path") else None
            return video, cover
        except OSError as error:
            raise ValueError("已审核成片或封面已不在工作区，请重新渲染") from error

    @staticmethod
    def verify_cut_files(job, video, cover):
        """Check the bytes the owner reviewed, not just the paths from the job."""
        try:
            if file_digest(video) != job["content_hash"]:
                raise ValueError("成片与质检时的文件不同，请重新渲染并检查成片")
            cover_hash = (job.get("qc_report") or {}).get("cover_hash")
            if cover_hash and (not cover or file_digest(cover) != cover_hash):
                raise ValueError("封面与质检版本不同，请重新渲染并检查成片")
        except OSError as error:
            raise ValueError("已审核成片或封面已不在工作区，请重新渲染") from error

    def review_cut(self, job_id, body):
        args = body if isinstance(body, VideoCutReviewArgs) else VideoCutReviewArgs.model_validate(body)
        if not (job := self.get_job(job_id)):
            raise ValueError("找不到指定视频任务")
        state = self.review_state(job)
        if args.version != state["version"] or args.expected_content_hash != state["content_hash"]:
            raise ValueError("成片版本已变更，请重新查看成片")
        if not state["can_review"]:
            raise ValueError("当前成片不能审核，请先完成真实渲染和质检或核对投稿状态")
        if args.decision == "approved":
            if state["source_error"]:
                raise ValueError(state["source_error"])
            self.verify_cut_files(job, *self.cut_files(job))
            self.verify_project_sources(job)
        now = time.time()
        with self.store.db as db:
            updated = db.execute(
                "UPDATE remotion_video_jobs SET updated_at=? WHERE id=? AND status=? AND updated_at=? "
                "AND content_hash=? AND receipt_json IS NULL",
                (now, job_id, job["status"], job["updated_at"], args.expected_content_hash),
            )
            if not updated.rowcount:
                raise ValueError("成片或审核状态已变化，请重新核对")
            db.execute(
                "INSERT INTO remotion_cut_reviews(job_id,version,content_hash,decision,note,narrative,visuals,audio,"
                "reviewed_at) VALUES(?,?,?,?,?,?,?,?,?)",
                (job_id, args.version, args.expected_content_hash, args.decision, args.note.strip(),
                 args.narrative, args.visuals, args.audio, now),
            )
        return self.review_state(self.get_job(job_id))
