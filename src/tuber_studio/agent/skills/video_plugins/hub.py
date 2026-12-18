"""L0-backed VideoPluginHub aggregating template, media slot, and audio pack plugins."""

from __future__ import annotations

from collections.abc import Callable
from copy import deepcopy
from pathlib import Path
from typing import Any

from ....core.plugins import PluginHub, PluginMeta, PluginRegistry
from ....core.video_plugins import (
    ASPECT_PRESETS,
    AspectPreset,
    OriginalMediaSlotPlugin,
    VideoAudioPackPlugin,
    VideoMediaSlotPlugin,
    VideoTemplatePlugin,
)

ALL_TEMPLATES: tuple[str, ...] = (
    "TitleCard",
    "CodeWalkthrough",
    "ChartCompare",
    "MemeCutaway",
    "QuoteSpotlight",
    "TimelineSummary",
    "ChapterBumper",
    "ArchitectureFlow",
    "UIShowcase",
    "KineticStatement",
    "SocialThreadCard",
    "UpdateSpotlight",
)

_DEFAULT_VIDEO_PLUGIN_HUB: VideoPluginHub | None = None
_HUB_BOOTSTRAPPER: Callable[[VideoPluginHub], None] | None = None


def set_hub_bootstrapper(fn: Callable[[VideoPluginHub], None] | None) -> None:
    """Register the package-level bootstrapper that populates builtin & showcase plugins."""
    global _HUB_BOOTSTRAPPER
    _HUB_BOOTSTRAPPER = fn


def _scene_visual_props_dict(vp: Any) -> dict[str, Any]:
    if isinstance(vp, dict):
        return dict(vp)
    if hasattr(vp, "model_dump"):
        return vp.model_dump(mode="python")
    return {}


def _walk_strings(value: Any, out: list[str], *, skip_keys: frozenset[str] = frozenset()) -> None:
    if isinstance(value, str):
        if value:
            out.append(value)
        return
    if isinstance(value, dict):
        for k, v in value.items():
            if str(k) in skip_keys:
                continue
            _walk_strings(v, out, skip_keys=skip_keys)
        return
    if isinstance(value, (list, tuple, set)):
        for item in value:
            _walk_strings(item, out, skip_keys=skip_keys)


class VideoPluginHub:
    """Domain hub hosting VideoTemplatePlugin, VideoMediaSlotPlugin, and VideoAudioPackPlugin registries."""

    def __init__(
        self,
        *,
        store: Any = None,
        templates: PluginRegistry[VideoTemplatePlugin] | None = None,
        media_slots: PluginRegistry[VideoMediaSlotPlugin] | None = None,
        audio_packs: PluginRegistry[VideoAudioPackPlugin] | None = None,
        fallback_hub: VideoPluginHub | None = None,
    ) -> None:
        self.templates: PluginRegistry[VideoTemplatePlugin] = (
            templates if templates is not None else PluginRegistry("video_template", store=store)
        )
        self.media_slots: PluginRegistry[VideoMediaSlotPlugin] = (
            media_slots if media_slots is not None else PluginRegistry("video_media_slot", store=store)
        )
        self.audio_packs: PluginRegistry[VideoAudioPackPlugin] = (
            audio_packs if audio_packs is not None else PluginRegistry("video_audio_pack", store=store)
        )
        self._fallback_hub = fallback_hub

    def register_template(self, plugin: VideoTemplatePlugin, *, replace: bool = False) -> PluginMeta:
        return self.templates.register(plugin, replace=replace)

    def register_media_slot(self, plugin: VideoMediaSlotPlugin, *, replace: bool = False) -> PluginMeta:
        return self.media_slots.register(plugin, replace=replace)

    def register_audio_pack(self, plugin: VideoAudioPackPlugin, *, replace: bool = False) -> PluginMeta:
        return self.audio_packs.register(plugin, replace=replace)

    def _template_plugins(self, *, include_disabled: bool = False) -> list[VideoTemplatePlugin]:
        plugins = (
            list(self.templates._plugins.values())
            if include_disabled
            else list(self.templates.enabled_plugins())
        )
        seen_ids = {p.meta.id for p in self.templates._plugins.values()}
        if self._fallback_hub is not None and self._fallback_hub is not self:
            extra_pool = (
                self._fallback_hub.templates._plugins.values()
                if include_disabled
                else self._fallback_hub.templates.enabled_plugins()
            )
            for plugin in extra_pool:
                if plugin.meta.id not in seen_ids:
                    plugins.append(plugin)
                    seen_ids.add(plugin.meta.id)
        return plugins

    def _composition_id(self, plugin: VideoTemplatePlugin) -> str:
        manifest = getattr(plugin, "manifest", None)
        comp = str(getattr(manifest, "composition_id", "") or "").strip()
        return comp or plugin.meta.id

    def template_ids(self, *, include_disabled: bool = False) -> tuple[str, ...]:
        """Return ordered registered composition IDs across active template plugins."""
        ordered: list[str] = []
        seen: set[str] = set()
        for plugin in self._template_plugins(include_disabled=include_disabled):
            cid = self._composition_id(plugin)
            if cid and cid not in seen:
                seen.add(cid)
                ordered.append(cid)
        return tuple(ordered) if ordered else ALL_TEMPLATES

    def resolve_template(
        self, template_id: str, *, include_disabled: bool = False
    ) -> VideoTemplatePlugin | None:
        target = str(template_id or "").strip()
        if not target:
            return None
        for plugin in self._template_plugins(include_disabled=include_disabled):
            if self._composition_id(plugin) == target or plugin.meta.id == target:
                return plugin
        return None

    def template_manifest(
        self, template_id: str, *, include_disabled: bool = False
    ) -> dict[str, Any] | None:
        plugin = self.resolve_template(template_id, include_disabled=include_disabled)
        if plugin is None:
            return None
        manifest = plugin.manifest
        return {
            "id": self._composition_id(plugin),
            "plugin_id": plugin.meta.id,
            "name": manifest.name,
            "description": manifest.description,
            "composition_id": manifest.composition_id,
            "default_theme": str(getattr(plugin, "default_theme", "aqua_light")),
            "default_camera": str(getattr(plugin, "default_camera", "static")),
            "default_avatar_layout": str(getattr(plugin, "default_avatar_layout", "corner_float")),
            "supported_presets": list(manifest.supported_presets),
            "default_preset": manifest.default_preset,
            "supported_aspects": list(getattr(plugin, "supported_aspects", ("16:9", "9:16"))),
            "suitable_modes": list(getattr(plugin, "suitable_modes", ())),
            "supports_media_slot": bool(getattr(plugin, "supports_media_slot", False)),
            "required_visual_fields": list(
                getattr(plugin, "required_visual_fields", manifest.required_slots)
            ),
            "rotation_pool": bool(getattr(plugin, "rotation_pool", False)),
        }

    def list_template_manifests(self, *, include_disabled: bool = False) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for plugin in self._template_plugins(include_disabled=include_disabled):
            cid = self._composition_id(plugin)
            if (item := self.template_manifest(cid, include_disabled=include_disabled)) is not None:
                out.append(item)
        return out

    def rotation_templates(self) -> tuple[str, ...]:
        """Return template IDs eligible for automatic diversity rotation."""
        items = tuple(
            m["id"] for m in self.list_template_manifests() if m.get("rotation_pool")
        )
        return items or (
            "QuoteSpotlight",
            "UIShowcase",
            "MemeCutaway",
            "KineticStatement",
            "ChartCompare",
            "TimelineSummary",
        )

    def default_theme(self, template_id: str, fallback: str = "aqua_light") -> str:
        manifest = self.template_manifest(template_id, include_disabled=True)
        return str((manifest or {}).get("default_theme") or fallback)

    def default_camera(self, template_id: str, fallback: str = "static") -> str:
        manifest = self.template_manifest(template_id, include_disabled=True)
        return str((manifest or {}).get("default_camera") or fallback)

    def default_avatar_layout(self, template_id: str, fallback: str = "corner_float") -> str:
        manifest = self.template_manifest(template_id, include_disabled=True)
        return str((manifest or {}).get("default_avatar_layout") or fallback)

    def template_supports(self, template_id: str, capability: str) -> bool:
        template = self.resolve_template(template_id)
        return bool(template and capability in template.meta.capabilities)

    def supports_media_slot(self, template_id: str) -> bool:
        manifest = self.template_manifest(template_id, include_disabled=True)
        return bool((manifest or {}).get("supports_media_slot", False))

    def normalize_scene(
        self,
        scene: dict[str, Any],
        *,
        scene_index: int = 1,
        preset: AspectPreset | None = None,
    ) -> dict[str, Any]:
        """Apply plugin-declared defaults and visual_props normalizers safely via run_isolated."""
        out = deepcopy(scene)
        tpl = str(out.get("template") or "QuoteSpotlight")
        plugin = self.resolve_template(tpl)
        if plugin is None:
            return out
        vp = out.get("visual_props")
        vp_dict = dict(vp) if isinstance(vp, dict) else {}

        norm_fn = getattr(plugin, "normalize_visual_props", None)
        reg = self.templates if self.templates.get(plugin.meta.id) is not None else None
        if callable(norm_fn):
            if reg is not None:
                res = reg.run_isolated(
                    plugin.meta.id, norm_fn, vp_dict, scene=out, scene_index=scene_index
                )
                if res.ok and isinstance(res.result, dict):
                    vp_dict = res.result
            else:
                vp_dict = dict(norm_fn(vp_dict, scene=out, scene_index=scene_index))
        elif callable(getattr(plugin, "build_props", None)):
            target_preset = preset or ASPECT_PRESETS["landscape_1080p"]
            ctx = {"scene": out, "visual_props": vp_dict, "scene_index": scene_index}
            if reg is not None:
                res = reg.run_isolated(plugin.meta.id, plugin.build_props, ctx, preset=target_preset)
                if res.ok and isinstance(res.result, dict):
                    vp_dict = {**res.result, **vp_dict}
            else:
                built = plugin.build_props(ctx, preset=target_preset)
                if isinstance(built, dict):
                    vp_dict = {**built, **vp_dict}

        out["visual_props"] = vp_dict
        return out

    def collect_plugin_public_texts(self, scene: Any) -> list[str]:
        """Extract text fragments from plugin-owned visual_props fields for public isolation checks."""
        tpl = str(scene.get("template") if isinstance(scene, dict) else getattr(scene, "template", "") or "")
        raw_vp = scene.get("visual_props") if isinstance(scene, dict) else getattr(scene, "visual_props", {})
        vp = _scene_visual_props_dict(raw_vp)

        collected: list[str] = []
        plugin = self.resolve_template(tpl, include_disabled=True)
        if plugin is not None:
            extract_fn = getattr(plugin, "extract_public_texts", None)
            if callable(extract_fn):
                reg = self.templates if self.templates.get(plugin.meta.id) is not None else None
                if reg is not None:
                    res = reg.run_isolated(plugin.meta.id, extract_fn, vp)
                    if res.ok and isinstance(res.result, (list, tuple)):
                        collected.extend(str(t) for t in res.result if t)
                else:
                    collected.extend(str(t) for t in extract_fn(vp) if t)

        # Fallback extraction for showcase & custom extra fields even when plugin is unregistered/minimal.
        for key in ("thread_items", "before_after", "spotlight_points", "extra_props"):
            if key in vp and vp[key]:
                _walk_strings(vp[key], collected, skip_keys=frozenset({"uploaded_image_file", "uploaded_video_file"}))

        return [t for t in collected if t]

    def _original_slot(self) -> OriginalMediaSlotPlugin:
        for slot in self.media_slots.enabled_plugins():
            if isinstance(slot, OriginalMediaSlotPlugin):
                return slot
        raise ValueError("未启用原声视频素材插件")

    def describe_clip(self, runtime, clip_id, *, automatic=False):
        slot = self._original_slot()
        result = self.media_slots.run_isolated(
            slot.meta.id, slot.describe_clip, runtime, clip_id, automatic=automatic, timeout_seconds=None
        )
        if not result.ok:
            raise ValueError("高光不存在、已失效或不属于当前账号和角色")
        return result.result

    async def stage_originals(self, **request):
        slot = self._original_slot()
        outcome = await self.media_slots.arun_isolated(
            slot.meta.id, slot.resolve_media, request, timeout_seconds=None
        )
        if not outcome.ok or not isinstance(outcome.result, dict):
            raise ValueError("原声片段处理失败，请检查原素材、入出点和录播媒体插件")
        return outcome.result

    async def resolve_media_slots(
        self,
        *,
        job_id: str,
        project_dir: Path,
        plan: Any,
        runtime: Any = None,
        store: Any = None,
        character: dict[str, Any] | None = None,
        generate_images: bool | None = None,
    ) -> tuple[Any, bool]:
        """Invoke enabled VideoMediaSlotPlugins safely; attach resolved images to empty media slots."""
        registry = self.media_slots
        if not registry.list_meta() and self._fallback_hub is not None and self._fallback_hub is not self:
            registry = self._fallback_hub.media_slots
        plugins = [p for p in registry.enabled_plugins() if not isinstance(p, OriginalMediaSlotPlugin)]
        if not plugins:
            return plan, False

        plan_dict = plan.model_dump(mode="json") if hasattr(plan, "model_dump") else deepcopy(dict(plan))
        scenes = [scene for scene in plan_dict.get("scenes", []) if not scene.get("original")]
        if not scenes:
            return plan, False

        request = {
            "job_id": job_id,
            "project_dir": project_dir,
            "plan": {**plan_dict, "scenes": scenes},
            "runtime": runtime,
            "store": store,
            "character": character or {},
            "character_id": str((character or {}).get("id") or ""),
            "generate_images": generate_images,
            "supported_templates": [
                sc.get("template") for sc in scenes if self.supports_media_slot(str(sc.get("template") or ""))
            ],
        }

        changed = False
        by_scene_id = {str(sc.get("scene_id") or ""): sc for sc in scenes if isinstance(sc, dict)}
        for plugin in plugins:
            outcome = await registry.arun_isolated(
                plugin.meta.id, plugin.resolve_media, request, timeout_seconds=120.0
            )
            result = outcome.result if outcome.ok else None
            if not isinstance(result, dict) or result.get("skipped"):
                continue
            for item in result.get("attachments") or ():
                if not isinstance(item, dict):
                    continue
                sid = str(item.get("scene_id") or "")
                rel_path = str(item.get("rel_path") or "").strip()
                target = by_scene_id.get(sid)
                if target is None or not rel_path:
                    continue
                vp = target.setdefault("visual_props", {})
                if not vp.get("uploaded_image_file") and not vp.get("uploaded_video_file"):
                    vp["uploaded_image_file"] = rel_path
                    changed = True

        if not changed:
            return plan, False
        if hasattr(plan, "model_validate"):
            return type(plan).model_validate(plan_dict, context={"video_hub": self}), True
        return plan_dict, True

    def resolve_audio_pack(
        self,
        *,
        pack_id: str | None = None,
        assets_root: Path | str | None = None,
    ) -> dict[str, Any] | None:
        """Query enabled VideoAudioPackPlugins via run_isolated; returns track bundle or None for synth fallback."""
        plugins = list(self.audio_packs.enabled_plugins())
        if not plugins and self._fallback_hub is not None and self._fallback_hub is not self:
            plugins = list(self._fallback_hub.audio_packs.enabled_plugins())
        if not plugins:
            return None

        target_id = str(pack_id or "default").strip() or "default"
        for plugin in plugins:
            reg = self.audio_packs if self.audio_packs.get(plugin.meta.id) is not None else None
            fn = getattr(plugin, "resolve_pack", None) or plugin.resolve_track
            kwargs: dict[str, Any] = {"assets_root": assets_root} if callable(getattr(plugin, "resolve_pack", None)) else {}
            if reg is not None:
                outcome = reg.run_isolated(plugin.meta.id, fn, target_id, **kwargs)
                res = outcome.result if outcome.ok else None
            else:
                try:
                    res = fn(target_id, **kwargs)
                except Exception:
                    res = None
            if isinstance(res, dict) and (res.get("bgm_path") or res.get("sfx_paths")):
                return res
        return None


def get_video_plugin_hub(runtime: Any = None, *, store: Any = None) -> VideoPluginHub:
    """Return the runtime-scoped VideoPluginHub (backed by runtime.plugins) or default global hub."""
    global _DEFAULT_VIDEO_PLUGIN_HUB
    if _DEFAULT_VIDEO_PLUGIN_HUB is None:
        # The process-wide schema fallback outlives individual Studio databases.
        _DEFAULT_VIDEO_PLUGIN_HUB = VideoPluginHub()
        if _HUB_BOOTSTRAPPER is not None:
            _HUB_BOOTSTRAPPER(_DEFAULT_VIDEO_PLUGIN_HUB)

    if runtime is not None:
        existing = getattr(runtime, "video_plugins", None)
        if isinstance(existing, VideoPluginHub):
            return existing
        plugin_hub: PluginHub | None = getattr(runtime, "plugins", None)
        if isinstance(plugin_hub, PluginHub):
            t_reg = plugin_hub.get_registry("video_template")
            m_reg = plugin_hub.get_registry("video_media_slot")
            a_reg = plugin_hub.get_registry("video_audio_pack")
            if (
                isinstance(t_reg, PluginRegistry)
                and isinstance(m_reg, PluginRegistry)
                and isinstance(a_reg, PluginRegistry)
            ):
                scoped = VideoPluginHub(
                    store=getattr(runtime, "store", store),
                    templates=t_reg,
                    media_slots=m_reg,
                    audio_packs=a_reg,
                    fallback_hub=_DEFAULT_VIDEO_PLUGIN_HUB,
                )
                try:
                    runtime.video_plugins = scoped
                except Exception:
                    pass
                return scoped

    return _DEFAULT_VIDEO_PLUGIN_HUB


def set_default_video_plugin_hub(hub: VideoPluginHub | None) -> None:
    """Override or reset the default global VideoPluginHub (primarily for tests)."""
    global _DEFAULT_VIDEO_PLUGIN_HUB
    _DEFAULT_VIDEO_PLUGIN_HUB = hub
