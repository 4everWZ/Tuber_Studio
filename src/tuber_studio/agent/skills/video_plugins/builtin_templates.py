"""Built-in 10 Remotion composition templates registered as L0 VideoTemplatePlugin instances."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from ....core.plugins import PluginHealth, PluginMeta
from ....core.video_plugins import AspectPreset, VideoTemplateManifest, VideoTemplatePlugin
from .hub import VideoPluginHub


@dataclass(frozen=True)
class _BuiltinTemplateSpec:
    plugin_id: str
    composition_id: str
    name: str
    description: str
    default_theme: str
    default_camera: str
    default_avatar_layout: str
    suitable_modes: tuple[str, ...]
    supports_media_slot: bool
    required_visual_fields: tuple[str, ...]
    rotation_pool: bool
    automatic_assets: tuple[str, ...] = ()


_BUILTIN_SPECS: tuple[_BuiltinTemplateSpec, ...] = (
    _BuiltinTemplateSpec(
        plugin_id="title_card",
        automatic_assets=("auto_meme",),
        composition_id="TitleCard",
        name="开场封面卡",
        description="开场主标题、副标题、亮点标签与表情贴纸封面卡。",
        default_theme="cinema",
        default_camera="push_in",
        default_avatar_layout="corner_float",
        suitable_modes=("commentary", "daily_vlog", "watched_roundup", "self_intro", "project_showcase", "explainer"),
        supports_media_slot=False,
        required_visual_fields=(),
        rotation_pool=False,
    ),
    _BuiltinTemplateSpec(
        plugin_id="code_walkthrough",
        automatic_assets=("auto_meme",),
        composition_id="CodeWalkthrough",
        name="代码逐行讲解",
        description="Tokyo Night 语法高亮代码块与分步讲解高亮。",
        default_theme="dark_tech",
        default_camera="focus_target",
        default_avatar_layout="compact",
        suitable_modes=("project_showcase", "explainer", "daily_vlog", "commentary"),
        supports_media_slot=True,
        required_visual_fields=("code_snippet",),
        rotation_pool=False,
    ),
    _BuiltinTemplateSpec(
        plugin_id="chart_compare",
        composition_id="ChartCompare",
        name="数据指标对比",
        description="多指标柱状对比与同单位比例尺展示。",
        default_theme="aqua_light",
        default_camera="pan_right",
        default_avatar_layout="corner_float",
        suitable_modes=("daily_vlog", "watched_roundup", "project_showcase", "explainer", "commentary"),
        supports_media_slot=False,
        required_visual_fields=("chart_items",),
        rotation_pool=True,
    ),
    _BuiltinTemplateSpec(
        plugin_id="meme_cutaway",
        automatic_assets=("auto_meme",),
        composition_id="MemeCutaway",
        name="表情槽点切镜",
        description="全渠道表情包反应卡、情绪标语与配图插播。",
        default_theme="aqua_light",
        default_camera="push_in",
        default_avatar_layout="corner_float",
        suitable_modes=("commentary", "daily_vlog", "watched_roundup", "self_intro"),
        supports_media_slot=True,
        required_visual_fields=(),
        rotation_pool=True,
    ),
    _BuiltinTemplateSpec(
        plugin_id="quote_spotlight",
        automatic_assets=("auto_meme", "watch_frame"),
        composition_id="QuoteSpotlight",
        name="原话焦点引述",
        description="核心观点引述卡片、出处署名与要点展开。",
        default_theme="aqua_light",
        default_camera="static",
        default_avatar_layout="corner_float",
        suitable_modes=("commentary", "watched_roundup", "self_intro", "explainer"),
        supports_media_slot=True,
        required_visual_fields=(),
        rotation_pool=True,
    ),
    _BuiltinTemplateSpec(
        plugin_id="timeline_summary",
        composition_id="TimelineSummary",
        name="时间线要点总结",
        description="按台词节奏点亮的纵向时间线步骤总结。",
        default_theme="aqua_light",
        default_camera="pull_out",
        default_avatar_layout="corner_float",
        suitable_modes=("watched_roundup", "explainer", "project_showcase", "daily_vlog", "self_intro"),
        supports_media_slot=False,
        required_visual_fields=("bullets",),
        rotation_pool=True,
    ),
    _BuiltinTemplateSpec(
        plugin_id="chapter_bumper",
        composition_id="ChapterBumper",
        name="章节转场过场卡",
        description="带几何光效与章节编号的全屏转场隔断。",
        default_theme="cinema",
        default_camera="push_in",
        default_avatar_layout="hidden",
        suitable_modes=("daily_vlog", "watched_roundup", "project_showcase", "explainer"),
        supports_media_slot=False,
        required_visual_fields=("chapter_number",),
        rotation_pool=False,
    ),
    _BuiltinTemplateSpec(
        plugin_id="architecture_flow",
        composition_id="ArchitectureFlow",
        name="系统架构数据流",
        description="多泳道节点与连线高亮的数据流图解。",
        default_theme="dark_tech",
        default_camera="focus_target",
        default_avatar_layout="compact",
        suitable_modes=("project_showcase", "explainer", "self_intro"),
        supports_media_slot=False,
        required_visual_fields=("diagram_nodes",),
        rotation_pool=False,
    ),
    _BuiltinTemplateSpec(
        plugin_id="ui_showcase",
        automatic_assets=("uploaded_video", "watch_frame"),
        composition_id="UIShowcase",
        name="工作台界面聚焦",
        description="浏览器画框内的截图/视频片段聚焦与光标引导。",
        default_theme="dark_tech",
        default_camera="focus_target",
        default_avatar_layout="compact",
        suitable_modes=("project_showcase", "daily_vlog", "self_intro", "watched_roundup"),
        supports_media_slot=True,
        required_visual_fields=(),
        rotation_pool=True,
    ),
    _BuiltinTemplateSpec(
        plugin_id="kinetic_statement",
        composition_id="KineticStatement",
        name="动态金句宣言",
        description="超大号核心数字或观点金句的动感冲击卡片。",
        default_theme="cinema",
        default_camera="push_in",
        default_avatar_layout="hidden",
        suitable_modes=("commentary", "daily_vlog", "watched_roundup", "project_showcase", "explainer"),
        supports_media_slot=False,
        required_visual_fields=(),
        rotation_pool=True,
    ),
)


class BuiltinVideoTemplatePlugin:
    """L0 VideoTemplatePlugin wrapper for one of the 10 built-in Remotion templates."""

    def __init__(self, spec: _BuiltinTemplateSpec) -> None:
        self._spec = spec
        self.meta = PluginMeta(
            id=spec.plugin_id,
            domain="video_template",
            name=spec.name,
            version="1.0.0",
            description=spec.description,
            capabilities=[
                "16:9",
                "9:16",
                *spec.automatic_assets,
                *(["media_slot"] if spec.supports_media_slot else []),
            ],
        )
        self.manifest = VideoTemplateManifest(
            id=spec.plugin_id,
            name=spec.name,
            description=spec.description,
            composition_id=spec.composition_id,
            supported_presets=["landscape_1080p", "landscape_720p", "vertical_1080p"],
            default_preset="landscape_1080p",
            required_slots=list(spec.required_visual_fields),
            optional_slots=["uploaded_image_file", "uploaded_video_file"] if spec.supports_media_slot else [],
        )
        self.default_theme = spec.default_theme
        self.default_camera = spec.default_camera
        self.default_avatar_layout = spec.default_avatar_layout
        self.supported_aspects = ("16:9", "9:16")
        self.suitable_modes = spec.suitable_modes
        self.supports_media_slot = spec.supports_media_slot
        self.required_visual_fields = spec.required_visual_fields
        self.rotation_pool = spec.rotation_pool

    def build_props(self, context: dict[str, Any], *, preset: AspectPreset) -> dict[str, Any]:
        vp = dict(context.get("visual_props") or {})
        vp.setdefault("subtitle", str((context.get("scene") or {}).get("heading") or ""))
        return vp

    def normalize_visual_props(
        self,
        visual_props: dict[str, Any],
        *,
        scene: dict[str, Any] | None = None,
        scene_index: int = 1,
    ) -> dict[str, Any]:
        vp = dict(visual_props)
        cid = self._spec.composition_id
        if cid == "ChapterBumper" and not vp.get("chapter_number"):
            vp["chapter_number"] = max(1, (scene_index // 3) + 1)
        elif cid == "ArchitectureFlow" and not vp.get("diagram_nodes"):
            vp["diagram_nodes"] = [
                {"id": "input", "label": "公开素材", "lane": 0, "tone": "sky"},
                {"id": "planner", "label": "导演编排", "lane": 1, "tone": "mint"},
                {"id": "render", "label": "音画合成", "lane": 2, "tone": "amber"},
            ]
            vp["diagram_edges"] = [
                {"source": "input", "target": "planner", "label": "结构化"},
                {"source": "planner", "target": "render", "label": "帧对齐"},
            ]
        return vp

    def health(self) -> PluginHealth:
        return PluginHealth(
            plugin_id=self.meta.id,
            domain="video_template",
            enabled=True,
            status="ready",
        )


def register_builtin_video_templates(hub: VideoPluginHub) -> list[PluginMeta]:
    """Register all 10 built-in Remotion composition templates onto a VideoPluginHub."""
    registered: list[PluginMeta] = []
    for spec in _BUILTIN_SPECS:
        plugin = BuiltinVideoTemplatePlugin(spec)
        assert isinstance(plugin, VideoTemplatePlugin)
        registered.append(hub.register_template(plugin, replace=True))
    return registered
