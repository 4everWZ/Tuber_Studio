"""One event loop arbitrates the foreground. Worker plugins retain their own execution state."""

import asyncio
import logging
import time
from uuid import NAMESPACE_URL, uuid4, uuid5

from ...core.activity import ActivityContext, ActivityOffer
from .control_specs import AGENDA_CONTROL_SPECS, WINDOW_CONTROL_SPECS
from .models import (
    ActivityStatus,
    AgendaConflict,
    AgendaPolicy,
    AgendaSkip,
    AgendaStatus,
    AgendaUpdate,
    AgendaWindow,
)
from .planning import Phase, continuation, legacy_windows, project, rest_bounds

log = logging.getLogger(__name__)


class AgendaService:
    def __init__(self, runtime, timezone_provider):
        self.runtime = runtime
        self.timezone_provider = timezone_provider
        self.registry = runtime.plugins.get_registry("activity")
        self._wake = asyncio.Event()
        self._lock = asyncio.Lock()
        self._clocks = []
        self._task = None
        self._selection = None
        self._deadline = None

    def start(self, clock):
        if clock not in self._clocks:
            self._clocks.append(clock)
        clock._wake = self._wake
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._loop(), name="studio-agenda")
        self.wake()

    def detach(self, clock):
        if clock in self._clocks:
            self._clocks.remove(clock)
        self.wake()

    def wake(self):
        self._wake.set()

    async def close(self):
        if self._task:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None
        for meta in self.registry.list_meta():
            await self.registry.arun_isolated(meta.id, self.registry.get(meta.id).close)

    async def _loop(self):
        while True:
            self._wake.clear()
            delay = 15.0
            try:
                await self.tick()
                now = time.time()
                for clock in self._clocks:
                    seconds = clock._next_wake_seconds(now=now)
                    if seconds is not None and seconds > 0:
                        delay = min(delay, seconds)
                if self._deadline and self._deadline > now:
                    delay = min(delay, self._deadline - now)
            except Exception:
                log.exception("日程检查失败")
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=delay)
            except TimeoutError:
                pass

    def _scope(self, now=None):
        role = self.runtime.character
        account = getattr(self.runtime, "account", None)
        account = (
            getattr(account, "display_account_id", lambda: "")()
            or getattr(getattr(self.runtime, "browsing", None), "account", "")
            or self.runtime.operations.policy().get("account_id")
        )
        ctx = ActivityContext(
            now=time.time() if now is None else now,
            timezone=self.timezone_provider(),
            account_id=str(account or ""),
            character_id=role["id"],
            character_version=role["version"],
        )
        scope = f"agenda:{ctx.account_id}:{ctx.character_id}:{ctx.character_version}"
        data = self.runtime.store.get(scope, {})
        data.setdefault("revision", uuid5(NAMESPACE_URL, scope).hex)
        data.setdefault("excluded", {})
        return scope, ctx, data, AgendaPolicy.model_validate(data.get("policy", {}))

    def policy(self):
        return self._scope()[3]

    def _by_cap(self, capability):
        return [m.id for m in self.registry.list_meta() if capability in m.capabilities]

    def _mode(self, policy, meta):
        default = "auto" if {"interaction", "exploration"}.intersection(meta.capabilities) else "off"
        return policy.modes.get(meta.id, default)

    def permits(self, capability):
        """This can only narrow the operations service's own authorization."""
        if self._selection is None:
            return not self.policy().enabled
        scope, permissions = self._selection
        if permissions is None:
            return True
        return capability in permissions and scope == self._scope()[0]

    def _windows(self, ctx, policy, data):
        rows = [project(row, ctx, data["excluded"]) for row in policy.windows]
        for owner, attr, source, cap in (
            (getattr(self.runtime, "live", None), "live_schedules", "live", "realtime"),
            (getattr(self.runtime, "browsing", None), "schedules", "operations", "exploration"),
        ):
            ids = self._by_cap(cap)
            if ids:
                inbox = next(iter(self._by_cap("interaction")), "")
                rows.extend(legacy_windows(getattr(owner, attr, None), source, ids[0], ctx.now, inbox=inbox))
        return sorted(rows, key=lambda row: row.start_at if row.start_at is not None else float("inf"))

    def _offer(self, meta, ctx, policy):
        plugin = self.registry.get(meta.id)
        mode = self._mode(policy, meta)

        def inspect_offer():
            return ActivityOffer.model_validate(plugin.inspect(ctx))

        result = self.registry.run_isolated(meta.id, inspect_offer, timeout_seconds=None, mark_success=False)
        offer = result.result if result.ok else ActivityOffer(available=False, reason="活动插件检查失败")
        row = ActivityStatus(
            id=meta.id, name=meta.name, description=meta.description, mode=mode, **offer.model_dump()
        )
        if not self.registry.is_enabled(meta.id):
            row.available, row.reason = False, "插件已关闭"
        elif mode == "off" and not row.manual:
            row.reason = "未安排" if row.available else row.reason
        return row

    def _snapshot(self, ctx, policy, data):
        rows = self._windows(ctx, policy, data)
        ops = self.runtime.operations.policy()
        paused = bool(policy.paused or ops["emergency"])
        enabled = policy.enabled and not paused
        fixed = next((row for row in rows if row.status == Phase.OPEN), None)
        offers = {}
        for meta in self.registry.list_meta():
            scheduled = bool(fixed and fixed.activity == meta.id)
            mode = self._mode(policy, meta)
            view = ctx.model_copy(
                update={
                    "fixed": scheduled,
                    "occurrence": fixed.occurrence if scheduled else "",
                    "deadline": fixed.end_at if scheduled else None,
                    "allowed": enabled
                    and mode != "off"
                    and (scheduled or mode == "auto")
                    and self.registry.is_enabled(meta.id),
                }
            )
            offers[meta.id] = self._offer(meta, view, policy)
        for row in rows:
            item = offers.get(row.activity)
            if row.source == "agenda" and row.occurrence:
                if not enabled:
                    row.reason = "日程暂停" if paused else "日程未开启"
                elif not item or item.mode == "off" or not item.available:
                    row.reason = (item.reason if item else "") or "活动不可用"
                elif row.status == Phase.OPEN and not item.demand:
                    row.reason = item.reason or "暂无可执行任务"
        return rows, offers, paused

    def block_reason(self, activity_id, minimum_seconds=0, *, now=None):
        """Manual and scheduled production share the very same live reservation check."""
        _, ctx, data, policy = self._scope(now)
        rows = self._windows(ctx, policy, data)
        for key in self._by_cap("realtime"):
            if key == activity_id:
                continue
            offer = self._offer(self.registry.get_meta(key), ctx, policy)
            if offer.active:
                return "直播占用中，等待实际下播"
            if not offer.available:
                continue
            for row in rows:
                if row.activity != key or row.reason or row.start_at is None or not row.end_at:
                    continue
                if row.source == "agenda" and (
                    not row.occurrence
                    or not policy.enabled
                    or policy.paused
                    or offer.mode == "off"
                    or self.runtime.operations.policy()["emergency"]
                ):
                    continue
                if ctx.now < row.end_at and row.start_at <= ctx.now + minimum_seconds:
                    if row.source == "agenda":
                        slot = ctx.model_copy(
                            update={
                                "fixed": True,
                                "occurrence": row.occurrence,
                                "deadline": row.end_at,
                                "allowed": True,
                            }
                        )
                        if not self._offer(self.registry.get_meta(key), slot, policy).demand:
                            continue
                    return "直播场次即将开始，保留渲染资源"
        return ""

    def status(self, *, now=None):
        _, ctx, data, policy = self._scope(now)
        rows, offers, paused = self._snapshot(ctx, policy, data)
        current = data.get("current", "")
        reason = data.get("reason", "等待调度")
        if not policy.enabled:
            current, reason = "", "沿用原有排班"
        if paused:
            current, reason = "", "紧急停止" if self.runtime.operations.policy()["emergency"] else "日程暂停"
        for item in offers.values():
            if item.active and (item.manual or item.id in self._by_cap("realtime")):
                if item.id != current or item.reason:
                    current, reason = item.id, item.reason or "等待实际结束"
            if item.id == current and not item.available and not item.active:
                current, reason = "", item.reason or "等待重新安排"
            if data.get("errors", {}).get(item.id):
                item.reason = data["errors"][item.id]
        browsing = getattr(self.runtime, "browsing", None)
        cfg = browsing.effective() if hasattr(browsing, "effective") else {}
        return AgendaStatus(
            revision=data["revision"],
            timezone=ctx.timezone,
            now=ctx.now,
            policy=policy,
            fields=[*AGENDA_CONTROL_SPECS, *WINDOW_CONTROL_SPECS],
            window_defaults=AgendaWindow(id="new", activity=next(iter(offers), "new")),
            activities=list(offers.values()),
            windows=rows,
            current=current,
            reason=reason,
            sleeping=bool(policy.enabled and not current and rest_bounds(policy, ctx)[0]),
            until=data.get("until"),
            inbox=bool(cfg.get("inbox_enabled")),
            discovery=bool(cfg.get("discovery_enabled")),
            operations_enabled=bool(self.runtime.operations.policy()["enabled"]),
            paused=paused,
        )

    async def apply(self, body: AgendaUpdate | AgendaSkip, *, now=None):
        async with self._lock:
            scope, ctx, data, policy = self._scope(now)
            if data["revision"] != body.revision:
                raise AgendaConflict("日程或账号已变更，请刷新后再修改")
            if isinstance(body, AgendaUpdate):
                policy = body.policy
                known = {m.id for m in self.registry.list_meta()}
                if (set(policy.modes) | {w.activity for w in policy.windows}) - known:
                    raise ValueError("包含未注册的活动")
                data["policy"] = policy.model_dump(mode="json")
                data.pop("retry", None)
                data.pop("errors", None)
            else:
                row = next(
                    (r for r in self._windows(ctx, policy, data) if r.occurrence == body.occurrence), None
                )
                if row is None:
                    raise AgendaConflict("本次场次已结束或已跳过")
                data["excluded"][row.occurrence] = {"end": row.end_at, "reason": "已跳过本次"}
            data["revision"] = uuid4().hex
            self.runtime.store.set(scope, data)
            await self._reconcile(ctx.now)
            self.wake()
            return self.status(now=ctx.now)

    async def tick(self, *, now=None):
        async with self._lock:
            for clock in tuple(self._clocks):
                try:
                    await clock.tick(now=now)
                except Exception:
                    log.exception("原有场次未能更新")
            await self._reconcile(now)

    def _candidates(self, ctx, data, policy, rows, offers, paused):
        active = next((r for r in rows if r.status == Phase.OPEN and not r.reason), None)
        if not active:
            active = next(
                (
                    r
                    for r in rows
                    if r.source == "operations"
                    and r.status == Phase.RUNNING
                    and r.activity in self._by_cap("exploration")
                    and offers[r.activity].available
                    and offers[r.activity].mode != "off"
                ),
                None,
            )
        old = data.get("current", "")
        sleeping, _, until = rest_bounds(policy, ctx)
        carry, until = continuation(
            policy,
            ctx,
            data,
            offers,
            old,
            fixed=bool(active or data.get("occurrence")),
        )
        enabled = policy.enabled and not paused
        future = [
            row.start_at
            for row in rows
            if row.start_at
            and row.start_at > ctx.now
            and not row.reason
            and (row.source != "agenda" or row.occurrence)
        ]
        if active and active.end_at:
            until = active.end_at
        if future:
            until = min(until, *future)
        self._deadline = until if enabled else None
        realtime = self._by_cap("realtime")
        previous = data.get("last", {})
        queue = []
        errors = {}
        for key, item in offers.items():
            fixed = bool(active and key == active.activity)
            if item.active and item.manual:
                if key not in realtime and self.block_reason(key, now=ctx.now):
                    continue
                queue.append((-1, 0, key, ctx, "手动任务"))
                continue
            if not enabled or not item.available or not item.demand:
                continue
            if not fixed:
                if item.mode != "auto" or (sleeping and key != carry):
                    continue
                if data.get("occurrence") and key == old:
                    continue
                if any(
                    r.activity == key and r.status == Phase.RELEASED and r.start_at <= ctx.now for r in rows
                ):
                    continue
            if data.get("retry", {}).get(key, 0) > ctx.now:
                errors[key] = "启动失败，已临时让出"
                continue
            if key not in realtime and item.minimum_seconds and not item.active:
                if reason := self.block_reason(key, item.minimum_seconds, now=ctx.now):
                    errors[key] = reason
                    continue
                if ctx.now + item.minimum_seconds > until:
                    errors[key] = "剩余时间不足以完成该阶段"
                    continue
            if fixed:
                priority, reason = (0 if active.source == "agenda" else 2), "固定场次"
            elif item.active:
                priority, reason = 1, "延续当前活动" if carry else "继续当前阶段"
            else:
                priority, reason = 3, "自主安排"
            turn = ctx.model_copy(
                update={
                    "allowed": True,
                    "fixed": fixed,
                    "deadline": until,
                    "occurrence": active.occurrence if fixed else "",
                }
            )
            queue.append((priority, previous.get(key, 0), key, turn, reason))
        reason = "休息中" if sleeping else "空档暂无可执行任务"
        if not enabled:
            reason = "日程暂停" if paused else "沿用原有排班"
        data["errors"] = errors
        return sorted(queue), until, reason, enabled and (not sleeping or bool(active))

    async def _reconcile(self, now):
        scope, ctx, data, policy = self._scope(now)
        prior = self._selection
        if not policy.enabled and "policy" not in data and (not prior or prior[1] is None):
            self._selection = (scope, None)
            self._deadline = None
            live = getattr(self.runtime, "live", None)
            if not live or live.state == "stopped":
                return
        before = dict(data)
        data["excluded"] = {k: v for k, v in data["excluded"].items() if v["end"] > ctx.now}
        rows, offers, paused = self._snapshot(ctx, policy, data)
        queue, until, reason, awake = self._candidates(ctx, data, policy, rows, offers, paused)
        chosen = queue[0][2] if queue else ""
        realtime = self._by_cap("realtime")
        # Deny new work while the previous worker is releasing resources.
        if policy.enabled and (
            not prior or prior[0] != scope or prior[1] is None or paused or chosen in realtime or not awake
        ):
            self._selection = (scope, set())
        current, occurrence = "", ""
        waiting = False
        for key, item in offers.items():
            if not item.active or key == chosen:
                continue
            if not policy.enabled and key in self._by_cap("exploration") + self._by_cap("interaction"):
                continue
            why = "resource" if chosen in realtime or item.manual else "yield"
            if paused or item.mode == "off" or not policy.enabled:
                why = "disabled" if not item.manual else "resource"
            if item.pausable:
                plugin = self.registry.get(key)
                result = await self.registry.arun_isolated(key, plugin.pause, ctx, why)
                updated = self._offer(plugin.meta, ctx, policy)
                if result.ok and not updated.active:
                    if key in realtime:
                        # A long stage may now fit even when the first pass saw a busy stage.
                        rows, offers, paused = self._snapshot(ctx, policy, data)
                        queue, until, reason, awake = self._candidates(
                            ctx, data, policy, rows, offers, paused
                        )
                        chosen = queue[0][2] if queue else ""
                    continue
            current, reason = key, "等待实际释放资源"
            waiting = True
            queue = []
            break

        for _, _, key, turn, message in queue:
            if self._scope()[0] != scope or (not paused and self.runtime.operations.policy()["emergency"]):
                self.wake()
                return
            if not offers[key].manual:
                plugin = self.registry.get(key)
                result = await self.registry.arun_isolated(key, plugin.advance, turn)
                if not result.ok:
                    data.setdefault("retry", {})[key] = ctx.now + 60
                    data["errors"][key] = "活动启动失败，已让出"
                    if turn.occurrence:
                        reservation = next(r for r in rows if r.occurrence == turn.occurrence)
                        data["excluded"][turn.occurrence] = {
                            "end": reservation.end_at,
                            "reason": "活动启动失败",
                        }
                    if self._offer(plugin.meta, ctx, policy).active:
                        current, reason = key, "等待实际释放资源"
                        waiting = True
                        break
                    if turn.occurrence:
                        # Persist the failed reservation before asking the other plugins again.
                        self.runtime.store.set(scope, data)
                        return await self._reconcile(ctx.now)
                    continue
                if not offers[key].active:
                    data["last"] = {**data.get("last", {}), key: ctx.now}
            current, reason, occurrence = key, message, turn.occurrence
            break

        allowed = set()
        if awake and current not in realtime and not waiting:
            for key in self._by_cap("interaction"):
                item = offers[key]
                if item.available and (item.mode == "auto" or key == current):
                    allowed.add("interaction")
            if current in self._by_cap("exploration"):
                allowed.add("exploration")
        self._selection = (scope, allowed if policy.enabled else None)
        if self._selection != prior:
            browsing = getattr(self.runtime, "browsing", None)
            notify = getattr(getattr(browsing, "schedules", None), "notify_admission_change", None)
            if notify:
                notify()
        data.update(
            current=current, reason=reason, occurrence=occurrence, until=until if policy.enabled else None
        )
        if data != before and (policy.enabled or "policy" in data):
            self.runtime.store.set(scope, data)
