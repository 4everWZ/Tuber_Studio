"""Unit tests for L1 OmniGatewayImageBackend, multi-size validation, and plugin wiring."""

from __future__ import annotations

import io
import json
from types import SimpleNamespace

import httpx
import pytest
from PIL import Image

from tuber_studio.app.plugin_wiring import build_runtime_plugin_hub
from tuber_studio.core.image_plugins import (
    AdapterRef,
    ImageBackendPlugin,
    ImageGenerationRequest,
)
from tuber_studio.infra.media.image_backends import OmniGatewayImageBackend
from tuber_studio.persona.assets.workstation_images import (
    ImageBrief,
    image_payload,
    parse_size,
    result_png,
    size_for_aspect_ratio,
)


def _png_bytes(size: tuple[int, int] = (1024, 1024), color: str = "royalblue") -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="PNG")
    return buf.getvalue()


@pytest.mark.parametrize("kind", ["scene", "reaction"])
def test_pose_survives_custom_outfit_and_plugin_roundtrip(kind):
    brief = ImageBrief(variant="mature", kind=kind, prompt="自然坐着吃饭")
    prompt = image_payload(brief, b"ref", character_id="demo", outfit_guidance="a" * 5000, trigger_words=["token"])["prompt"]
    assert prompt.startswith("token, ")
    assert len(prompt) <= 4000
    assert "natural, balanced pose" in prompt
    assert "no inward knee collapse" in prompt and "no inward-pointing toes" in prompt
    assert ImageGenerationRequest(prompt=prompt).prompt == prompt


def test_workstation_images_multi_size_payload_and_validation() -> None:
    brief = ImageBrief(variant="mature", kind="scene", prompt="站在海边灯塔旁")
    legacy_payload = image_payload(brief, b"ref-bytes", character_id="whale")
    assert set(legacy_payload.keys()) == {"prompt", "reference_image_base64"}

    lora_payload = image_payload(
        brief,
        None,
        character_id="whale",
        adapters=[{"id": "whale_mature", "scale": 0.9}],
        width=896,
        height=1152,
        trigger_words=["whale_mature", "fin_ears"],
    )
    assert "reference_image_base64" not in lora_payload
    assert lora_payload["width"] == 896
    assert lora_payload["height"] == 1152
    assert lora_payload["adapters"] == [{"id": "whale_mature", "scale": 0.9}]
    assert lora_payload["prompt"].startswith("whale_mature, fin_ears, ")

    assert parse_size("896x1152") == (896, 1152)
    assert size_for_aspect_ratio("3:4", ["1024x1024", "896x1152", "1344x768"]) == (896, 1152)
    assert size_for_aspect_ratio("16:9", ["1024x1024", "896x1152", "1344x768"]) == (1344, 768)
    assert size_for_aspect_ratio("3:4", ["1024x1024"]) == (1024, 1024)

    with pytest.raises(ValueError):
        image_payload(brief, b"ref", character_id="whale", width=896)
    with pytest.raises(ValueError):
        image_payload(brief, b"ref", character_id="whale", width=128, height=128)
    with pytest.raises(ValueError):
        image_payload(brief, b"ref", character_id="whale", adapters=[{"id": "bad", "scale": 2.0}])


async def test_result_png_accepts_flexible_sizes_and_enforces_expected_dimensions() -> None:
    portrait = _png_bytes((896, 1152))
    tiny = _png_bytes((128, 128))

    def handler(request: httpx.Request) -> httpx.Response:
        if "tiny" in request.url.path:
            return httpx.Response(200, content=tiny, headers={"content-type": "image/png"})
        return httpx.Response(200, content=portrait, headers={"content-type": "image/png"})

    async with httpx.AsyncClient(
        base_url="http://gateway/v1/", transport=httpx.MockTransport(handler)
    ) as client:
        assert await result_png(client, "job1") == portrait
        assert await result_png(client, "job1", expected_width=896, expected_height=1152) == portrait
        with pytest.raises(ValueError, match="尺寸或格式"):
            await result_png(client, "job1", expected_width=1024, expected_height=1024)
        with pytest.raises(ValueError, match="尺寸或格式"):
            await result_png(client, "tiny")


async def test_omni_gateway_capabilities_parses_backend_key_and_legacy_404_fallback() -> None:
    caps_payload = {
        "backend": "flux2_klein",
        "base_model": "FLUX.2-klein",
        "revision": "rev-abc",
        "default_size": "1024x1024",
        "supported_sizes": ["1024x1024", "1344x768", "768x1344", "896x1152", "1152x896"],
        "supports_reference_image": True,
        "max_adapters": 2,
        "scale_range": {"min_exclusive": 0.0, "max": 1.5},
        "adapters": [
            {
                "id": "whale_q_maid",
                "base_model": "FLUX.2-klein",
                "weights_file": "weights.safetensors",
                "revision": "sha256:111",
                "default_scale": 0.85,
                "supports_reference_image": True,
                "trigger_words": ["whale_chibi", "maid_dress"],
                "recommended_sizes": ["1024x1024"],
                "notes": "Q版女仆",
                "compatible": True,
            }
        ],
    }

    def ok_transport(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/images/capabilities"):
            return httpx.Response(200, json=caps_payload)
        return httpx.Response(404)

    backend = OmniGatewayImageBackend(
        client_factory=lambda: httpx.AsyncClient(
            base_url="http://gateway/v1/", transport=httpx.MockTransport(ok_transport)
        ),
        cache_ttl_seconds=0.0,
    )
    assert isinstance(backend, ImageBackendPlugin)
    caps = await backend.acapabilities()
    assert caps.backend_id == "flux2_klein"
    assert caps.base_model == "FLUX.2-klein"
    assert caps.max_adapters == 2
    assert "896x1152" in caps.supported_sizes
    assert len(caps.adapters) == 1
    assert caps.adapters[0]["id"] == "whale_q_maid"
    assert backend.health().status == "ready"
    # Sync capabilities() also works inside an active event loop.
    assert backend.capabilities().backend_id == "flux2_klein"

    # Legacy gateway returning 404 synthesizes conservative FLUX.2-klein 1024x1024 zero-adapter caps.
    legacy_backend = OmniGatewayImageBackend(
        client_factory=lambda: httpx.AsyncClient(
            base_url="http://gateway/v1/",
            transport=httpx.MockTransport(lambda _req: httpx.Response(404)),
        ),
        cache_ttl_seconds=0.0,
    )
    legacy_caps = await legacy_backend.acapabilities()
    assert legacy_caps.backend_id == "omni_gateway"
    assert legacy_caps.base_model == "FLUX.2-klein"
    assert legacy_caps.supported_sizes == ["1024x1024"]
    assert legacy_caps.max_adapters == 0
    assert legacy_caps.adapters == []
    assert legacy_backend.last_probe_status == "legacy_fallback"
    assert legacy_backend.health().status == "ready"

    # Gateway 503 / transport errors degrade gracefully without crashing.
    down_backend = OmniGatewayImageBackend(
        client_factory=lambda: httpx.AsyncClient(
            base_url="http://gateway/v1/",
            transport=httpx.MockTransport(lambda _req: httpx.Response(503)),
        ),
        cache_ttl_seconds=0.0,
    )
    down_caps = await down_backend.acapabilities()
    assert down_caps.adapters == []
    assert down_backend.last_probe_status == "unavailable"
    assert down_backend.health().status == "degraded"


async def test_omni_gateway_submit_poll_fetch_with_adapters_and_multisize() -> None:
    posted: list[dict] = []
    portrait = _png_bytes((896, 1152))
    job_id = "a" * 32

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path.endswith("/images/jobs"):
            posted.append(json.loads(request.content))
            return httpx.Response(202, json={"id": job_id, "width": 896, "height": 1152})
        if request.method == "GET" and request.url.path.endswith(f"/images/jobs/{job_id}"):
            return httpx.Response(
                200,
                json={
                    "state": "completed",
                    "seed": 42,
                    "model": "FLUX.2-klein",
                    "revision": "rev1",
                    "width": 896,
                    "height": 1152,
                    "adapters_used": [{"id": "whale_mature", "scale": 0.85, "revision": "sha256:abc"}],
                },
            )
        if request.method == "GET" and request.url.path.endswith(f"/images/jobs/{job_id}/result"):
            return httpx.Response(200, content=portrait, headers={"content-type": "image/png"})
        return httpx.Response(404)

    backend = OmniGatewayImageBackend(
        client_factory=lambda: httpx.AsyncClient(
            base_url="http://gateway/v1/", transport=httpx.MockTransport(handler)
        )
    )
    req = ImageGenerationRequest(
        prompt="whale_mature, standing by the pier",
        size="896x1152",
        aspect_ratio="3:4",
        adapters=[AdapterRef(id="whale_mature", scale=0.85)],
        seed=42,
    )
    submitted = await backend.submit_job(req)
    assert submitted.job_id == job_id
    assert "no inward knee collapse" in posted[0]["prompt"]
    assert "no inward-pointing toes" in posted[0]["prompt"]
    assert posted[0]["width"] == 896 and posted[0]["height"] == 1152
    assert posted[0]["adapters"] == [{"id": "whale_mature", "scale": 0.85}]

    polled = await backend.poll_job(job_id)
    assert polled.status == "succeeded"
    assert polled.metadata["adapters_used"] == [{"id": "whale_mature", "scale": 0.85, "revision": "sha256:abc"}]

    fetched = await backend.fetch_result(job_id)
    assert fetched == portrait


def test_plugin_wiring_registers_omni_gateway_image_backend(settings, store) -> None:
    op_images = SimpleNamespace(plugins=None)
    rt = SimpleNamespace(settings=settings, store=store, operation_images=op_images)
    hub = build_runtime_plugin_hub(rt)
    reg = hub.get_registry("image_backend")
    assert reg is not None
    plugin = reg.get("omni_gateway")
    assert isinstance(plugin, ImageBackendPlugin)
    assert op_images.plugins is hub
