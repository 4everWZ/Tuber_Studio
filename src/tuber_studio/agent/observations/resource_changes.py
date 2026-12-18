"""Only a verified Studio owner sees the link between a design and its outcomes."""

from ...core.observations import OwnerExperience
from ...core.plugins import PluginHealth, PluginMeta


class ResourceChanges:
    meta = PluginMeta(
        id="resource_changes", domain="observation", name="资源修改与实际反馈",
        capabilities=["owner_experiences"],
    )

    def __init__(self, runtime):
        self.runtime = runtime

    def health(self):
        return PluginHealth(plugin_id=self.meta.id, domain=self.meta.domain, enabled=True, status="ready")

    async def collect(self, ctx):
        # No public observation, notification, or automatic story is produced.
        return []

    def owner_experiences(self, ctx):
        if not getattr(self.runtime, "tasks", None):
            return []
        records = self.runtime.resources.experiences(ctx.account_id, ctx.character_id)
        return [self._fact(*record) for record in records]

    @staticmethod
    def _fact(item, updated_at, current):
        fields = "、".join(c.label for c in item.changes)
        action = "已撤销" if item.undo_revision else "已应用"
        status = "仍是当前修订" if current else "已被后续修订取代"
        feedback = f"号主实际反馈「{item.feedback[:130]}」" if item.feedback else "尚无号主效果反馈"
        reason = item.rationale[:120]
        fact = (
            f"{item.title[:40]}。号主目标「{item.goal[:120]}」。方案「{reason}」。"
            f"{action} {fields[:80]}，{status}。{feedback}。"
        )
        return OwnerExperience(
            source_id=f"resource/{item.id}", occurred_at=updated_at,
            kind="rollback" if item.undo_revision else "configuration", fact=fact,
        )
