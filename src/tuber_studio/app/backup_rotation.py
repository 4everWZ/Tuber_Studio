"""Owner previews and scheduled rotation use the same plugin, lock and retention plan."""

import asyncio
import re
import secrets
import time
from dataclasses import dataclass

from ..core.backup_rotation import (
    BACKUP_ID,
    BackupFile,
    BackupPolicy,
    BackupPreview,
    BackupRequest,
    BackupStatus,
    default_policy,
    policy_fields,
)
from .backup_plan import projection, version

_STATE = "deployment_backup_rotation"
_STARTUP_DELAY = 60
_INTERVAL = 6 * 3600


@dataclass(frozen=True)
class _Grant:
    session: bytes
    request: BackupRequest
    expires: float
    remove_ids: tuple[str, ...]


def _inventory(plugin):
    rows = plugin.inventory()
    if not isinstance(rows, list) or any(
        not isinstance(f, BackupFile) or not re.fullmatch(BACKUP_ID, f.id)
        or f.revision != f.id.split("-")[0] or f.size < 0 or not 0 <= f.created_at <= 253402300799
        or not isinstance(f.problem, str) or not isinstance(f.signature, str)
        for f in rows
    ) or len({f.id for f in rows}) != len(rows):
        raise ValueError("备份清单无效")
    return rows


def _catalog(plugin):
    with plugin.locked():
        return _inventory(plugin)


def _removals(items):
    return tuple(i.id for i in items if i.action == "remove")


class BackupRotation:
    def __init__(self, store, registry):
        self.store = store
        self.registry = registry
        self._plans = {}
        self._lock = asyncio.Lock()
        self._scheduler = None
        self._job = None
        self._closing = False
        self._busy_status = None
        self._state = store.get(_STATE, {})
        self._sequence = self._state.get("sequence", 0)

    def _select(self):
        selected = self.registry.enabled_plugins()
        if len(selected) != 1:
            raise ValueError("请配置并启用一个独立的部署备份目录")
        return selected[0]

    def _policy(self):
        return BackupPolicy.model_validate(self._state.get("policy", default_policy().model_dump()))

    def _revision(self, plugin, files, now):
        key = plugin.meta.id
        return version(files, self._policy(), now, key, self.registry.generation(key), self._sequence)

    def _save(self, **changes):
        state = self._state | changes | {"sequence": self._sequence + 1}
        self.store.set(_STATE, state)
        self._state = state
        self._sequence = state["sequence"]

    async def _read(self):
        plugin = self._select()
        key = plugin.meta.id
        epoch = self.registry.generation(key)
        result = await self.registry.arun_isolated(key, _catalog, plugin, timeout_seconds=None, mark_success=False)
        if not result.ok or self._select() is not plugin or self.registry.generation(key) != epoch:
            raise ValueError("备份目录不可用或正在维护，请稍后刷新")
        return plugin, result.result

    async def _status(self):
        if self._busy_status:
            return self._busy_status
        try:
            plugin, files = await self._read()
        except ValueError as exc:
            return BackupStatus(
                available=False, policy_fields=policy_fields(), name="部署备份", policy=self._policy(), items=[], total_bytes=0,
                busy=False, last_run=self._state.get("last_run"), report="", error=str(exc), revision="",
            )
        now = time.time()
        return BackupStatus(
            available=True, policy_fields=policy_fields(), name=plugin.meta.name, policy=self._policy(),
            items=projection(files, self._policy(), now), total_bytes=sum(f.size for f in files),
            busy=False, last_run=self._state.get("last_run"), report=self._state.get("report", ""),
            error=self._state.get("error"), revision=self._revision(plugin, files, now),
        )

    async def status(self):
        async with self._lock:
            return await self._status()

    async def preview(self, request, session):
        async with self._lock:
            if self._busy_status or self._closing:
                raise ValueError("备份正在维护，请稍后刷新")
            plugin, files = await self._read()
            now = time.time()
            if request.revision != self._revision(plugin, files, now):
                raise ValueError("备份或策略已变化，请刷新后重新预览")
            items = projection(files, request.policy or self._policy(), now)
            if request.id:
                item = next((i for i in items if i.id == request.id), None)
                if not item or item.problem or item.pinned == (request.action == "pin"):
                    raise ValueError("备份状态已变化或不可操作")
                description = "保护该回退点，轮转不会清理它。" if request.action == "pin" else (
                    "取消保护后该备份参与后续轮转，本次不会删除文件。"
                )
                removals = []
            else:
                removals = [i for i in items if i.action == "remove"]
                if request.action == "policy":
                    description = "仅保存策略，本次不删除。下列备份按新规则处于保留范围之外。"
                else:
                    description = "校验并压缩尚未处理的备份。仅清理下列已验证的过期副本，删除无法撤销。"
            token = secrets.token_urlsafe(24)
            self._plans = {k: v for k, v in self._plans.items() if v.expires > now}
            if len(self._plans) >= 64:
                self._plans.pop(next(iter(self._plans)))
            ids = tuple(i.id for i in removals)
            grant = _Grant(session, request, now + 300, ids)
            self._plans[token] = grant
            return BackupPreview(token=token, expires_at=grant.expires, description=description,
                                 remove_ids=list(ids), reclaimable_bytes=sum(i.size for i in removals))

    def _check(self, plugin, files, revision):
        if self._closing or self._select() is not plugin or self._revision(plugin, files, time.time()) != revision:
            raise ValueError("备份范围或插件授权已改变，操作中止")

    def _update(self, plugin, request):
        with plugin.locked():
            files = _inventory(plugin)
            self._check(plugin, files, request.revision)
            if request.policy:
                self._save(policy=request.policy.model_dump())
            else:
                item = next(i for i in files if i.id == request.id)
                plugin.pin(item, request.action == "pin")
                self._save()

    async def apply(self, confirmation, session):
        async with self._lock:
            grant = self._plans.pop(confirmation.token, None)
            if not confirmation.confirm or not grant or grant.session != session or time.time() >= grant.expires:
                raise ValueError("确认已失效，请重新预览")
            if self._busy_status or self._closing:
                raise ValueError("备份正在维护，请稍后刷新")
            request = grant.request
            plugin = self._select()
            if request.action == "rotate":
                snapshot = await self._status()
                if snapshot.revision != request.revision or grant.remove_ids != _removals(snapshot.items):
                    raise ValueError("备份或保留范围已变化，请重新预览")
                self._begin(plugin, snapshot)
            else:
                result = self.registry.run_isolated(
                    plugin.meta.id, self._update, plugin, request, timeout_seconds=None,
                )
                if not result.ok:
                    raise ValueError("备份或授权已变化，请重新预览")
            return await self._status()

    async def _rotate(self, plugin, snapshot, counts):
        # Lock the directory across the preview check, all read-back checks and removal.
        # Every destructive step also revalidates the actual files, not just their names.
        with plugin.locked():
            original = _inventory(plugin)
            self._check(plugin, original, snapshot.revision)
            current = {item.id: item for item in original}
            if any(i.problem for i in snapshot.items):
                raise ValueError("存在异常备份，暂停轮转")
            removals = _removals(snapshot.items)
            anchors = [i.id for i in snapshot.items if i.id not in removals and not i.pinned][:2]
            for plan in snapshot.items:
                counts["current"] = plan.id
                self._check(plugin, original, snapshot.revision)
                item = current[plan.id]
                if plan.action == "compress":
                    current[item.id] = await asyncio.to_thread(plugin.compress, item)
                    counts["compressed"] += 1
                elif not item.verified or (removals and item.id in anchors):
                    current[item.id] = await asyncio.to_thread(plugin.verify, item)
                    counts["verified"] += 1
            if removals and (len(anchors) < 2 or not all(i.verified and i.compressed for i in current.values())):
                raise ValueError("缺少已核验回退点")
            for identity in removals:
                counts["current"] = identity
                self._check(plugin, original, snapshot.revision)
                if {f.id: f for f in _inventory(plugin)} != current:
                    raise ValueError("维护期间备份发生变化")
                plugin.remove(current.pop(identity))
                counts["removed"] += 1
                await asyncio.sleep(0)

    def _begin(self, plugin, snapshot):
        self._busy_status = snapshot.model_copy(update={"busy": True, "error": None, "report": "正在核验备份…"})
        self._job = asyncio.create_task(self._run(plugin, snapshot))

    async def _run(self, plugin, snapshot):
        counts = dict(compressed=0, verified=0, removed=0)
        try:
            outcome = await self.registry.arun_isolated(
                plugin.meta.id, self._rotate, plugin, snapshot, counts, timeout_seconds=None,
            )
            report = "已压缩 {compressed} 份，另行校验 {verified} 份，清理 {removed} 份。".format(**counts)
            focus = f"（{counts['current']}）" if counts.get("current") else ""
            error = None if outcome.ok else f"轮转中止{focus}，请检查备份完整性、目录空间和插件授权。"
            self._save(report=report, error=error, last_run=time.time())
        finally:
            self._busy_status = None
            self._job = None

    async def maintain(self):
        async with self._lock:
            if self._closing or self._busy_status or not self._policy().enabled:
                return
            snapshot = await self._status()
            if not snapshot.available or not any(i.action in ("verify", "compress", "remove") for i in snapshot.items):
                return
            self._begin(self._select(), snapshot)
            job = self._job
        await asyncio.shield(job)

    async def _loop(self):
        await asyncio.sleep(_STARTUP_DELAY)
        while True:
            try:
                await self.maintain()
            except (ValueError, OSError):
                self._save(error="备份目录暂不可用，稍后自动重试。")
            await asyncio.sleep(_INTERVAL)

    def start(self):
        if self.registry.list_meta():
            self._scheduler = asyncio.create_task(self._loop())

    async def close(self):
        self._closing = True
        if self._scheduler:
            self._scheduler.cancel()
            await asyncio.gather(self._scheduler, return_exceptions=True)
        if self._job:
            await asyncio.shield(self._job)
