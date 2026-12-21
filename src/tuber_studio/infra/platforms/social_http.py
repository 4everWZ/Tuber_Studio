"""HTTPS transport shared by first-party chat clients."""

from __future__ import annotations

import asyncio
from collections.abc import Callable

import httpx


class TransportError(ValueError):
    """No definitive response. After a write boundary this is never retryable."""


class SocialHTTP:
    def __init__(self, transport: httpx.AsyncBaseTransport | None = None):
        self.transport = transport

    async def request(
        self,
        method: str,
        url: str,
        *,
        headers: dict | None = None,
        params: dict | None = None,
        data: dict | None = None,
        form: dict | None = None,
        files: dict | None = None,
        timeout: float = 10,
        before_send: Callable[[], None] | None = None,
    ) -> tuple[int, dict]:
        # The iLink status URL contains the QR ticket and sometimes a PIN.
        # The transport API avoids client-level URL logging and redirect handling.
        if form is not None or files is not None:
            request = httpx.Request(method, url, headers=headers, params=params, data=form, files=files)
        else:
            request = httpx.Request(method, url, headers=headers, params=params, json=data)
        async with self.transport or httpx.AsyncHTTPTransport(trust_env=False) as transport:
            if before_send is not None:
                before_send()
            try:
                async with asyncio.timeout(timeout):
                    response = await transport.handle_async_request(request)
                    try:
                        await response.aread()
                        body = response.json()
                    finally:
                        await response.aclose()
            except (httpx.HTTPError, TimeoutError, ValueError):
                raise TransportError("渠道请求失败或响应无法解析") from None
        if not isinstance(body, dict):
            raise TransportError("渠道响应格式错误")
        return response.status_code, body


def required(data: dict, key: str) -> str:
    value = data.get(key)
    if not isinstance(value, str) or not value or value.strip() != value:
        raise ValueError("渠道缺少必要字段")
    return value


async def download_media(transport, url: str, *, limit: int) -> bytes:
    """Fetch a plugin-validated CDN URL without bot credentials, logging or redirects."""
    request = httpx.Request("GET", url, headers={"Accept-Encoding": "identity"})
    try:
        async with transport or httpx.AsyncHTTPTransport(trust_env=False) as client:
            async with asyncio.timeout(15):
                response = await client.handle_async_request(request)
                try:
                    if (
                        response.status_code != 200
                        or response.headers.get("content-encoding", "identity").lower() != "identity"
                    ):
                        raise TransportError("媒体下载失败")
                    if not 0 <= int(response.headers.get("content-length", "0")) <= limit:
                        raise TransportError("媒体超过大小限制")
                    if response.is_stream_consumed:
                        data = response.content
                    else:
                        data = bytearray()
                        async for chunk in response.aiter_raw():
                            if len(data) + len(chunk) > limit:
                                raise TransportError("媒体超过大小限制")
                            data.extend(chunk)
                    if not 0 < len(data) <= limit:
                        raise TransportError("媒体大小不符合要求")
                    return bytes(data)
                finally:
                    await response.aclose()
    except (httpx.HTTPError, TimeoutError):
        raise TransportError("媒体下载失败") from None
