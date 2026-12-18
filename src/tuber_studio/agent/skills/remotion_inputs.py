"""Check the project actually passed to the renderer against its saved timeline."""

from pathlib import Path

from ...core.validation import linked
from .remotion_review import file_digest


def _media_references(props):
    yield props.get("audioFile") or "narration.wav"
    yield props.get("bgmFile")
    yield props.get("transitionSfxFile")
    yield from (props.get("sfxFiles") or {}).values()
    for scene in props.get("scenes", []):
        visuals = scene.get("visual_props") or {}
        yield visuals.get("uploaded_image_file")
        yield visuals.get("uploaded_video_file")
        yield (scene.get("original") or {}).get("video_file")
    for cue in props.get("cues", []):
        yield cue.get("audio_file")
    for group in ("memeAssets", "avatarAssets"):
        for asset in (props.get(group) or {}).values():
            yield asset.get("file")
            yield from asset.get("frames") or []


def _timeline_issues(manifest, props):
    issues = []
    total = int(manifest["total_frames"])
    fps = int(manifest["fps"])
    if props.get("totalFrames") != total or props.get("fps") != fps:
        issues.append("工程总帧数或帧率与制作记录不符")
    bounds = {}
    cursor = 0
    saved = manifest.get("scenes", [])
    scenes = props.get("scenes", [])
    if len(saved) != len(scenes):
        issues.append("工程分镜数量与制作记录不符")
    for index, scene in enumerate(scenes):
        if index < len(saved) and any(
            saved[index].get(field) != scene.get(field)
            for field in ("scene_id", "template", "start_frame", "duration_frames", "original")
        ):
            issues.append(f"分镜 {scene['scene_id']} 的画面或原声来源与制作记录不符")
        start, length = int(scene["start_frame"]), int(scene["duration_frames"])
        if start != cursor or length <= 0:
            issues.append(f"分镜 {scene['scene_id']} 存在缺帧或重叠")
        cursor = start + length
        bounds[scene["scene_id"]] = start, cursor
    if cursor != total:
        issues.append("分镜未完整覆盖成片时间轴")
    if props.get("cues") != manifest.get("cues"):
        issues.append("工程字幕与制作记录不符")
    previous = 0
    for cue in props.get("cues", []):
        first, last = bounds.get(cue.get("scene_id"), (0, 0))
        start = int(cue["start_frame"])
        end = start + int(cue["duration_frames"])
        if (not max(first, previous) <= start < end <= min(total, last)
                or abs(float(cue["start_seconds"]) - start / fps) > 0.0001
                or abs(float(cue["end_seconds"]) - end / fps) > 0.0001):
            issues.append(f"字幕 {cue['line_id']} 越界或时码不一致")
        previous = end
    return issues


def inspect_render_inputs(project_dir: Path, manifest: dict, props: dict) -> dict:
    try:
        issues = _timeline_issues(manifest, props)
    except (KeyError, TypeError, ValueError, ZeroDivisionError):
        issues = ["工程时间轴或字幕时码无效"]
    root = project_dir / "public"
    stamps = {"narration.wav": manifest.get("narration_stamp")}
    for scene in manifest.get("scenes", []):
        if original := scene.get("original"):
            stamps[original["video_file"]] = original.get("stamp")
    for cue in manifest.get("cues", []):
        stamps[cue.get("audio_file")] = cue.get("audio_stamp")
    missing, versions = [], {}
    for name in sorted(set(filter(None, _media_references(props)))):
        target = root / name
        try:
            if (linked(root) or linked(target) or not target.resolve().is_relative_to(root.resolve())
                    or not target.is_file() or not target.stat().st_size):
                missing.append(Path(name).name)
                continue
            stat = target.stat()
            if stamps.get(name) and stamps[name] != [stat.st_size, stat.st_mtime_ns]:
                issues.append(f"素材 {Path(name).name} 与工程生成时的版本不符")
                continue
            # Extracted animation frames share the original GIF's version.
            if "frames" not in Path(name).parts:
                versions[name] = file_digest(target)
        except OSError:
            missing.append(Path(name).name)
    if missing:
        issues.append("工程素材丢失或不可用：" + "、".join(missing[:6]))
    return {"issues": issues, "missing_assets": missing, "asset_versions": versions}
