"""Application lifecycle and single-use owner plans for transactional history plugins."""

import asyncio
import json
import secrets
import sqlite3
import time
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

from ..core.history_storage import (
    MAX_BLOCK_BYTES,
    ArchiveCounts,
    HistoryItem,
    HistoryPreview,
    HistoryResult,
    HistoryStatus,
)
from ..core.storage_accounting import optional_space, page_usage

HOT_DAYS = 7
_HOT_SECONDS = HOT_DAYS * 86400
_PLAN_TTL = 300
_INTERVAL = 300
_LIMIT = 1024
_COUNTS = {"archive": "eligible", "restore": "archived", "prune": "prunable"}


@dataclass(frozen=True)
class _Plan:
    domain: str
    action: str
    session: bytes
    expires: float
    cutoff: float
    count: int
    marker: tuple | None
    generation: int
    retention_days: int
    retention_revision: int


def _connect(path, *, readonly=False):
    # Owned by the running app. Never share the request connection or its
    # transaction with a worker. Close the handle before yielding to another batch.
    db = sqlite3.connect(path.as_uri() + ("?mode=ro" if readonly else "?mode=rw"), uri=True, timeout=1)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys=ON")
    return db


def _measure(path, plugin, cutoff, pruning):
    with closing(_connect(path, readonly=True)) as db:
        db.execute("BEGIN")
        counts = ArchiveCounts.model_validate(plugin.stats(db, cutoff))
        marker = plugin.prune_marker(db, cutoff) if pruning and counts.prunable else None
        return counts, marker


def _write(path, plugin, action, cutoff, limit, marker):
    with closing(_connect(path)) as db, db:
        # A scan with no cold candidates must not take the writer lock.
        # A concurrent WAL change invalidates promotion, rolling back this batch.
        db.execute("BEGIN" if action == "archive" else "BEGIN IMMEDIATE")
        if action == "prune" and (not marker or marker != plugin.prune_marker(db, cutoff)):
            raise ValueError("清理范围已改变")
        n = plugin.process(db, action, cutoff, limit)
        if type(n) is not int or not 0 <= n <= limit:
            raise ValueError("维护结果无效")
        return n


def _automatic_prune(path, plugin, cutoff, limit, generation, days, revision):
    with closing(_connect(path)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        def setting(key):
            row = db.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
            return json.loads(row[0]) if row else {}
        registry = setting("plugin_registry_state:history_storage")
        identity = plugin.meta.id
        retention = setting("history_auto_prune").get(identity, {})
        if not retention.get("enabled") or retention.get("days") != days or retention.get("revision", 0) != revision:
            return 0
        if registry.get("generations", {}).get(identity, 0) != generation or not registry.get(
            "enabled_overrides", {}).get(identity, plugin.meta.default_enabled):
            return 0
        count = plugin.process(db, "prune", cutoff, limit)
        if type(count) is not int or not 0 <= count <= limit:
            raise ValueError("维护结果无效")
        return count


def _sizes(store, path):
    size = store.one("PRAGMA page_size")["page_size"]
    free = store.one("PRAGMA freelist_count")["freelist_count"]

    def length(file):
        try:
            return file.stat().st_size
        except FileNotFoundError:
            return 0

    return dict(database_bytes=length(path), reusable_bytes=free * size, wal_bytes=length(Path(str(path) + "-wal")))


class HistoryStorage:
    def __init__(self, store, path, registry, *, is_active):
        self.is_active = is_active
        self.store = store
        self.path = path.resolve()
        self.registry = registry
        self.plans = {}
        self.busy = False
        self.error = None
        self._worker = None
        self._restore_until = self.store.get("history_restore_until", {})
        self.last_run = self.store.get("history_last_run")
        self._blocked = set()
        for meta in self.registry.list_meta():
            plugin = self.registry.get(meta.id)
            with self.store.db:
                self.store.db.execute("BEGIN IMMEDIATE")
                result = self.registry.run_isolated(meta.id, plugin.setup, self.store.db, timeout_seconds=None)
                if not result.ok:
                    self.store.db.rollback()
                    self._blocked.add(meta.id)

    async def _call(self, plugin, fn, *args):
        # A timeout must never abandon a writer that could commit after a failed response.
        work = asyncio.create_task(self.registry.arun_isolated(
            plugin.meta.id, fn, self.path, plugin, *args, timeout_seconds=None,
        ))
        try:
            result = await asyncio.shield(work)
        except asyncio.CancelledError:
            await work
            raise
        if not result.ok:
            raise ValueError("历史存储操作失败，请重新预览并检查插件状态")
        return result.result

    def _require(self, domain):
        plugin = self.registry.get(domain)
        if not plugin or domain in self._blocked or not self.registry.is_enabled(domain):
            raise ValueError("存储插件不可用")
        return plugin

    def _retention(self, domain):
        return self.store.get("history_auto_prune", {}).get(domain, {"enabled": False, "days": HOT_DAYS})

    async def status(self):
        items = []
        for meta in self.registry.list_meta():
            retention = self._retention(meta.id)
            cutoff = time.time() - retention["days"] * 86400
            try:
                counts, _ = await self._call(self._require(meta.id), _measure, cutoff, False)
                error = None
            except ValueError as exc:
                counts = ArchiveCounts(eligible=0, archived=0, original_bytes=0, stored_bytes=0, prunable=0)
                error = str(exc)
            supported = bool(getattr(self.registry.get(meta.id), "supports_automatic_prune", False))
            items.append(HistoryItem(id=meta.id, name=meta.name, error=error, **counts.model_dump(),
                                     supports_automatic_prune=supported,
                                     automatic_prune=supported and retention["enabled"],
                                     retention_days=retention["days"] if supported else None))
        return HistoryStatus(
            allocated_pages=await asyncio.to_thread(page_usage, self.path),
            **_sizes(self.store, self.path), items=items, last_run=self.last_run, busy=self.busy,
            hot_days=HOT_DAYS, automatic=bool(self.registry.enabled_plugins()), error=self.error,
        )

    async def preview(self, request, session):
        plugin = self._require(request.domain)
        now = time.time()
        retention = self._retention(request.domain)
        cutoff = now - retention["days"] * 86400
        action = request.action
        if action in {"enable_prune", "disable_prune"}:
            if not getattr(plugin, "supports_automatic_prune", False):
                raise ValueError("该存储域不支持自动到期清理")
            count, marker = 1, None
            days = request.retention_days or retention["days"]
            description = (f"启用后，后台按已确认淘汰时间自动分批永久清理满 {days} 天的压缩正文。" if action == "enable_prune"
                           else "停止此存储域后续自动清理，保留尚未清理的历史。")
        else:
            counts, marker = await self._call(plugin, _measure, cutoff, action == "prune")
            count = getattr(counts, _COUNTS[action])
        if action == "prune":
            if not marker or not count:
                raise ValueError("该域没有可安全清理的重复明细")
            description = plugin.prune_description
            if getattr(plugin, "supports_automatic_prune", False):
                description += f" 当前保留期限 {retention['days']} 天。"
        elif action == "restore":
            description = "恢复到热表，该域暂停自动归档七天。"
        elif action == "archive":
            description = getattr(plugin, "archive_description", "筛选早于七天的冷数据并无损压缩，不合适的记录会跳过。")
        self.plans = {k: v for k, v in self.plans.items() if v.expires > now}
        if len(self.plans) >= 64:
            self.plans.pop(next(iter(self.plans)))
        token = secrets.token_urlsafe(24)
        self.plans[token] = plan = _Plan(
            request.domain, action, session, now + _PLAN_TTL, cutoff, count, marker,
            self.registry.generation(request.domain), request.retention_days or retention["days"], retention.get("revision", 0),
        )
        return HistoryPreview(token=token, count=count, description=description, expires_at=plan.expires)

    async def apply(self, request, session):
        plan = self.plans.pop(request.token, None)
        if not request.confirm or not plan or plan.session != session or plan.expires <= time.time():
            raise ValueError("确认已失效，请重新预览")
        plugin = self._require(plan.domain)
        if self.registry.generation(plan.domain) != plan.generation:
            raise ValueError("插件授权已改变，请重新预览")
        if self._retention(plan.domain).get("revision", 0) != plan.retention_revision:
            raise ValueError("清理策略已改变，请重新预览")
        if self.busy:
            raise ValueError("正在维护历史数据，请稍后再试")
        self.busy = True
        processed = 0
        try:
            if plan.action in {"enable_prune", "disable_prune"}:
                policy = self.store.get("history_auto_prune", {})
                policy[plan.domain] = {"enabled": plan.action == "enable_prune", "days": plan.retention_days,
                                       "revision": plan.retention_revision + 1}
                self.store.set("history_auto_prune", policy)
                self._finished(None)
                return HistoryResult(processed=1)
            if plan.action == "restore":
                self._restore_until[plan.domain] = time.time() + _HOT_SECONDS
                self.store.set("history_restore_until", self._restore_until)
            if plan.action == "prune":
                if self._retention(plan.domain)["days"] != plan.retention_days:
                    raise ValueError("保留期限已改变，请重新预览")
                processed = await self._call(plugin, _write, plan.action, plan.cutoff, plan.count, plan.marker)
            else:
                remaining = plan.count
                while remaining:
                    if self._require(plan.domain) is not plugin or self.registry.generation(plan.domain) != plan.generation:
                        raise ValueError("插件授权已改变，请重新预览")
                    limit = min(getattr(plugin, "batch_size", _LIMIT), remaining)
                    changed = await self._call(plugin, _write, plan.action, plan.cutoff, limit, None)
                    processed += changed
                    if not changed:
                        counts, _ = await self._call(plugin, _measure, plan.cutoff, False)
                        pending = getattr(counts, _COUNTS[plan.action])
                        if pending >= remaining:
                            break
                        remaining = pending
                    else:
                        remaining -= changed
                    await asyncio.sleep(0)
            self._finished(None)
            self.store.set("history_last_manual", {
                "domain": plan.domain, "action": plan.action, "processed": processed, "at": self.last_run,
            })
            return HistoryResult(processed=processed)
        except ValueError:
            self.error = f"本次已完成 {processed} 条，其余记录保留，请刷新后重新预览。"
            raise
        finally:
            self.busy = False

    def _finished(self, error):
        self.last_run = time.time()
        self.store.set("history_last_run", self.last_run)
        self.error = error

    async def maintain(self):
        if self.busy or self.is_active():
            return
        self.busy = True
        try:
            now = time.time()
            failed = []
            for plugin in self.registry.enabled_plugins():
                key = plugin.meta.id
                if key in self._blocked or self._restore_until.get(key, 0) > now:
                    continue
                try:
                    with optional_space(self.path, 2 * MAX_BLOCK_BYTES, store=self.store) as admitted:
                        if admitted:
                            await self._call(plugin, _write, "archive", now - _HOT_SECONDS,
                                             getattr(plugin, "batch_size", _LIMIT), None)
                    retention = self._retention(key)
                    if getattr(plugin, "supports_automatic_prune", False) and retention["enabled"]:
                        await self._call(plugin, _automatic_prune, now - retention["days"] * 86400,
                                         getattr(plugin, "batch_size", _LIMIT), self.registry.generation(key), retention["days"],
                                         retention.get("revision", 0))
                except ValueError:
                    failed.append(plugin.meta.name)
            self._finished(("、".join(failed) + " 自动归档失败") if failed else None)
        finally:
            self.busy = False

    async def _loop(self):
        while True:
            await asyncio.sleep(_INTERVAL)
            try:
                await self.maintain()
            except (sqlite3.Error, ValueError, OSError):
                self.error = "本轮归档未完成，保留已有记录，稍后自动重试。"

    def start(self):
        self._worker = asyncio.create_task(self._loop())

    async def close(self):
        if self._worker:
            self._worker.cancel()
            await asyncio.gather(self._worker, return_exceptions=True)
            self._worker = None
