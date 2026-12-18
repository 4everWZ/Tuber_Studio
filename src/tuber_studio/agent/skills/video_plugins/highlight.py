"""Resolve a public replay cut, never an arbitrary filename or a recording segment."""

from pathlib import Path

from ....core.models import content_hash
from ....core.plugins import PluginMeta
from ....core.replay import MAX_DRIFT_MS
from ....core.validation import linked


class HighlightSlot:
    meta = PluginMeta(
        domain="video_media_slot",
        id="replay_highlight",
        name="独立高光原画与同期声",
        capabilities=["original_audio", "public_events", "source_timecodes"],
    )
    slot_kind = "original"

    def describe_clip(self, runtime, clip_id, *, automatic=False):
        if not runtime.replays.can_adapt(clip_id, automatic=automatic):
            raise ValueError("未获准使用该高光")
        clip = runtime.replays.get_clip(clip_id)
        return clip.model_dump(mode="json", exclude={"url"}) | {"template": "UIShowcase"}

    async def resolve_media(self, request):
        if not request.get("originals"):
            return {"skipped": True}
        runtime = request["runtime"]
        registry = runtime.plugins.get_registry("replay_media")
        codec = next(iter(registry.enabled_plugins()), None)
        if not codec:
            raise ValueError("录播编码器未启用")
        target_dir = Path(request["project_dir"]) / "public/originals"
        if any(linked(p) for p in (target_dir, target_dir.parent, target_dir.parent.parent)):
            raise ValueError("媒体目录不可重定向")
        target_dir.mkdir(exist_ok=True, parents=True)
        previous = {
            scene["original"]["video_file"]: scene["original"]
            for scene in request["previous"].get("scenes", [])
            if scene.get("original")
        }
        results = {}
        for scene_id, original in request["originals"].items():
            asset = original["asset_id"]
            source = runtime.creative_space.path(asset)
            left, right = original["start_ms"], original["end_ms"]
            key = content_hash([codec.meta.id, codec.meta.version, asset, left, right])
            output = target_dir / (key + ".mp4")
            relative = "originals/" + output.name
            cached = previous.get(relative) or {}
            if linked(output):
                raise ValueError("媒体文件不可重定向")
            if not (output.is_file() and cached.get("stamp") == _stamp(output)):
                output.unlink(missing_ok=True)
                result = await registry.arun_isolated(
                    codec.meta.id, codec.extract, [(source, left, right)], output, timeout_seconds=None
                )
                if not result.ok or abs(result.result.duration_ms - (right - left)) > MAX_DRIFT_MS:
                    raise ValueError("原声片段音画校验失败")
            runtime.creative_space.path(asset)
            results[scene_id] = previous[relative] = {
                **original,
                "video_file": relative,
                "stamp": _stamp(output),
            }
        return results


def _stamp(path):
    info = path.stat()
    return [info.st_size, info.st_mtime_ns]
