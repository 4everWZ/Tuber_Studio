"""Build the shared Remotion timeline, track files and project manifest."""

import hashlib
import json
import math
import time

from ...core.models import content_hash
from ...core.store import dump
from ...core.validation import linked
from . import remotion_assets as _ra
from . import remotion_audio_qc as _raqc
from . import remotion_pcm as pcm_tools
from .remotion_assets import DEFAULT_OUTRO_HOLD_SECONDS
from .remotion_sources import check_visual_bindings, visual_bindings


def _stamp(path):
    stat = path.stat()
    return [stat.st_size, stat.st_mtime_ns]


def _voice_key(skill, args, char):
    profile = args.reference_voice_id or char.get("voice_profile")
    key = [args.tts_mode, profile, char.get("id"), char.get("version")]
    # Keep the original identity of legacy, unmodified 1x tracks.
    if args.narration_speed != 1.0:
        key.extend(["tempo", args.narration_speed])
    settings = getattr(skill.runtime, "settings", None)
    if callable(skill.tts_fn):
        key.append("callback")
    elif args.tts_mode != "dry_run" and hasattr(settings, "voice"):
        voice = settings.voice(profile or "whale_reference")
        key.append(voice)
        if voice.get("reference_asset") and hasattr(settings, "voice_reference_path"):
            key.append(_stamp(settings.voice_reference_path(voice)))
    return content_hash(key)


def _speech_cues(scene_id, original, first, length, fps):
    """Use the public playback interval when present, retaining legacy start-only events."""
    spoken = {}
    for event in original["events"]:
        if event["kind"] == "speech" and event["text"].strip():
            frame = min(length - 1, round(event["at_ms"] * fps / 1000))
            spoken.setdefault(first + frame, []).append(event)
    frames = sorted(spoken)
    for i, start in enumerate(frames):
        text = " ".join(item["text"].strip() for item in spoken[start])
        boundary = frames[i + 1] if i + 1 < len(frames) else first + length
        last_ms = max((item.get("end_ms") or 0 for item in spoken[start]), default=0)
        if last_ms:
            end = min(boundary, max(start + 1, first + round(last_ms * fps / 1000)))
        else:
            end = min(boundary, start + max(fps, math.ceil(len(text) * fps / 6)))
        yield {
            "line_id": f"{scene_id}:speech:{i}",
            "scene_id": scene_id,
            "text": text,
            "start_frame": start,
            "duration_frames": end - start,
            "start_seconds": round(start / fps, 4),
            "end_seconds": round(end / fps, 4),
            "timing_source": "playback" if last_ms else "playback_start",
        }


def _write_subtitles(cues, fps, srt_path, vtt_path):
    srt, vtt = [], ["WEBVTT\n"]
    for index, cue in enumerate(cues, 1):
        start = cue["start_frame"] / fps
        end = (cue["start_frame"] + cue["duration_frames"]) / fps
        text = cue["text"]
        srt.append(
            f"{index}\n{_ra._format_srt_timestamp(start)} --> {_ra._format_srt_timestamp(end)}\n{text}\n"
        )
        vtt.append(f"{_ra._format_vtt_timestamp(start)} --> {_ra._format_vtt_timestamp(end)}\n{text}\n")
    srt_path.write_text("\n".join(srt), encoding="utf-8")
    vtt_path.write_text("\n".join(vtt), encoding="utf-8")


def _template_versions(hub, plan):
    result = {}
    for name in dict.fromkeys(scene.template for scene in plan.scenes):
        if plugin := hub.resolve_template(name):
            result[name] = {"plugin_id": plugin.meta.id, "version": plugin.meta.version}
    return result


class VideoProjectMixin:
    async def _line_audio(self, path, line, args, previous):
        if linked(path):
            raise ValueError("配音文件不可重定向")
        if (
            previous
            and previous.get("text") == line.text
            and path.is_file()
            and previous.get("audio_stamp") == _stamp(path)
        ):
            data = path.read_bytes()
            if previous.get("audio_digest") and hashlib.sha256(data).hexdigest() != previous["audio_digest"]:
                raise ValueError("盲评副本音轨已变化")
            return data, True
        wav = await self._synthesize_line_wav(
            line.text, tts_mode=args.tts_mode, voice_id=args.reference_voice_id
        )
        return await pcm_tools.narration_tempo(wav, args.narration_speed), False

    async def _prepare_project(
        self, args, char, char_id, effective_char_id, job, job_id, project_dir, plan, hub, catalog, originals
    ):
        account_id = self._account_id()
        plan, _ = self._attach_watched_keyframes(job_id, project_dir, plan)
        self.active_job_ids.add(job_id)
        try:
            plan, _ = await hub.resolve_media_slots(
                job_id=job_id,
                project_dir=project_dir,
                plan=plan,
                runtime=self.runtime,
                store=self.store,
                character=char,
            )
            self._validate_plan(plan)
            self._check_memory(job_id, plan)
            public_dir, audio_dir = project_dir / "public", project_dir / "public/audio"
            if linked(public_dir) or linked(audio_dir):
                raise ValueError("工程媒体目录不可重定向")
            audio_dir.mkdir(parents=True, exist_ok=True)
            previous = (job or {}).get("manifest") or {}
            if not previous and job and job["planner_source"] == "fork":
                row = self.store.one("SELECT bindings FROM remotion_fork_audio WHERE job_id=?", (job_id,))
                if row:
                    previous = json.loads(row["bindings"])
            if args.narration_speed is None:
                speed = self.policy().default_narration_speed
                if job and job["planner_source"] == "fork" and previous.get("voice_key"):
                    speed = previous.get("narration_speed", 1.0)
                args = args.model_copy(update={"narration_speed": speed})
            voice_key = _voice_key(self, args, char) if any(s.lines for s in plan.scenes) else None
            cached_lines = {
                c["line_id"]: c for c in previous.get("cues", []) if previous.get("voice_key") == voice_key
            }
            reused_lines, used_lines = [], set()
            source_bindings = originals
            if originals:
                originals = await hub.stage_originals(
                    runtime=self.runtime, originals=originals, previous=previous, project_dir=project_dir
                )
            wav_spec = pcm_tools.ORIGINAL_SPEC if originals else None
            pcm_chunks, cues, scene_props, avatar_cues = [], [], [], []
            cursor_seconds, cursor_frame = 0.0, 0
            line_gap_frames = max(0, int(round(plan.line_pause_seconds * plan.fps)))
            scene_gap_frames = max(0, int(round(plan.scene_pause_seconds * plan.fps)))
            lead_in_target = (
                max(0, int(round(min(0.25, plan.scene_pause_seconds * 0.35) * plan.fps)))
                if scene_gap_frames > 0
                else 0
            )
            outro_frames = max(
                0,
                int(
                    round(
                        min(
                            DEFAULT_OUTRO_HOLD_SECONDS, max(plan.line_pause_seconds, plan.scene_pause_seconds)
                        )
                        * plan.fps
                    )
                ),
            )
            catalog_ids, used_meme_ids, resolved_scene_memes = {m["id"] for m in catalog}, set(), []
            num_scenes = len(plan.scenes)
            uploaded_clips = [
                u["rel_path"]
                for u in _ra.list_job_upload_entries(project_dir, job_id)
                if u.get("kind") == "video"
            ]
            pending_clip = (
                uploaded_clips[0]
                if (uploaded_clips and not any(s.visual_props.uploaded_video_file for s in plan.scenes))
                else None
            )
            clip_target_idx = (
                next(
                    (
                        i
                        for i, s in enumerate(plan.scenes, start=1)
                        if not s.original and hub.template_supports(s.template, "uploaded_video")
                    ),
                    2 if num_scenes > 2 else 1,
                )
                if pending_clip
                else None
            )
            for s_idx, scene in enumerate(plan.scenes, start=1):
                scene_start_frame, scene_frames = cursor_frame, 0
                if scene.original:
                    original = originals[scene.scene_id]
                    scene_frames = round((original["end_ms"] - original["start_ms"]) * plan.fps / 1000)
                    pcm = await pcm_tools.stereo_pcm(path=public_dir / original["video_file"])
                    size = scene_frames * 48000 // plan.fps * 4
                    if abs(len(pcm) - size) > 48000 * 4 * 0.2:
                        raise ValueError("原声轨道与分镜时长偏差过大")
                    pcm_chunks.append(
                        pcm_tools._pad_pcm_to_frames(wav_spec, pcm[:size], scene_frames, plan.fps)
                    )
                    scene_props.append(
                        {
                            "scene_id": scene.scene_id,
                            "template": scene.template,
                            "heading": scene.heading,
                            "start_frame": scene_start_frame,
                            "duration_frames": scene_frames,
                            "visual_props": {},
                            "original": original,
                            "transition": "cut",
                            "avatar_layout": "hidden",
                        }
                    )
                    cues.extend(
                        _speech_cues(scene.scene_id, original, scene_start_frame, scene_frames, plan.fps)
                    )
                    cursor_frame += scene_frames
                    cursor_seconds = cursor_frame / plan.fps
                    continue
                if s_idx > 1 and lead_in_target > 0 and wav_spec is not None:
                    pcm_chunks.append(pcm_tools._silence_pcm_for_frames(wav_spec, lead_in_target, plan.fps))
                    cursor_frame += lead_in_target
                    scene_frames += lead_in_target
                num_lines = len(scene.lines)
                for l_idx, line in enumerate(scene.lines, start=1):
                    line_id = line.line_id or f"s{s_idx}_l{l_idx}"
                    if line_id in used_lines:
                        line_id = f"s{s_idx}_l{l_idx}"
                        while line_id in used_lines:
                            line_id += "_"
                    used_lines.add(line_id)
                    path = audio_dir / f"{line_id}.wav"
                    wav_bytes, reused = await self._line_audio(path, line, args, cached_lines.get(line_id))
                    if reused:
                        reused_lines.append(line_id)
                    spec, pcm, duration = pcm_tools._read_wav_pcm(wav_bytes)
                    if not reused:
                        path.write_bytes(wav_bytes)
                    if originals and spec != wav_spec:
                        spec, pcm = wav_spec, await pcm_tools.stereo_pcm(wav=wav_bytes)
                    if wav_spec is None:
                        wav_spec = spec
                    elif spec != wav_spec:
                        raise ValueError("逐句配音音频采样率或声道数不一致")
                    line_frames = max(1, math.ceil(duration * plan.fps))
                    pcm_chunks.append(pcm_tools._pad_pcm_to_frames(wav_spec, pcm, line_frames, plan.fps))
                    start_sec, end_sec = (
                        cursor_frame / float(plan.fps),
                        (cursor_frame + line_frames) / float(plan.fps),
                    )
                    cues.append(
                        {
                            "line_id": line_id,
                            "scene_id": scene.scene_id,
                            "text": line.text,
                            "start_frame": cursor_frame,
                            "duration_frames": line_frames,
                            "start_seconds": round(start_sec, 4),
                            "end_seconds": round(end_sec, 4),
                            "audio_file": f"audio/{line_id}.wav",
                            "audio_stamp": _stamp(path),
                            "avatar_cue": line.avatar_cue,
                            "highlight_code": line.highlight_code,
                            "emphasis": list(line.emphasis),
                            "reveal_step": line.reveal_step if line.reveal_step is not None else (l_idx - 1),
                            "visual_focus": line.visual_focus,
                            "sfx": line.sfx,
                            "line_index_in_scene": l_idx - 1,
                        }
                    )
                    avatar_cues.append(
                        {
                            "line_id": line_id,
                            "cue": line.avatar_cue,
                            "start_frame": cursor_frame,
                            "duration_frames": line_frames,
                            "viseme_energy": 0.65 if args.tts_mode != "dry_run" else 0.35,
                        }
                    )
                    cursor_frame += line_frames
                    scene_frames += line_frames
                    if (
                        gap := line_gap_frames
                        if l_idx < num_lines
                        else (
                            max(0, scene_gap_frames - lead_in_target) if s_idx < num_scenes else outro_frames
                        )
                    ) > 0:
                        pcm_chunks.append(pcm_tools._silence_pcm_for_frames(wav_spec, gap, plan.fps))
                        cursor_frame += gap
                        scene_frames += gap
                    cursor_seconds = cursor_frame / float(plan.fps)
                vp_dict = scene.visual_props.model_dump(mode="json")
                if pending_clip and s_idx == clip_target_idx and not vp_dict.get("uploaded_video_file"):
                    vp_dict["uploaded_video_file"] = pending_clip
                    pending_clip = None
                picked_meme = _ra.pick_distinct_scene_meme_id(
                    scene.avatar_cue, used_meme_ids, catalog_ids, preferred_id=vp_dict.get("meme_asset_id")
                )
                if (
                    not vp_dict.get("meme_asset_id")
                    and picked_meme
                    and hub.template_supports(scene.template, "auto_meme")
                ):
                    vp_dict["meme_asset_id"] = picked_meme
                if vp_dict.get("meme_asset_id"):
                    used_meme_ids.add(str(vp_dict["meme_asset_id"]))
                    resolved_scene_memes.append(str(vp_dict["meme_asset_id"]))
                scene_props.append(
                    {
                        "scene_id": scene.scene_id,
                        "template": scene.template,
                        "heading": scene.heading,
                        "chapter_title": scene.chapter_title,
                        "theme": scene.theme,
                        "transition": scene.transition,
                        "camera_motion": scene.camera_motion,
                        **({"avatar_layout": scene.avatar_layout} if scene.avatar_layout else {}),
                        "start_frame": scene_start_frame,
                        "duration_frames": max(1, scene_frames),
                        "visual_props": vp_dict,
                        "avatar_cue": scene.avatar_cue,
                    }
                )
            assert wav_spec is not None
            narration_path, srt_path, vtt_path, avatar_cues_path = (
                public_dir / "narration.wav",
                project_dir / "subtitles.srt",
                project_dir / "subtitles.vtt",
                project_dir / "avatar_cues.json",
            )
            narration_path.write_bytes(pcm_tools._concat_wav_pcm(wav_spec, pcm_chunks))
            _write_subtitles(cues, plan.fps, srt_path, vtt_path)
            avatar_assets, meme_assets = (
                ({}, {})
                if not used_lines
                else _ra.stage_whale_visual_assets(
                    self._assets_root(),
                    public_dir,
                    include_avatar=plan.include_avatar,
                    requested_meme_ids=resolved_scene_memes,
                    scene_cues=[s.avatar_cue for s in plan.scenes],
                    meme_catalog=self._meme_catalog(),
                    character_id=effective_char_id,
                )
            )
            audio_envelope = (
                _raqc.extract_audio_envelope(narration_path, fps=plan.fps, total_frames=max(1, cursor_frame))
                if used_lines
                else []
            )
            bgm_file, sfx_files = (
                _raqc.prepare_bgm_and_sfx_kit(
                    self._assets_root(),
                    audio_dir,
                    duration_seconds=cursor_seconds,
                    runtime=self.runtime,
                    hub=hub,
                )
                if plan.bgm_enabled and used_lines
                else (None, {})
            )
            avatar_cues_path.write_text(
                dump(
                    {
                        "include_avatar": plan.include_avatar,
                        "avatar_mode": "gif_frames_ready" if avatar_assets else "2d_fallback",
                        "cues": avatar_cues,
                    }
                ),
                encoding="utf-8",
            )
            props_payload = {
                "title": plan.title,
                "fps": plan.fps,
                "width": plan.width,
                "height": plan.height,
                "aspect_ratio": plan.aspect_ratio,
                "totalFrames": max(1, cursor_frame),
                "audioFile": "narration.wav",
                "includeAvatar": plan.include_avatar,
                "bgmEnabled": plan.bgm_enabled,
                "bgmFile": bgm_file,
                "transitionSfxFile": sfx_files.get("transition") if plan.bgm_enabled else None,
                "sfxFiles": sfx_files,
                "audioEnvelope": audio_envelope,
                "duration_preset": plan.duration_preset,
                "avatarAssets": avatar_assets,
                "memeAssets": meme_assets,
                "scenes": scene_props,
                "cues": cues,
            }
            props_path, manifest_path = project_dir / "props.json", project_dir / "manifest.json"
            _ra._write_json(props_path, props_payload)
            visuals = visual_bindings(public_dir, catalog, props_payload, managed=self._meme_catalog() is not None)
            manifest = {
                "job_id": job_id,
                "props_digest": content_hash(props_payload),
                "visual_bindings": visuals,
                "fps": plan.fps,
                "width": plan.width,
                "height": plan.height,
                "aspect_ratio": plan.aspect_ratio,
                "total_frames": max(1, cursor_frame),
                "total_duration_seconds": round(cursor_seconds, 4),
                "voice_key": voice_key,
                "narration_speed": args.narration_speed if used_lines else None,
                "reused_lines": reused_lines,
                "template_versions": _template_versions(hub, plan),
                "tts_mode": args.tts_mode if used_lines else "original",
                "planner_source": (job or {}).get("planner_source") or "explicit_plan",
                "planner_error": (job or {}).get("planner_error"),
                "narration_stamp": _stamp(narration_path),
                "audio_file": str(narration_path),
                "srt_file": str(srt_path),
                "vtt_file": str(vtt_path),
                "avatar_cues_file": str(avatar_cues_path),
                "props_file": str(props_path),
                "scenes": [
                    {
                        "scene_id": s["scene_id"],
                        "template": s["template"],
                        "heading": s["heading"],
                        "start_frame": s["start_frame"],
                        "duration_frames": s["duration_frames"],
                        **({"original": s["original"]} if "original" in s else {}),
                    }
                    for s in scene_props
                ],
                "cues": cues,
                "sources": [src.model_dump(mode="json") for src in plan.sources],
            }
            _ra._write_json(manifest_path, manifest)
            _ra.stage_remotion_scaffold(self.studio_dir, project_dir)
            project_hash = content_hash({"plan": plan.model_dump(mode="json"), "props": props_payload, "voice_key": voice_key})
            self._check_identity(account_id, char_id, int(char.get("version") or 1))
            self.verify_topic_source(job)
            self._check_memory(job_id, plan)
            check_visual_bindings(self._meme_catalog(), char_id, visuals)
            if source_bindings and self._bind_originals(plan) != source_bindings:
                raise ValueError("原声素材已变化，请重新生成")
            with self._job_media_transaction(job_id, originals) as db:
                if job is None:
                    now = time.time()
                    db.execute(
                        "INSERT INTO remotion_video_jobs(id,account_id,character_id,character_version,status,publish_mode,title,content_hash,project_hash,plan_json,manifest_json,project_dir,planner_source,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (
                            job_id,
                            self._account_id(),
                            char_id,
                            int(char.get("version") or 1),
                            "project_ready",
                            self.policy().publish_mode,
                            plan.title,
                            content_hash(plan.model_dump(mode="json")),
                            project_hash,
                            plan.model_dump_json(),
                            dump(manifest),
                            str(project_dir),
                            "explicit_plan",
                            now,
                            now,
                        ),
                    )
                else:
                    self._update_job(
                        job_id,
                        status="project_ready",
                        title=plan.title,
                        plan_json=plan.model_dump_json(),
                        project_hash=project_hash,
                        manifest_json=dump(manifest),
                        project_dir=str(project_dir),
                        qc_json=None,
                        output_path="",
                        cover_path="",
                        error=None,
                    )
            self._touch_video_cache(project_dir, lease_seconds=1800, enforce=True)
            return {
                "ok": True,
                "job_id": job_id,
                "status": "project_ready",
                "project_dir": str(project_dir),
                "props_path": str(props_path),
                "manifest_path": str(manifest_path),
                "srt_path": str(srt_path),
                "vtt_path": str(vtt_path),
                "total_frames": manifest["total_frames"],
                "total_duration_seconds": manifest["total_duration_seconds"],
                "project_hash": project_hash,
            }
        finally:
            self.active_job_ids.discard(job_id)
