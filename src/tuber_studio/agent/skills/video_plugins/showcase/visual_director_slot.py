"""VisualDirectorMediaSlotPlugin generating optional 16:9 or 9:16 B-roll/covers into public/uploads/."""

from __future__ import annotations

import asyncio
import re
from pathlib import Path
from typing import Any

from .....core.image_plugins import ImageBackendPlugin
from .....core.plugins import PluginHealth, PluginMeta
from .....core.validation import linked
from .....core.video_plugins import VideoMediaSlotPlugin
from .....infra.inference.validation import validate_image
from .....persona.assets.illustration_policy import illustration_policy
from .....persona.assets.visual_director import VisualDirector

_MAX_SLOT_UPLOADS = 12
_UPLOAD_EXTS = frozenset({".png", ".jpg", ".jpeg", ".webp", ".mp4", ".webm"})


class VisualDirectorMediaSlotPlugin:
    """VideoMediaSlotPlugin backed by Phase 3 VisualDirector (`video_asset` / `code_video` channel)."""

    meta = PluginMeta(
        id="visual_director_slot",
        domain="video_media_slot",
        name="VisualDirector 视频配图槽位",
        version="1.0.0",
        description="可选通过 VisualDirector 为支持媒体槽位的分镜生成 16:9 (1344x768) 或 9:16 (768x1344) 配图。",
        capabilities=["illustration", "16:9", "9:16"],
    )
    slot_kind = "illustration"

    def __init__(self, *, max_generated_per_job: int = 1) -> None:
        self.max_generated_per_job = max(1, min(4, int(max_generated_per_job)))

    @staticmethod
    def _aspect_for_plan(plan: dict[str, Any]) -> str:
        width = int(plan.get("width") or 1920)
        height = int(plan.get("height") or 1080)
        return "9:16" if height > width else "16:9"

    @staticmethod
    def _should_generate(request: dict[str, Any]) -> bool:
        explicit = request.get("generate_images")
        if explicit is not None:
            return bool(explicit)
        store = request.get("store")
        if store is None:
            return False
        try:
            return bool(illustration_policy(store).generate_images)
        except Exception:
            return False

    @staticmethod
    def _backend_ready(backend: ImageBackendPlugin | None) -> bool:
        if backend is None:
            return False
        try:
            health = backend.health()
            return health.status == "ready" and bool(health.enabled)
        except Exception:
            return False

    async def resolve_media(self, request: dict[str, Any]) -> dict[str, Any]:
        """Generate up to `max_generated_per_job` cover/B-roll PNGs when enabled & backend is ready."""
        if not self._should_generate(request):
            return {"ok": True, "skipped": True, "reason": "generate_images_disabled", "attachments": []}

        plan = request.get("plan") or {}
        scenes = plan.get("scenes") or []
        supported = set(request.get("supported_templates") or ())
        targets = [
            sc
            for sc in scenes
            if isinstance(sc, dict)
            and (not supported or sc.get("template") in supported)
            and not (sc.get("visual_props") or {}).get("uploaded_image_file")
            and not (sc.get("visual_props") or {}).get("uploaded_video_file")
        ]
        if not targets:
            return {"ok": True, "skipped": True, "reason": "no_empty_media_slots", "attachments": []}

        runtime = request.get("runtime")
        store = request.get("store")
        director = request.get("visual_director") or VisualDirector(
            plugins=getattr(runtime, "plugins", None),
            catalog=getattr(getattr(runtime, "pets", None), "catalog", None),
            store=store,
            image_backend=request.get("image_backend"),
        )
        backend = director.resolve_image_backend()
        if not self._backend_ready(backend):
            return {"ok": True, "skipped": True, "reason": "image_backend_unavailable", "attachments": []}

        project_dir = Path(request["project_dir"])
        job_id = str(request.get("job_id") or "video")
        uploads_dir = project_dir / "public/uploads"
        existing_files = (
            [p for p in uploads_dir.iterdir() if p.is_file() and not linked(p) and p.suffix.lower() in _UPLOAD_EXTS]
            if uploads_dir.is_dir() and not linked(uploads_dir)
            else []
        )
        existing_count = len(existing_files)
        if existing_count >= _MAX_SLOT_UPLOADS:
            return {"ok": True, "skipped": True, "reason": "max_uploads_reached", "attachments": []}

        aspect_ratio = self._aspect_for_plan(plan)
        char_id = str(request.get("character_id") or "")
        attachments: list[dict[str, Any]] = []

        for idx, scene in enumerate(targets[: self.max_generated_per_job], start=1):
            if existing_count + len(attachments) >= _MAX_SLOT_UPLOADS:
                break
            vp = scene.get("visual_props") or {}
            prompt = " — ".join(
                part
                for part in (
                    str(scene.get("heading") or "").strip(),
                    str(vp.get("subtitle") or "").strip(),
                )
                if part
            )[:320]
            if not prompt:
                continue

            vplan = director.plan(
                channel_id="video_asset",
                character_id=char_id,
                draft=prompt,
                use_memes=False,
                generate_images=True,
                preferred_role="illustration",
                preferred_prompt=prompt,
                aspect_ratio=aspect_ratio,
            )
            gen_slot = next((s for s in vplan.slots if s.source_kind == "generated"), None)
            if gen_slot is None:
                continue
            gen_req = VisualDirector.build_generation_request(
                gen_slot,
                aspect_ratio=aspect_ratio,
                request_id=f"{job_id}:{scene.get('scene_id', idx)}",
            )

            assert backend is not None
            receipt = await backend.submit_job(gen_req)
            polls = 0
            while receipt.status in {"queued", "running"} and polls < 180:
                await asyncio.sleep(0.05)
                receipt = await backend.poll_job(receipt.job_id)
                polls += 1
            if receipt.status != "succeeded":
                continue

            png_bytes = await backend.fetch_result(receipt.job_id)
            if not isinstance(png_bytes, (bytes, bytearray)) or not png_bytes:
                continue

            raw_bytes = bytes(png_bytes)
            validate_image(raw_bytes, "image/png")
            uploads_dir.mkdir(parents=True, exist_ok=True)
            if linked(uploads_dir):
                raise ValueError("上传目录不能使用符号链接")
            stem = re.sub(r"[^a-zA-Z0-9_-]+", "_", f"slot_{scene.get('scene_id', idx)}").strip("._-") or "slot"
            safe_name = f"{stem[:76]}.png"
            target = (uploads_dir.resolve() / safe_name).resolve()
            if not target.is_relative_to(uploads_dir.resolve()) or linked(target):
                raise ValueError("媒体路径超出受控目录或包含符号链接")
            target.write_bytes(raw_bytes)
            attachments.append(
                {
                    "scene_id": str(scene.get("scene_id") or ""),
                    "rel_path": f"uploads/{safe_name}",
                    "width": gen_slot.width,
                    "height": gen_slot.height,
                    "aspect_ratio": aspect_ratio,
                }
            )

        return {
            "ok": True,
            "skipped": not attachments,
            "reason": "generated" if attachments else "no_image_produced",
            "attachments": attachments,
        }

    def health(self) -> PluginHealth:
        return PluginHealth(
            plugin_id=self.meta.id,
            domain="video_media_slot",
            enabled=True,
            status="ready",
        )


assert isinstance(VisualDirectorMediaSlotPlugin(), VideoMediaSlotPlugin)
