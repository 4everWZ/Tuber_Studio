"""Bind immutable public media to editable video jobs."""

import re
import shutil
import time
from contextlib import contextmanager
from uuid import uuid4

from ...core.models import content_hash
from ...core.replay import ClipSpan
from ...core.store import dump
from ...core.validation import linked
from ...infra.media.creative_space import budget
from ...persona.memory.daily.models import contains_memory_credential
from . import remotion_assets as assets
from .remotion_assets import PublicSourceRef
from .remotion_review import file_digest


def original_only(plan):
    scenes = plan.get("scenes", [])
    return bool(scenes) and all(scene.get("original") for scene in scenes)


def affected_scenes(before, after):
    settings = (
        "fps",
        "width",
        "height",
        "include_avatar",
        "bgm_enabled",
        "line_pause_seconds",
        "scene_pause_seconds",
    )
    global_change = any(before.get(key) != after.get(key) for key in settings)
    previous = {scene["scene_id"]: (i, scene) for i, scene in enumerate(before["scenes"])}
    changed = []
    for index, scene in enumerate(after["scenes"]):
        key = scene["scene_id"]
        old = previous.pop(key, None)
        if global_change or old != (index, scene):
            changed.append(key)
    return changed + list(previous)


def _cut_events(clip, start, end):
    for event in clip["events"]:
        left, right = event["at_ms"], event.get("end_ms")
        if left >= end or (left < start and (right is None or right <= start)):
            continue
        result = {**event, "clip_at_ms": left, "at_ms": max(0, left - start)}
        if right is not None:
            result["end_ms"] = min(end, right) - start
        yield result


def _verified_tracks(root, source):
    """Only reuse narration measured by the original render's input check."""
    qc = source.get("qc_report") or {}
    manifest = source.get("manifest") or {}
    if not qc.get("passed") or qc.get("dry_run") or not manifest.get("voice_key"):
        return []
    project = assets.resolve_controlled_job_dir(root, source)
    audio = project / "public/audio"
    if (
        project.resolve() != (root / source["id"]).resolve()
        or linked(root)
        or linked(audio.parent)
        or linked(audio)
    ):
        raise ValueError("原工程音轨不能跨目录引用")
    tracks = []
    for cue in manifest["cues"]:
        if not (rel := cue.get("audio_file")):
            continue
        if not re.fullmatch(r"audio/[a-zA-Z0-9_-]+\.wav", rel) or rel != f"audio/{cue['line_id']}.wav":
            raise ValueError("原工程音轨路径无效")
        path = project / "public" / rel
        digest = (qc.get("asset_versions") or {}).get(rel)
        if not digest or linked(path) or not path.is_file() or path.stat().st_nlink != 1:
            raise ValueError("原工程配音缺失或未通过版本校验")
        tracks.append((path, digest, cue))
    return tracks


def _copy_tracks(tracks, target):
    folder = target / "public/audio"
    folder.mkdir(exist_ok=True, parents=True)
    cues = []
    for path, digest, cue in tracks:
        copy = folder / path.name
        shutil.copyfile(path, copy)
        if file_digest(copy) != digest:
            raise ValueError("原工程配音已变更，不能用于盲评")
        info = copy.stat()
        cues.append(
            {
                "line_id": cue["line_id"],
                "text": cue["text"],
                "audio_digest": digest,
                "audio_stamp": [info.st_size, info.st_mtime_ns],
            }
        )
    return cues


class OriginalMediaMixin:
    def _bind_originals(self, plan, *, automatic=False):
        clips, originals, texts = {}, {}, []
        for scene in plan.scenes:
            item = scene.original
            if not item:
                continue
            if item.clip_id not in clips:
                clips[item.clip_id] = self._video_hub().describe_clip(
                    self.runtime, item.clip_id, automatic=automatic
                )
            clip = clips[item.clip_id]
            if item.end_ms > clip["duration_ms"]:
                raise ValueError("原声出点超过独立高光时长")
            events = list(_cut_events(clip, item.start_ms, item.end_ms))
            for event in events:
                texts.extend([event["text"], event["speaker"], event["emotion"]])
            originals[scene.scene_id] = {
                **item.model_dump(),
                "asset_id": clip["asset_id"],
                "events": events,
                "recording_id": clip["recording_id"],
                "ranges": clip["ranges"] or [{"start_ms": clip["start_ms"], "end_ms": clip["end_ms"]}],
            }
        if not clips and not any(src.kind == "highlight" for src in plan.sources):
            return {}
        sources = [src for src in plan.sources if src.kind != "highlight"]
        for key, clip in clips.items():
            texts.append(clip["title"])
            sources.append(
                PublicSourceRef(source_id=f"highlight:{key}", kind="highlight", title=clip["title"])
            )
        if not sources or len(sources) > 12:
            raise ValueError("请为视频保留 1 至 12 个实际使用的公开来源")
        assets.assert_public_texts(
            texts,
            contains_credential_fn=contains_memory_credential,
            store=self.store,
            unified_memory=getattr(self.runtime, "unified_memory", None),
            character_id=self._current_character().get("id") or "",
        )
        plan.sources = sources
        return originals

    @contextmanager
    def _job_media_transaction(self, job_id, originals):
        """Acquire and release references in the same transaction as the job change."""
        space = getattr(self.runtime, "creative_space", None)
        if space is None:
            if originals:
                raise ValueError("创作空间不可用")
            with self.store.db:
                yield self.store.db
            return
        ref = "video:" + job_id
        with space.transaction() as db:
            db.execute("DELETE FROM creative_references WHERE reference=?", (ref,))
            for asset_id in {o["asset_id"] for o in originals.values()}:
                space.reference(asset_id, ref)
            yield db

    def plan_from_highlight(self, clip_id, title="", ranges=None, *, automatic=False):
        clip = self._video_hub().describe_clip(self.runtime, clip_id, automatic=automatic)
        spans = [ClipSpan.model_validate(span) for span in ranges or []] or [
            ClipSpan(start_ms=0, end_ms=clip["duration_ms"])
        ]
        heading = title.strip() or clip["title"][:80]
        policy = self.policy()
        plan = {
            "title": heading,
            "summary": clip["title"],
            "tags": ["直播高光"],
            "fps": policy.default_fps,
            "width": policy.default_width,
            "height": policy.default_height,
            "line_pause_seconds": policy.default_line_pause_seconds,
            "scene_pause_seconds": policy.default_scene_pause_seconds,
            "include_avatar": False,
            "bgm_enabled": False,
            "scenes": [
                {
                    "scene_id": f"cut_{i}",
                    "template": clip["template"],
                    "heading": heading,
                    "lines": [],
                    "transition": "cut",
                    "original": {"clip_id": clip_id, **span.model_dump()},
                }
                for i, span in enumerate(spans, 1)
            ],
            "sources": [{"kind": "highlight", "source_id": f"highlight:{clip_id}"}],
        }
        return self._save_new_draft(plan, "highlight", automatic=automatic)

    def fork_plan(self, job, edited_plan):
        source = self.get_job(job["id"])
        if (
            not source
            or source["character_id"] != self._current_character().get("id")
            or source["character_version"] != int(self._current_character().get("version") or 1)
            or (source["account_id"] and source["account_id"] != self._account_id())
        ):
            raise ValueError("只能复制当前账号和角色的视频工程")
        self.verify_topic_source(source)
        return self._save_new_draft(edited_plan, "fork", source)

    def _save_new_draft(self, raw, kind, source=None, *, automatic=False):
        plan = self._validate_plan(raw)
        originals = self._bind_originals(plan, automatic=automatic)
        char, job_id = self._current_character(), f"rem_{uuid4().hex[:16]}"
        uploads = self.list_job_uploads(source) if source else []
        tracks = _verified_tracks(self.renders_root, source) if source else []
        required = {
            item
            for scene in plan.scenes
            for item in (scene.visual_props.uploaded_video_file, scene.visual_props.uploaded_image_file)
            if item
        }
        if not required.issubset({u["rel_path"] for u in uploads}):
            raise ValueError("复制所需的媒体已失效")
        project_dir = None
        digest, now = content_hash(plan.model_dump(mode="json")), time.time()
        try:
            if uploads or tracks:
                self.renders_root.mkdir(parents=True, exist_ok=True)
                if linked(self.renders_root):
                    raise ValueError("渲染目录不可重定向")
                target = self.renders_root / job_id
                target.mkdir()
                project_dir = target
                (target / "public/uploads").mkdir(parents=True)
                size = sum(u["size_bytes"] for u in uploads) + sum(
                    path.stat().st_size for path, _, _ in tracks
                )
                with budget(self.runtime, size, purpose="video:fork"):
                    if tracks:
                        bindings = {
                            "voice_key": source["manifest"]["voice_key"],
                            "narration_speed": source["manifest"].get("narration_speed", 1.0),
                            "cues": _copy_tracks(tracks, target),
                        }
                    for item in uploads:
                        src, _ = self.resolve_job_upload(source["id"], item["filename"])
                        shutil.copyfile(src, target / "public" / item["rel_path"])
            with self._job_media_transaction(job_id, originals) as db:
                db.execute(
                    "INSERT INTO remotion_video_jobs(id,account_id,character_id,character_version,status,"
                    "publish_mode,title,content_hash,plan_json,project_dir,planner_source,created_at,updated_at)"
                    " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        job_id,
                        self._account_id(),
                        char["id"],
                        int(char.get("version") or 1),
                        "script_planned",
                        self.policy().publish_mode if automatic else "preview_review",
                        plan.title,
                        digest,
                        plan.model_dump_json(),
                        str(project_dir or ""),
                        kind,
                        now,
                        now,
                    ),
                )
                if source:
                    db.execute(
                        "INSERT INTO remotion_scene_sources SELECT ?,filename,version,digest "
                        "FROM remotion_scene_sources WHERE job_id=?", (job_id, source["id"]),
                    )
                    db.execute(
                        "INSERT INTO remotion_source_audits SELECT ?,audit FROM remotion_source_audits WHERE job_id=?",
                        (job_id, source["id"]),
                    )
                if tracks:
                    db.execute("INSERT INTO remotion_fork_audio VALUES(?,?)", (job_id, dump(bindings)))
        except BaseException:
            if project_dir and not linked(project_dir):
                shutil.rmtree(project_dir, ignore_errors=True)
            raise
        return {
            "ok": True,
            "job_id": job_id,
            "status": "script_planned",
            "content_hash": digest,
            "planner_source": kind,
            "plan": plan.model_dump(mode="json"),
        }
