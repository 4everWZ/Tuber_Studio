"""Scoped, silent platform activity observations. Collection never participates."""

from ...core.observations import ObservationItem
from ...core.plugins import PluginHealth, PluginMeta


class CampaignObservations:
    meta = PluginMeta(
        id="platform_campaigns", domain="observation", name="平台活动",
        description="从已启用渠道发现活动。个人报告、图片和入口链接留在渠道内。",
        capabilities=["platform_campaign"],
    )

    def __init__(self, service):
        self.service = service

    async def collect(self, ctx):
        return [
            ObservationItem(
                id="campaign:" + offer["id"], dedup_key="campaign:" + offer["id"],
                kind="platform_campaign", source_plugin_id=self.meta.id,
                scope="owner", title="平台活动", plain_fact=offer["title"],
                evidence={"campaign": offer["id"]}, self_relevance=0.5, novelty=0.5,
                occurred_at=offer["created_at"], observed_at=ctx.now_ts,
                character_id=ctx.character_id, account_id=ctx.account_id,
            )
            for offer in await self.service.discover(ctx.character_id, ctx.account_id)
        ]

    def health(self):
        return PluginHealth(plugin_id=self.meta.id, domain="observation", enabled=True, status="ready")
