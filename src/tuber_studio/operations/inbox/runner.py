"""Pipeline B runner: independent Inbox Responder (`comment_reply`, `mention`, `own_content`, `dm`)."""

import asyncio
from contextlib import suppress
from contextvars import ContextVar

from ...core.activity import ActivityYield
from ...core.turns import operation_checkpoint
from ...infra.platforms.bilibili.client import BilibiliAccountExpired
from . import comment_events as inbox_comment_events
from .activity_feed import ActivityFeedCollector
from .dm_bridge import DMBridge

INBOX_RUNNER_ACTIVE: ContextVar[bool] = ContextVar("inbox_runner_active", default=False)


class InboxRunner:
    """Coordinate windowed public interaction and independently authorized private messages."""

    def __init__(self, browsing, *, dm_bridge: DMBridge | None = None, activity_feed: ActivityFeedCollector | None = None):
        self.browsing = browsing
        self.dm_bridge = dm_bridge if dm_bridge is not None else DMBridge(browsing)
        self.activity_feed = activity_feed if activity_feed is not None else ActivityFeedCollector(browsing)
        self._poller_task: asyncio.Task | None = None
        self._interaction_task: asyncio.Task | None = None

    @property
    def active(self) -> bool:
        return bool(
            (self._poller_task and not self._poller_task.done())
            or (self._interaction_task and not self._interaction_task.done())
        )

    def start(self) -> None:
        if not self._poller_task or self._poller_task.done():
            self._poller_task = asyncio.create_task(self.notifications_loop())
        if not self._interaction_task or self._interaction_task.done():
            self._interaction_task = asyncio.create_task(self.interaction_loop())

    async def stop(self) -> None:
        tasks = [task for task in (self._poller_task, self._interaction_task) if task is not None]
        self._poller_task = None
        self._interaction_task = None
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    def _pending_events_exist(self) -> bool:
        account_id = str(self.browsing.account or "")
        if not account_id:
            return False
        return bool(
            self.browsing.store.one(
                "SELECT 1 FROM browsing_events WHERE account_id=? AND kind<>'comment_visit' "
                "AND status IN ('received','source_verified','context_ready','reply_deferred') LIMIT 1",
                (account_id,),
            )
        )

    async def poll_notifications_once(self) -> float:
        """Poll notifications, own content comments, and DMs under independent Inbox gate (tolerates Discovery 412)."""
        browsing = self.browsing
        delay = max(1, browsing.effective().get("notification_interval_seconds", 60))
        if not browsing.operations.accepting_work or not browsing.inbox_enabled():
            return float(delay)
        if not browsing.account:
            return float(delay)
        try:
            async with browsing.operations.automatic_work() as admitted:
                if admitted:
                    character = browsing.runtime.character
                    scope = {
                        "account_id": browsing.account,
                        "preview": False,
                        "character_id": character["id"],
                        "character_version": character["version"],
                        "epoch": browsing.operations.policy()["epoch"],
                        "config": browsing.effective() | {"interaction_only": True},
                    }

                    def verify_poll_scope():
                        browsing.check_step(scope)
                        browsing._check_round(scope)

                    checkpoint = operation_checkpoint.set(verify_poll_scope)
                    try:
                        await inbox_comment_events.run_interactions(browsing, scope, {"failures": 0})
                    except ActivityYield:
                        pass
                    except asyncio.CancelledError:
                        if asyncio.current_task().cancelling() or not browsing.operations.draining:
                            raise
                    finally:
                        operation_checkpoint.reset(checkpoint)
        except BilibiliAccountExpired:
            await browsing.handle_auth_loss()
            return float(delay)
        except Exception:
            pass
        for sync, public in ((self.dm_bridge.sync_once, False), (self.activity_feed.sync_once, True)):
            if public and not browsing.operations.autonomous_window_open():
                return float(delay)
            if not browsing.operations.accepting_work or not browsing.inbox_enabled() or not browsing.account:
                return float(delay)
            try:
                result = await sync()
                if result and result.get("polled"):
                    browsing.interactions_changed.set()
            except BilibiliAccountExpired:
                await browsing.handle_auth_loss()
                return float(delay)
            except Exception:
                continue
        report = getattr(browsing.notifications, "last", {}) or {}
        # Fast continuation is only for a successful partial page. A failed
        # read must not cause a one-second loop through every other feed.
        if any(feed.get("error") for feed in (report.get("feeds") or {}).values()):
            return float(delay)
        if not report.get("complete", True):
            return min(float(delay), 1.0)
        return float(delay)

    async def process_interactions_once(self) -> float:
        """Run one local Inbox interaction pass without Discovery batches or `browsing_watch_starts`."""
        browsing = self.browsing
        delay = max(1, browsing.effective().get("notification_interval_seconds", 60))
        if (
            not browsing.operations.accepting_work
            or not browsing.operations.autonomous_window_open()
            or not browsing.operations.permits("interaction")
            or not browsing.inbox_enabled()
            or not browsing.account
            or browsing.operations.draining
        ):
            return float(delay)
        if browsing.has_interactions() or self._pending_events_exist():
            with suppress(Exception):
                token = INBOX_RUNNER_ACTIVE.set(True)
                try:
                    await browsing.run(automatic=True, interaction_only=True, local_interactions=True)
                finally:
                    INBOX_RUNNER_ACTIVE.reset(token)
            with suppress(Exception):
                await self.dm_bridge.sync_once()
        return float(delay)

    async def notifications_loop(self) -> None:
        while not self.browsing.closed:
            self.browsing.notification_schedule.clear()
            delay = await self.poll_notifications_once()
            if self.browsing.closed:
                return
            with suppress(TimeoutError):
                await asyncio.wait_for(self.browsing.notification_schedule.wait(), timeout=delay)

    async def interaction_loop(self) -> None:
        while not self.browsing.closed:
            self.browsing.interactions_changed.clear()
            delay = await self.process_interactions_once()
            if self.browsing.closed:
                return
            with suppress(TimeoutError):
                await asyncio.wait_for(self.browsing.interactions_changed.wait(), timeout=delay)
