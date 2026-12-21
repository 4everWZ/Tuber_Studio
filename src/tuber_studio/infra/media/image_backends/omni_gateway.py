"""L1 Omni Gateway implementation of the L0 `ImageBackendPlugin` protocol."""

from __future__ import annotations

import asyncio
import base64
import io
import re
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import httpx
from PIL import Image

from ....core.image_plugins import (
    ImageBackendPlugin,
    ImageCapabilities,
    ImageGenerationRequest,
    ImageJobReceipt,
)
from ....core.plugins import PluginHealth, PluginMeta
from ....core.validation import endpoint

_SIZE_RE = re.compile(r"^(\d{3,4})x(\d{3,4})$")
_JOB_ID_RE = re.compile(r"^[0-9a-f]{32}$")
_MIN_EDGE = 256
_MAX_EDGE = 2048
_MAX_RESULT_BYTES = 8 * 1024 * 1024

_STATE_MAP: dict[str, str] = {
    "queued": "queued",
    "running": "running",
    "completed": "succeeded",
    "failed": "failed",
    "cancelled": "cancelled",
    "canceled": "cancelled",
    "cancelling": "cancelled",
}


def parse_image_size(size: str) -> tuple[int, int]:
    """Parse and validate a `WxH` size string within `[256..2048]`."""
    match = _SIZE_RE.fullmatch(str(size or "").strip())
    if not match:
        raise ValueError(f"图片尺寸格式无效: {size!r}")
    width, height = int(match.group(1)), int(match.group(2))
    if not (_MIN_EDGE <= width <= _MAX_EDGE and _MIN_EDGE <= height <= _MAX_EDGE):
        raise ValueError(f"图片尺寸超出允许范围 [{_MIN_EDGE}..{_MAX_EDGE}]: {width}x{height}")
    return width, height


def default_legacy_capabilities() -> ImageCapabilities:
    """Synthesize conservative FLUX.2-klein 1024x1024 capabilities for legacy gateways."""
    return ImageCapabilities(
        backend_id="omni_gateway",
        base_model="FLUX.2-klein",
        revision="",
        supported_sizes=["1024x1024"],
        max_adapters=0,
        adapters=[],
    )


def parse_capabilities_payload(data: dict[str, Any]) -> ImageCapabilities:
    """Parse `GET /v1/images/capabilities` payload (`backend` or `backend_id`)."""
    backend_id = str(data.get("backend") or data.get("backend_id") or "omni_gateway").strip()[:48] or "omni_gateway"
    base_model = str(data.get("base_model") or "FLUX.2-klein").strip() or "FLUX.2-klein"
    revision = str(data.get("revision") or "")
    raw_sizes = data.get("supported_sizes")
    supported_sizes = (
        [str(item).strip() for item in raw_sizes if isinstance(item, str) and _SIZE_RE.fullmatch(item.strip())]
        if isinstance(raw_sizes, list)
        else []
    ) or ["1024x1024"]
    raw_max = data.get("max_adapters", 0)
    max_adapters = max(0, min(4, int(raw_max))) if isinstance(raw_max, int) else 0
    raw_adapters = data.get("adapters")
    adapters = [dict(item) for item in raw_adapters if isinstance(item, dict)] if isinstance(raw_adapters, list) else []
    return ImageCapabilities(
        backend_id=backend_id,
        base_model=base_model,
        revision=revision,
        supported_sizes=supported_sizes,
        max_adapters=max_adapters,
        adapters=adapters,
    )


class OmniGatewayImageBackend:
    """ImageBackendPlugin backed by the workstation Omni Gateway `/v1/images/*` API."""

    meta = PluginMeta(
        id="omni_gateway",
        domain="image_backend",
        name="Omni Gateway Image Backend",
        version="1.0.0",
        description="工作站 Omni 网关异步生图后端（支持 FLUX.2-klein 多尺寸与 LoRA 适配器）",
        capabilities=["text_to_image", "reference_image", "multi_size", "lora_adapters"],
    )

    def __init__(
        self,
        *,
        settings: Any = None,
        client_factory: Callable[[], httpx.AsyncClient] | None = None,
        sync_client_factory: Callable[[], httpx.Client] | None = None,
        cache_ttl_seconds: float = 30.0,
        prepare_resource: Callable | None = None,
    ) -> None:
        self.settings = settings
        self._prepare_resource = prepare_resource
        self._client_factory = client_factory
        self._sync_client_factory = sync_client_factory
        self._cache_ttl_seconds = max(0.0, float(cache_ttl_seconds))
        self._cached_caps: ImageCapabilities | None = None
        self._cached_at: float = 0.0
        self.last_probe_status: str = "unconfigured"
        self.last_probe_error: str | None = None
        self._job_sizes: dict[str, tuple[int, int]] = {}

    def _endpoint_config(self) -> tuple[str, str]:
        if self.settings is None:
            raise ValueError("工作站图片网关未配置")
        key = self.settings.provider_key("omni") if callable(getattr(self.settings, "provider_key", None)) else ""
        if not key:
            raise ValueError("工作站图片网关缺少普通应用凭据")
        omni = (getattr(self.settings, "data", {}) or {}).get("omni") or {}
        base_url = endpoint(str(omni.get("base_url") or ""))
        return base_url, str(key)

    def _async_client(self, *, timeout_seconds: float = 45.0) -> httpx.AsyncClient:
        if self._client_factory is not None:
            return self._client_factory()
        base_url, key = self._endpoint_config()
        return httpx.AsyncClient(
            base_url=base_url,
            headers={"Authorization": f"Bearer {key}"},
            timeout=httpx.Timeout(timeout_seconds, connect=5.0),
            trust_env=False,
            follow_redirects=False,
        )

    def _sync_client(self, *, timeout_seconds: float = 5.0) -> httpx.Client:
        if self._sync_client_factory is not None:
            return self._sync_client_factory()
        base_url, key = self._endpoint_config()
        return httpx.Client(
            base_url=base_url,
            headers={"Authorization": f"Bearer {key}"},
            timeout=httpx.Timeout(timeout_seconds, connect=3.0),
            trust_env=False,
            follow_redirects=False,
        )

    def _record_probe_result(self, response: httpx.Response) -> ImageCapabilities:
        if response.status_code == 404:
            self.last_probe_status = "legacy_fallback"
            self.last_probe_error = None
            return default_legacy_capabilities()
        if response.status_code >= 500:
            self.last_probe_status = "unavailable"
            self.last_probe_error = f"HTTP {response.status_code}"
            return default_legacy_capabilities()
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, dict):
            raise ValueError("工作站能力接口响应须为 JSON 对象")
        self.last_probe_status = "ok"
        self.last_probe_error = None
        return parse_capabilities_payload(payload)

    def _remember_caps(self, caps: ImageCapabilities) -> ImageCapabilities:
        self._cached_caps = caps
        self._cached_at = time.monotonic()
        return caps

    def _fresh_cached_caps(self) -> ImageCapabilities | None:
        if self._cached_caps is None or self._cache_ttl_seconds <= 0.0:
            return None
        if (time.monotonic() - self._cached_at) < self._cache_ttl_seconds:
            return self._cached_caps
        return None

    async def generation_capabilities(self) -> ImageCapabilities:
        """Never silently drop an adapter because a dormant worker has no snapshot."""
        if self.last_probe_status == "ok" and (cached := self._fresh_cached_caps()) is not None:
            return cached
        async with self._async_client(timeout_seconds=5.0) as client:
            response = await client.get("images/capabilities")
            if response.status_code == 503 and response.headers.get("X-Omni-Lifecycle") in {"cold", "starting"}:
                if not self._prepare_resource:
                    response.raise_for_status()
                await self._prepare_resource(client, "images")
                response = await client.get("images/capabilities")
            if response.status_code != 404:
                response.raise_for_status()
            return self._remember_caps(self._record_probe_result(response))

    async def acapabilities(self, *, force_refresh: bool = False) -> ImageCapabilities:
        """Asynchronously query `/v1/images/capabilities` with 404/offline fallback."""
        if not force_refresh and (cached := self._fresh_cached_caps()) is not None:
            return cached
        try:
            async with self._async_client(timeout_seconds=5.0) as client:
                response = await client.get("images/capabilities")
            return self._remember_caps(self._record_probe_result(response))
        except ValueError as exc:
            self.last_probe_status = "unconfigured"
            self.last_probe_error = str(exc)
            return default_legacy_capabilities()
        except (httpx.HTTPError, TypeError) as exc:
            self.last_probe_status = "unavailable"
            self.last_probe_error = f"{type(exc).__name__}: {exc}"
            return default_legacy_capabilities()

    def capabilities(self) -> ImageCapabilities:
        """Synchronously resolve backend capabilities (protocol method)."""
        if (cached := self._fresh_cached_caps()) is not None:
            return cached
        if self._sync_client_factory is not None or self._client_factory is None:
            try:
                with self._sync_client(timeout_seconds=5.0) as client:
                    response = client.get("images/capabilities")
                return self._remember_caps(self._record_probe_result(response))
            except ValueError as exc:
                self.last_probe_status = "unconfigured"
                self.last_probe_error = str(exc)
                return default_legacy_capabilities()
            except (httpx.HTTPError, TypeError) as exc:
                self.last_probe_status = "unavailable"
                self.last_probe_error = f"{type(exc).__name__}: {exc}"
                return default_legacy_capabilities()

        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return asyncio.run(self.acapabilities())
        with ThreadPoolExecutor(max_workers=1) as pool:
            return pool.submit(asyncio.run, self.acapabilities()).result(timeout=10.0)

    def _remember_job_size(self, job_id: str, width: int, height: int) -> None:
        if len(self._job_sizes) >= 256:
            self._job_sizes.pop(next(iter(self._job_sizes)))
        self._job_sizes[job_id] = (width, height)

    async def submit_job(self, req: ImageGenerationRequest) -> ImageJobReceipt:
        """Submit an image generation job to `/v1/images/jobs`."""
        width, height = parse_image_size(req.size)
        payload: dict[str, Any] = {"prompt": req.prompt}
        if req.negative_prompt:
            payload["negative_prompt"] = req.negative_prompt
        if req.seed is not None:
            payload["seed"] = int(req.seed)

        ref_b64 = req.extra.get("reference_image_base64")
        if not ref_b64 and isinstance(req.extra.get("reference_image_bytes"), (bytes, bytearray)):
            ref_b64 = base64.b64encode(bytes(req.extra["reference_image_bytes"])).decode("ascii")
        if isinstance(ref_b64, str) and ref_b64:
            payload["reference_image_base64"] = ref_b64

        include_size = req.extra.get("include_size", True)
        if include_size and (width != 1024 or height != 1024 or self.last_probe_status != "legacy_fallback"):
            payload["width"] = width
            payload["height"] = height
        if req.adapters:
            payload["adapters"] = [
                {"id": adapter.id, "scale": float(adapter.scale)} for adapter in req.adapters
            ]

        async with self._async_client(timeout_seconds=45.0) as client:
            async with asyncio.timeout(1200):
                while True:
                    response = await client.post("images/jobs", json=payload)
                    if response.status_code != 429:
                        response.raise_for_status()
                        break
                    delay = response.headers.get("Retry-After", "1")
                    await asyncio.sleep(max(1, int(delay)) if delay.isdecimal() else 1)

        data = response.json()
        job_id = str(data.get("id") or "")
        if response.status_code != 202 or not _JOB_ID_RE.fullmatch(job_id):
            raise ValueError("工作站未返回有效图片任务回执")
        self._remember_job_size(job_id, width, height)
        return ImageJobReceipt(
            job_id=job_id,
            backend_id=self.meta.id,
            status="queued",
            metadata={
                "width": int(data.get("width") or width),
                "height": int(data.get("height") or height),
                "adapters_used": list(data.get("adapters_used") or []),
            },
        )

    async def poll_job(self, job_id: str) -> ImageJobReceipt:
        """Poll `GET /v1/images/jobs/{job_id}` and normalize receipt status."""
        async with self._async_client(timeout_seconds=45.0) as client:
            response = await client.get(f"images/jobs/{job_id}")
            response.raise_for_status()
            remote = response.json()

        raw_state = str(remote.get("state") or "queued")
        mapped_status = _STATE_MAP.get(raw_state, "failed")
        width = int(remote.get("width") or 1024)
        height = int(remote.get("height") or 1024)
        if _MIN_EDGE <= width <= _MAX_EDGE and _MIN_EDGE <= height <= _MAX_EDGE:
            self._remember_job_size(job_id, width, height)
        return ImageJobReceipt(
            job_id=job_id,
            backend_id=self.meta.id,
            status=mapped_status,  # type: ignore[arg-type]
            updated_at=time.time(),
            error=str(remote["error"])[:240] if remote.get("error") else None,
            mime_type="image/png" if mapped_status == "succeeded" else None,
            metadata={
                "state": raw_state,
                "seed": remote.get("seed"),
                "timing": remote.get("timing"),
                "model": remote.get("model") or "",
                "revision": remote.get("revision") or "",
                "width": width,
                "height": height,
                "adapters_used": list(remote.get("adapters_used") or []),
            },
        )

    async def fetch_result(self, job_id: str) -> bytes:
        """Fetch and validate PNG result bytes from `/v1/images/jobs/{job_id}/result`."""
        expected_size = self._job_sizes.get(job_id)
        async with self._async_client(timeout_seconds=120.0) as client:
            async with client.stream("GET", f"images/jobs/{job_id}/result") as response:
                response.raise_for_status()
                if response.headers.get("content-type", "").partition(";")[0] != "image/png":
                    raise ValueError("工作站图片结果格式不符")
                data = bytearray()
                async for part in response.aiter_bytes():
                    data.extend(part)
                    if len(data) > _MAX_RESULT_BYTES:
                        raise ValueError("图片工件过大")

        with Image.open(io.BytesIO(data)) as image:
            frames = getattr(image, "n_frames", 1)
            valid_bounds = _MIN_EDGE <= image.width <= _MAX_EDGE and _MIN_EDGE <= image.height <= _MAX_EDGE
            size_matches = expected_size is None or image.size == expected_size
            if image.format != "PNG" or frames != 1 or not valid_bounds or not size_matches:
                raise ValueError("图片工件尺寸或格式不符")
            image.load()
        return bytes(data)

    async def cancel_job(self, job_id: str) -> bool | ImageJobReceipt:
        """Request best-effort cancellation when supported by the gateway."""
        try:
            async with self._async_client(timeout_seconds=15.0) as client:
                response = await client.post(f"images/jobs/{job_id}/cancel")
                if response.status_code in {404, 405}:
                    return False
                response.raise_for_status()
                return True
        except httpx.HTTPError:
            return False

    def health(self) -> PluginHealth:
        """Report current gateway configuration and capability probe health."""
        has_client = self._client_factory is not None or self._sync_client_factory is not None
        if not has_client:
            try:
                self._endpoint_config()
            except ValueError as exc:
                return PluginHealth(
                    plugin_id=self.meta.id,
                    domain="image_backend",
                    enabled=True,
                    status="degraded",
                    reason="unconfigured",
                    last_error=str(exc),
                )
        if self.last_probe_status == "unavailable":
            return PluginHealth(
                plugin_id=self.meta.id,
                domain="image_backend",
                enabled=True,
                status="degraded",
                reason="gateway_unavailable",
                last_error=self.last_probe_error,
            )
        return PluginHealth(
            plugin_id=self.meta.id,
            domain="image_backend",
            enabled=True,
            status="ready",
            reason=self.last_probe_status if self.last_probe_status == "legacy_fallback" else "",
        )


assert isinstance(OmniGatewayImageBackend(), ImageBackendPlugin)

__all__ = [
    "OmniGatewayImageBackend",
    "default_legacy_capabilities",
    "parse_capabilities_payload",
    "parse_image_size",
]
