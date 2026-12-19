"""L4 persona embodiment, wardrobe, and image-adapter routes (`/api/v1/persona/embodiment/*`)."""

from __future__ import annotations

import asyncio
from typing import Any

from fastapi import HTTPException, Request
from fastapi.responses import Response
from pydantic import Field

from ...core.image_plugins import ImageBackendPlugin, ImageCapabilities
from ...core.models import StrictModel
from ...persona.characters import embodiment as _emb
from ...persona.characters import references as _refs
from .control_sync import control_dependencies


class ImageAdapterInfo(StrictModel):
    """Mounted image adapter metadata reported by the active image backend."""

    id: str
    base_model: str = ""
    revision: str = ""
    default_scale: float = 0.85
    supports_reference_image: bool = True
    trigger_words: list[str] = Field(default_factory=list)
    recommended_sizes: list[str] = Field(default_factory=list)
    notes: str = ""
    compatible: bool = True


class ImageAdaptersResponse(StrictModel):
    """Available gateway image capabilities and mounted LoRA adapters."""

    backend_id: str = "omni_gateway"
    base_model: str = "FLUX.2-klein"
    revision: str = ""
    supported_sizes: list[str] = Field(default_factory=lambda: ["1024x1024"])
    max_adapters: int = 0
    gateway_available: bool = False
    status: str = "unavailable"
    message: str = ""
    adapters: list[ImageAdapterInfo] = Field(default_factory=list)


async def _read_image_adapters_payload(runtime: Any) -> ImageAdaptersResponse:
    hub = getattr(runtime, "plugins", None)
    reg = hub.get_registry("image_backend") if hub is not None and callable(getattr(hub, "get_registry", None)) else None
    backend: ImageBackendPlugin | None = None
    if reg is not None and callable(getattr(reg, "enabled_plugins", None)):
        for plugin in reg.enabled_plugins():
            if isinstance(plugin, ImageBackendPlugin):
                backend = plugin
                break

    if backend is None:
        return ImageAdaptersResponse(
            gateway_available=False,
            status="unavailable",
            message="未挂载 LoRA，当前自动使用参考图生图。",
            adapters=[],
        )

    try:
        acap = getattr(backend, "acapabilities", None)
        caps_raw = await acap() if callable(acap) else await asyncio.to_thread(backend.capabilities)
        caps = ImageCapabilities.model_validate(caps_raw)
    except Exception as exc:
        return ImageAdaptersResponse(
            backend_id=backend.meta.id,
            gateway_available=False,
            status="unavailable",
            message=f"工作站图片网关暂不可用，当前自动使用参考图生图（{type(exc).__name__}）。",
            adapters=[],
        )

    probe_status = str(getattr(backend, "last_probe_status", "ok"))
    if probe_status in {"unavailable", "unconfigured"}:
        gateway_available = False
        status = probe_status
        message = "工作站图片网关未连接，当前自动使用参考图生图。"
    elif probe_status == "legacy_fallback":
        gateway_available = True
        status = "legacy_fallback"
        message = "当前工作站网关为兼容模式（未提供 LoRA 能力清单），自动使用参考图生图。"
    else:
        gateway_available = True
        status = "ready"
        message = "" if caps.adapters else "未挂载 LoRA，当前自动使用参考图生图。"

    adapters: list[ImageAdapterInfo] = []
    for item in caps.adapters:
        if not isinstance(item, dict) or not item.get("id"):
            continue
        raw_triggers = item.get("trigger_words")
        triggers = [str(t) for t in raw_triggers if isinstance(t, str)] if isinstance(raw_triggers, list) else []
        raw_sizes = item.get("recommended_sizes")
        rec_sizes = [str(s) for s in raw_sizes if isinstance(s, str)] if isinstance(raw_sizes, list) else []
        raw_scale = item.get("default_scale", 0.85)
        scale = float(raw_scale) if isinstance(raw_scale, (int, float)) else 0.85
        adapters.append(
            ImageAdapterInfo(
                id=str(item["id"]),
                base_model=str(item.get("base_model") or ""),
                revision=str(item.get("revision") or ""),
                default_scale=scale,
                supports_reference_image=bool(item.get("supports_reference_image", True)),
                trigger_words=triggers,
                recommended_sizes=rec_sizes,
                notes=str(item.get("notes") or ""),
                compatible=bool(item.get("compatible", True)),
            )
        )

    return ImageAdaptersResponse(
        backend_id=caps.backend_id,
        base_model=caps.base_model,
        revision=caps.revision,
        supported_sizes=list(caps.supported_sizes) or ["1024x1024"],
        max_adapters=int(caps.max_adapters),
        gateway_available=gateway_available,
        status=status,
        message=message,
        adapters=adapters,
    )


def register_persona_embodiment_routes(app: Any, settings: Any, runtime: Any, store: Any, rk: dict[str, Any]) -> None:
    """Register `/api/v1/persona/embodiment/*` routes."""

    def _embodiment_service() -> _emb.EmbodimentService:
        svc = getattr(runtime, "embodiment", None)
        if svc is None:
            svc = _emb.EmbodimentService(settings, store)
            runtime.embodiment = svc
        return svc

    ep = "/api/v1/persona/embodiment"

    @app.get(ep + "/settings", **rk)
    async def get_embodiment_settings():
        return {"enabled": _emb.visual_self_anchor_enabled(store)}

    @app.put(ep + "/settings", **(rk | {"dependencies": control_dependencies(rk["dependencies"], runtime, "persona")}))
    async def update_embodiment_settings(body: _emb.VisualSelfAnchorSettings):
        return _emb.save_visual_self_anchor_enabled(store, body.enabled)

    @app.get(ep + "/image-adapters", response_model=ImageAdaptersResponse, **rk)
    async def list_embodiment_image_adapters():
        return await _read_image_adapters_payload(runtime)

    @app.get(ep + "/{character_id}", **rk)
    async def get_embodiment_state(character_id: str):
        return _embodiment_service().get_state(character_id)

    @app.patch(ep + "/{character_id}/state", **(rk | {"dependencies": control_dependencies(rk["dependencies"], runtime, "persona")}))
    async def update_embodiment_state(character_id: str, body: _emb.EmbodimentStatePatch):
        return _embodiment_service().update_state(character_id, body)

    @app.post(ep + "/{character_id}/outfits", **rk)
    async def create_embodiment_outfit(character_id: str, body: _emb.OutfitCreateRequest):
        svc = _embodiment_service()
        svc.create_outfit(character_id, body)
        return svc.get_state(character_id)

    @app.put(ep + "/{character_id}/outfits/{outfit_id}", **rk)
    async def update_embodiment_outfit(character_id: str, outfit_id: str, body: _emb.OutfitUpdateRequest):
        svc = _embodiment_service()
        svc.update_outfit(character_id, outfit_id, body)
        return svc.get_state(character_id)

    @app.delete(ep + "/{character_id}/outfits/{outfit_id}", **rk)
    async def delete_embodiment_outfit(character_id: str, outfit_id: str):
        return _embodiment_service().delete_outfit(character_id, outfit_id)

    @app.get(ep + "/{character_id}/outfits/{outfit_id}/reference", **rk)
    async def get_embodiment_outfit_reference(
        character_id: str, outfit_id: str, sha256: str | None = None, thumbnail: bool = False,
    ):
        try:
            result = await asyncio.to_thread(
                _embodiment_service().read_outfit_reference, character_id, outfit_id,
                sha256=sha256, thumbnail=thumbnail,
            )
        except FileNotFoundError:
            raise HTTPException(404, "该版本参考图不可用") from None
        return Response(result["content"], media_type=result["mime_type"])

    @app.put(ep + "/{character_id}/outfits/{outfit_id}/reference", **rk)
    async def upload_embodiment_outfit_reference(character_id: str, outfit_id: str, request: Request):
        data = bytearray()
        async for chunk in request.stream():
            if len(data) + len(chunk) > _refs.MAX_BYTES:
                raise HTTPException(413, "参考图不能超过 4 MiB")
            data.extend(chunk)
        svc = _embodiment_service()
        try:
            svc.set_outfit_reference(character_id, outfit_id, bytes(data))
        except FileNotFoundError as error:
            raise HTTPException(404, str(error)) from None
        return svc.get_state(character_id)

    @app.delete(ep + "/{character_id}/outfits/{outfit_id}/reference", **rk)
    async def clear_embodiment_outfit_reference(character_id: str, outfit_id: str):
        svc = _embodiment_service()
        svc.clear_outfit_reference(character_id, outfit_id)
        return svc.get_state(character_id)
