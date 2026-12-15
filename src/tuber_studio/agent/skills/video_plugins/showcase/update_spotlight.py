"""UpdateSpotlight showcase VideoTemplatePlugin for before/after comparisons & release highlights."""

from __future__ import annotations

from typing import Any

from .....core.plugins import PluginHealth, PluginMeta
from .....core.video_plugins import AspectPreset, VideoTemplateManifest, VideoTemplatePlugin


class UpdateSpotlightPlugin:
    """Showcase VideoTemplatePlugin rendering before-vs-now comparisons & release highlights."""

    meta = PluginMeta(
        id="update_spotlight",
        domain="video_template",
        name="迭代对比聚光卡",
        version="1.0.0",
        description="对比调优前后变化与版本亮点清单的聚光展示卡。",
        capabilities=["16:9", "9:16", "media_slot", "before_after"],
    )
    manifest = VideoTemplateManifest(
        id="update_spotlight",
        name="迭代对比聚光卡",
        description="对比调优前后变化与版本亮点清单的聚光展示卡。",
        composition_id="UpdateSpotlight",
        supported_presets=["landscape_1080p", "landscape_720p", "vertical_1080p"],
        default_preset="landscape_1080p",
        required_slots=["before_after"],
        optional_slots=["spotlight_points", "uploaded_image_file", "stat_callout"],
    )
    default_theme = "dark_tech"
    default_camera = "pan_right"
    default_avatar_layout = "compact"
    supported_aspects = ("16:9", "9:16")
    suitable_modes = ("daily_vlog", "project_showcase", "explainer")
    supports_media_slot = True
    required_visual_fields = ("before_after",)
    rotation_pool = True

    def normalize_visual_props(
        self,
        visual_props: dict[str, Any],
        *,
        scene: dict[str, Any] | None = None,
        scene_index: int = 1,
    ) -> dict[str, Any]:
        vp = dict(visual_props)
        raw_pairs = vp.get("before_after")
        cleaned_pairs: list[dict[str, Any]] = []
        if isinstance(raw_pairs, list):
            for entry in raw_pairs[:4]:
                if not isinstance(entry, dict):
                    continue
                before = str(entry.get("before") or "").strip()[:200]
                after = str(entry.get("after") or "").strip()[:200]
                if not before or not after:
                    continue
                cleaned_pairs.append(
                    {
                        "label": str(entry.get("label") or "").strip()[:60],
                        "before": before,
                        "after": after,
                        "delta": str(entry.get("delta") or "").strip()[:40],
                    }
                )
        if cleaned_pairs:
            vp["before_after"] = cleaned_pairs

        raw_points = vp.get("spotlight_points")
        if isinstance(raw_points, list):
            vp["spotlight_points"] = [
                str(pt).strip()[:120] for pt in raw_points if str(pt or "").strip()
            ][:6]
        return vp

    def extract_public_texts(self, visual_props: dict[str, Any]) -> list[str]:
        texts: list[str] = []
        for entry in visual_props.get("before_after") or ():
            if not isinstance(entry, dict):
                continue
            for field in ("label", "before", "after", "delta"):
                if val := str(entry.get(field) or "").strip():
                    texts.append(val)
        for pt in visual_props.get("spotlight_points") or ():
            if val := str(pt or "").strip():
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


assert isinstance(UpdateSpotlightPlugin(), VideoTemplatePlugin)
