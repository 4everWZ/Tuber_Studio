"""Admission for the existing workers. Never create another round or bypass their quotas."""

from ..core.activity import ActivityOffer
from ..core.plugins import PluginMeta


class _OperationsActivity:
    def __init__(self, runtime):
        self.runtime = runtime

    def inspect(self, ctx):
        svc = getattr(self.runtime, "browsing", None)
        ops = self.runtime.operations.policy()
        if not svc or not ops["enabled"] or ops["emergency"] or svc.closed:
            return ActivityOffer(available=False, reason="运营未启动")
        if (ctx.account_id, ctx.character_id, ctx.character_version) != (
            ops["account_id"],
            ops["character_id"],
            ops["character_version"],
        ):
            return ActivityOffer(available=False, reason="运营授权与当前账号或角色不符")
        return self.offer(svc, svc.configured())

    async def advance(self, ctx):
        pass  # OperationsControl.effective admits work on the existing per-account worker.

    async def pause(self, ctx, reason):
        pass

    async def close(self):
        pass


class DiscoveryActivityPlugin(_OperationsActivity):
    meta = PluginMeta(
        id="discovery",
        name="探索",
        domain="activity",
        capabilities=["exploration"],
        description="在运营已授权的范围内看视频、回访和写动态，沿用原有额度和进度。",
    )

    def offer(self, svc, config):
        if not config.get("discovery_enabled"):
            return ActivityOffer(available=False, reason="探索未启用")
        if not svc.read_gate.allows("discovery", account_id=svc.account, reconciliation=False):
            return ActivityOffer(available=False, reason="平台读取冷却中")
        return ActivityOffer(
            available=True, resources=["attention"], phase="running" if svc.discovery_tasks() else "ready"
        )


class InteractionActivityPlugin(_OperationsActivity):
    meta = PluginMeta(
        id="interaction",
        name="互动",
        domain="activity",
        capabilities=["interaction"],
        description="清醒时处理已授权的互动。收件独立运行，休息时暂缓生成和发送。",
    )

    def offer(self, svc, config):
        if not config.get("inbox_enabled"):
            return ActivityOffer(available=False, reason="收件未启用")
        pending = svc.inbox_runner._pending_events_exist()
        return ActivityOffer(
            available=True,
            demand=pending,
            resources=["attention"],
            reason="" if pending else "暂无待处理互动",
        )
