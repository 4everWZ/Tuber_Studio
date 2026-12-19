"""Runtime-local control state invalidation for all workbench subscribers."""

import asyncio

from ...core.sse import encode_event


class ControlUpdates:
    def __init__(self):
        self._subscribers: set[asyncio.Queue] = set()

    @classmethod
    def for_runtime(cls, runtime):
        updates = getattr(runtime, "control_updates", None)
        if updates is None:
            updates = runtime.control_updates = cls()
        return updates

    def subscribe(self, queue: asyncio.Queue) -> None:
        self._subscribers.add(queue)

    def unsubscribe(self, queue: asyncio.Queue) -> None:
        self._subscribers.discard(queue)

    async def events(self):
        queue = asyncio.Queue()
        self.subscribe(queue)
        try:
            yield encode_event("ready", {"ok": True})
            while True:
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=15)
                except TimeoutError:
                    yield ": keepalive\n\n"
                    continue
                yield encode_event(event["event"], event["payload"])
        finally:
            self.unsubscribe(queue)

    def notify(
        self,
        *,
        domains: list[str],
        scope: str,
        batch_id: str | None = None,
        action: str = "applied",
        active_overrides: dict | None = None,
    ) -> None:
        event = {
            "event": "control_updated",
            "payload": {
                "domains": list(domains),
                "scope": scope,
                "batch_id": batch_id,
                "action": action,
                "active_overrides": active_overrides or {},
            },
        }
        for queue in self._subscribers:
            queue.put_nowait(event)
