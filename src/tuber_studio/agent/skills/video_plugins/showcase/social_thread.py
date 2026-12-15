"""SocialThreadCard showcase VideoTemplatePlugin for verified public comment/reply threads."""

from __future__ import annotations

from typing import Any

from .....core.plugins import PluginHealth, PluginMeta
from .....core.video_plugins import AspectPreset, VideoTemplateManifest, VideoTemplatePlugin

_ALLOWED_ROLES = frozenset({"comment", "reply", "quote"})


class SocialThreadCardPlugin:
    """Showcase VideoTemplatePlugin rendering public comment threads with strict privacy scanning."""

    meta = PluginMeta(
        id="social_thread_card",
        domain="video_template",
        name="评论楼层互动卡",
        version="1.0.0",
        description="展示公开评论原楼引述、作者时间戳与接梗回复串。",
        capabilities=["16:9", "9:16", "media_slot", "public_comment"],
    )
    manifest = VideoTemplateManifest(
        id="social_thread_card",
        name="评论楼层互动卡",
        description="展示公开评论原楼引述、作者时间戳与接梗回复串。",
        composition_id="SocialThreadCard",
        supported_presets=["landscape_1080p", "landscape_720p", "vertical_1080p"],
        default_preset="landscape_1080p",
        required_slots=["thread_items"],
        optional_slots=["uploaded_image_file", "citation_label"],
    )
    default_theme = "aqua_light"
    default_camera = "push_in"
    default_avatar_layout = "corner_float"
    supported_aspects = ("16:9", "9:16")
    suitable_modes = ("commentary", "watched_roundup", "self_intro")
    supports_media_slot = True
    required_visual_fields = ("thread_items",)
    rotation_pool = True

    def normalize_visual_props(
        self,
        visual_props: dict[str, Any],
        *,
        scene: dict[str, Any] | None = None,
        scene_index: int = 1,
    ) -> dict[str, Any]:
        vp = dict(visual_props)
        raw_items = vp.get("thread_items")
        cleaned: list[dict[str, Any]] = []
        if isinstance(raw_items, list):
            for entry in raw_items[:6]:
                if not isinstance(entry, dict):
                    continue
                content = str(entry.get("content") or "").strip()[:320]
                if not content:
                    continue
                author = str(entry.get("author") or "公开评论区").strip()[:60] or "公开评论区"
                role = str(entry.get("role") or "comment").strip()
                item: dict[str, Any] = {
                    "author": author,
                    "handle": str(entry.get("handle") or "").strip()[:60],
                    "timestamp": str(entry.get("timestamp") or "").strip()[:40],
                    "content": content,
                    "role": role if role in _ALLOWED_ROLES else "comment",
                }
                if entry.get("likes") is not None:
                    try:
                        item["likes"] = max(0, min(10_000_000, int(entry["likes"])))
                    except (TypeError, ValueError):
                        pass
                cleaned.append(item)

        if not cleaned:
            subtitle = str(vp.get("subtitle") or (scene or {}).get("heading") or "").strip()[:320]
            if subtitle:
                cleaned.append(
                    {
                        "author": str(vp.get("citation_label") or "公开评论区").strip()[:60] or "公开评论区",
                        "handle": "",
                        "timestamp": "",
                        "content": subtitle,
                        "role": "comment",
                    }
                )
            for idx, bullet in enumerate((vp.get("bullets") or ())[:2]):
                b_txt = str(bullet or "").strip()[:320]
                if b_txt:
                    cleaned.append(
                        {
                            "author": "互动回应" if idx == 0 else "补充视角",
                            "handle": "",
                            "timestamp": "",
                            "content": b_txt,
                            "role": "reply" if idx == 0 else "quote",
                        }
                    )

        if cleaned:
            vp["thread_items"] = cleaned
        return vp

    def extract_public_texts(self, visual_props: dict[str, Any]) -> list[str]:
        texts: list[str] = []
        for entry in visual_props.get("thread_items") or ():
            if not isinstance(entry, dict):
                continue
            for field in ("author", "handle", "timestamp", "content"):
                if val := str(entry.get(field) or "").strip():
                    texts.append(val)
        return texts

    def build_props(self, context: dict[str, Any], *, preset: AspectPreset) -> dict[str, Any]:
        return self.normalize_visual_props(
            dict(context.get("visual_props") or {}),
            scene=context.get("scene"),
            scene_index=int(context.get("scene_index") or 1),
        )

    def health(self) -> PluginHealth:
        return PluginHealth(
            plugin_id=self.meta.id,
            domain="video_template",
            enabled=True,
            status="ready",
        )


assert isinstance(SocialThreadCardPlugin(), VideoTemplatePlugin)
