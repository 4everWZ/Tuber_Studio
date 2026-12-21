"""Operator-configured HTTP endpoints; credentials never become model input."""

import asyncio
import ipaddress
import json
from urllib.parse import urlsplit
from uuid import uuid4

import httpx

from ...core.errors import ContextWindowExceeded
from ...core.turns import check_model_request
from ...core.validation import _TAILSCALE_NETWORKS, endpoint


class InferenceQueueBusy(RuntimeError):
    """The shared gateway rejected the request before sending it to the engine."""

    def __init__(self, retry_after):
        self.retry_after = retry_after
        super().__init__("等待共享推理网关准入")


class InferenceBudgetExceeded(ValueError):
    """This request cannot fit even when the gateway is idle."""


class InferenceTransport(httpx.AsyncHTTPTransport):
    """Reconnect before delivery, and replay safe inference reads before headers."""

    retry_delays = (0.5, 1.5, 3.0)

    async def handle_async_request(self, request):
        replayable = request.method in {"GET", "HEAD"} or (
            request.method == "POST" and request.url.path.endswith(("/chat/prompt_tokens", "/responses/prompt_tokens"))
        )
        for delay in (*self.retry_delays, None):
            try:
                response = await super().handle_async_request(request)
            except (httpx.ConnectError, httpx.ConnectTimeout):
                if delay is None:
                    raise
            except (httpx.ReadError, httpx.ReadTimeout, httpx.WriteError, httpx.WriteTimeout, httpx.RemoteProtocolError):
                if delay is None or not replayable:
                    raise
            else:
                if delay is None or not replayable or response.status_code not in {502, 504}:
                    return response
                await response.aclose()
            await asyncio.sleep(delay)


def inference_transport(base_url, *, remote=False):
    host = urlsplit(base_url).hostname or ""
    try:
        address = ipaddress.ip_address(host)
        tailnet = any(address in network for network in _TAILSCALE_NETWORKS)
    except ValueError:
        tailnet = host.rstrip(".").endswith(".ts.net")
    if remote or tailnet:
        return InferenceTransport(trust_env=False)
    return None


def api_client(config, api_key=None):
    base_url = endpoint(config["base_url"])
    transport = inference_transport(base_url)
    return httpx.AsyncClient(
        base_url=base_url,
        headers={"Authorization": "Bearer " + api_key} if api_key else {},
        timeout=httpx.Timeout(config.get("timeout_seconds", 40), connect=5),
        trust_env=False,
        follow_redirects=False,
        **({"transport": transport} if transport else {}),
    )


async def _bounded_body(response, limit):
    data = bytearray()
    async for chunk in response.aiter_bytes():
        data.extend(chunk)
        if len(data) > limit:
            raise ValueError("API响应超过允许大小")
    return bytes(data)


async def check_response_status(response):
    if response.status_code in {400, 429}:
        try:
            error = json.loads(await _bounded_body(response, 2_000_000)).get("error", {})
        except (ValueError, AttributeError):
            error = {}
        code = error.get("code") if isinstance(error, dict) else None
        if response.status_code == 400:
            if code in ("context_length_exceeded", "context_window_exceeded"):
                raise ContextWindowExceeded("API报告上下文超窗；保留原始记录")
            if code == "request_budget_exceeded":
                raise InferenceBudgetExceeded("请求超过推理服务准入预算；请调整输入或输出额度")
        if response.status_code == 429 and code == "gateway_busy":
            value = response.headers.get("Retry-After", "1")
            seconds = int(value) if value.isascii() and value.isdecimal() and len(value) < 10 else 1
            raise InferenceQueueBusy(max(1, seconds))
    response.raise_for_status()


async def response_bytes(client, method, path, *, payload=None, timeout=None, limit=2_000_000):
    if method == "POST" and path.endswith("/prompt_tokens"):
        check_model_request()
    options = {"json": payload} if payload is not None else {}
    if timeout is not None:
        options["timeout"] = timeout
    async with client.stream(method, path, **options) as response:
        await check_response_status(response)
        return await _bounded_body(response, limit)


async def response_json(client, method, path, *, payload=None, timeout=None):
    raw = await response_bytes(client, method, path, payload=payload, timeout=timeout)
    try:
        data = json.loads(raw)
    except (ValueError, UnicodeError):
        raise ValueError("API未返回有效JSON") from None
    if not isinstance(data, dict):
        raise ValueError("API响应须为JSON对象")
    return data


class ColdService(ValueError):
    """Authenticated discovery found an intentionally idle or starting service."""


async def prepare_media_service(client, resource):
    """Separate startup time from the inference or short-lived browser ticket deadline."""
    response = await client.get("lifecycle", timeout=5)
    if response.status_code in (404, 405, 501):
        return
    response.raise_for_status()
    try:
        body = response.json()
    except ValueError:
        return  # legacy gateway serving a landing page for unknown routes
    if isinstance(body, dict) and body.get("enabled") is True:
        await prepare_cold_service(client, resource)


async def prepare_cold_service(client, resource):
    """A short lease only bridges discovery to the first real request."""
    check_model_request()
    result = await response_json(
        client, "POST", "lifecycle/leases",
        payload={"client_id": "prepare-" + uuid4().hex, "resources": [resource], "ttl_seconds": 5},
        timeout=httpx.Timeout(915, connect=5),
    )
    if not result.get("enabled"):
        raise ValueError("推理服务未开启按需启动")


async def inference_model_card(client, model, *, for_generation=False):
    try:
        data = await response_json(client, "GET", "models", timeout=5)
    except httpx.HTTPStatusError as error:
        response = error.response
        if not (response.status_code == 503
                and response.headers.get("X-Omni-Lifecycle") in {"cold", "starting"}):
            raise
        if not for_generation:
            state = response.headers["X-Omni-Lifecycle"]
            raise ColdService("推理服务正在启动" if state == "starting" else "推理服务已休眠，使用时自动启动") from None
        path = client.base_url.path.rstrip("/")
        await prepare_cold_service(client, "llm" if path.endswith("/llm/v1") else "omni")
        data = await response_json(client, "GET", "models", timeout=5)
    rows = data.get("data")
    for row in rows if isinstance(rows, list) else ():
        if isinstance(row, dict) and row.get("id") == model:
            return row
    raise ValueError("API模型列表未包含配置的模型ID")


async def models_health(client, model):
    await inference_model_card(client, model)
    return {"available": True, "detail": "API模型可达；未执行生成或容量实测"}
