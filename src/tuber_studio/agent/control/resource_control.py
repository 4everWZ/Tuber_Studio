"""Bind one owner-reviewed proposal to the shared T1 control engine.

The provider is ephemeral. It is never exposed to generic intent compilers.
Only the opaque proposal ID crosses the control audit boundary.
"""

from ...core.control_plane import ControlBatch, ControlOp
from ...core.models import content_hash
from .engine import ControlPlaneEngine
from .registry import ControlRegistry


class ProposalControl:
    def __init__(self, spec, proposal, audit, *, apply=None):
        if spec.kind != "action" or spec.read_only or spec.risk_tier != "T1":
            raise ValueError("该能力未声明可确认的资源操作")
        self.spec = spec
        self.domain = spec.domain
        self.proposal = proposal
        self.apply = apply
        self.result = None
        self.engine = ControlPlaneEngine(ControlRegistry(providers=[self]), audit)
        self.batch = ControlBatch(
            scope="session" if proposal.duration_minutes else "persistent",
            ops=[ControlOp(domain=spec.domain, target=spec.target, value=proposal.id)],
        )

    def specs(self):
        return [self.spec]

    def expand_macros(self, ops):
        return ops

    def resolve_risk_tier(self, *_):
        return self.spec.risk_tier

    def read_snapshot(self, runtime, *, scope):
        item = self.proposal
        return {
            "revision": item.expected_revision,
            "plugin": item.plugin_id,
            "resource_id": item.resource_id,
            "review": content_hash([item.id, item.duration_minutes, item.undo_revision,
                                    [c.model_dump() for c in item.changes], item.impacts]),
        }

    def read_value(self, runtime, target, *, scope):
        return self.proposal.expected_revision

    def active_overrides(self, runtime):
        return {}

    def preview(self, runtime):
        plan = self.engine.preview_batch(runtime, self.batch)
        if plan.blocked_t2_ops or plan.max_risk_tier != "T1" or len(plan.executable_ops) != 1:
            raise ValueError("当前操作不在授权范围内")
        return plan.optimistic_scope_hash

    async def apply_op(self, runtime, op, *, scope, schedule_ref):
        if self.apply is None or op.value != self.proposal.id or scope != self.batch.scope:
            raise ValueError("未确认这份资源修改")
        self.result = await self.apply()
        return self.result.revision

    async def commit(self, runtime, lock):
        self.batch.optimistic_scope_hash = lock
        receipt = await self.engine.commit_batch(runtime, self.batch, request_id=self.proposal.id)
        return self.result, receipt.batch_id
