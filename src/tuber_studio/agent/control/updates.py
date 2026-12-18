"""Runtime-local control state invalidation for all workbench subscribers."""

import asyncio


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
