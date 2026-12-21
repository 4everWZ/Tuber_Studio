"""Hold a renewable text lease while Studio is scheduled, independently from request admission."""
import asyncio
import logging
import time
from uuid import uuid4

import httpx

from .http_api import api_client

log = logging.getLogger(__name__)


class ScheduledTextLease:
    """One owner per Runtime. A lost renewal cannot pin the shared service indefinitely."""

    def __init__(self, runtime):
        self.runtime = runtime
        self._client_id = f"studio-{uuid4().hex}"
        self._binding = None
        self._next = 0.0
        self.state = "idle"

    def _desired(self):
        operations = self.runtime.operations
        if not operations.accepting_work or not operations.autonomous_window_open():
            return None
        settings = self.runtime.settings
        key = settings.provider_key("omni")
        if not key:
            return None
        return settings.data["omni"]["base_url"], key

    async def release(self):
        binding, self._binding = self._binding, None
        self._next = 0.0
        self.state = "idle"
        if binding:
            try:
                async with api_client({"base_url": binding[0]}, binding[1]) as client:
                    response = await client.delete(f"lifecycle/leases/{self._client_id}", timeout=5)
                    response.raise_for_status()
            except (httpx.HTTPError, ValueError):
                log.warning("Text lease release unconfirmed, awaiting expiry")

    async def reconcile(self):
        binding = self._desired()
        if self._binding and binding != self._binding:
            await self.release()
        if not binding or time.monotonic() < self._next:
            return
        self._binding = binding
        self.state = "starting" if self.state != "ready" else "ready"
        async with api_client({"base_url": binding[0]}, binding[1]) as client:
            response = await client.post(
                "lifecycle/leases",
                json={"client_id": self._client_id, "resources": ["llm"], "ttl_seconds": 120},
                timeout=httpx.Timeout(915, connect=5),
            )
            if response.status_code in (404, 405):
                self.state = "unsupported"
            else:
                response.raise_for_status()
                result = response.json()
                self.state = "ready" if result.get("enabled") else "unsupported"
        if self._desired() != binding:
            await self.release()
        else:
            self._next = time.monotonic() + (45 if self.state == "ready" else 300)

    async def run(self):
        try:
            while True:
                try:
                    await self.reconcile()
                except (httpx.HTTPError, ValueError, TypeError, AttributeError):
                    if self.state != "unavailable":
                        log.warning("Scheduled text lease unavailable, retrying")
                    self.state = "unavailable"
                    self._next = time.monotonic() + 15
                await asyncio.sleep(5)
        finally:
            await self.release()
