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
        timeout: float = 10,
        before_send: Callable[[], None] | None = None,
    ) -> tuple[int, dict]:
        # The iLink status URL contains the QR ticket and sometimes a PIN.
        # The transport API avoids client-level URL logging and redirect handling.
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
