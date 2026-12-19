"""The model card constrains writes. Saved preferences survive a gateway outage."""

from contextvars import ContextVar
from typing import Literal
from uuid import uuid4

from pydantic import Field

from ....core.control_plane import ControlBatch, ControlOp, system_policy_specs
from ....core.models import StrictModel
from ....infra.inference import reasoning

Effort = Literal[*reasoning.EFFORTS]
_reported = ContextVar[tuple[str, ...] | None]("reasoning_patch_report", default=None)


class ReasoningPolicy(StrictModel):
    chat_effort: Effort
    subagent_effort: Effort


class ReasoningStatus(ReasoningPolicy):
    efforts: list[Effort]
    available: bool


REASONING_CONTROL_SPECS = system_policy_specs(
    ReasoningPolicy, "reasoning", {
        "chat_effort": ("前台 Chat 推理强度", "T0"),
        "subagent_effort": ("子代理 Subagents 推理强度", "T0"),
    }, writable_fields=frozenset(ReasoningPolicy.model_fields),
)
_FIELDS = {spec.target: spec.model_binding.split(".", 1)[1] for spec in REASONING_CONTROL_SPECS}


class ReasoningPatch(StrictModel):
    chat_effort: Effort = Field(default_factory=lambda: reasoning.DEFAULT_EFFORT)
    subagent_effort: Effort = Field(default_factory=lambda: reasoning.DEFAULT_EFFORT)

    def batch(self) -> ControlBatch:
        if not self.model_fields_set:
            raise ValueError("请指定要调整的推理强度")
        return ControlBatch(scope="persistent", ops=[
            ControlOp(domain="system", target=target, value=getattr(self, field))
            for target, field in _FIELDS.items() if field in self.model_fields_set
        ])


def snapshot(runtime):
    values = reasoning.current_efforts(getattr(runtime, "store", None))
    return {target: values[field] for target, field in _FIELDS.items()}


def apply(runtime, op):
    values = reasoning.current_efforts(runtime.store)
    values[_FIELDS[op.target]] = op.value
    runtime.store.set(reasoning.PREFERENCE_KEY, ReasoningPolicy.model_validate(values).model_dump())
    return op.value


async def validate_selected(runtime, ops):
    requested = [op.value for op in ops if op.target in _FIELDS]
    if not requested:
        return
    available = await reasoning.supported_efforts(runtime.settings)
    if not available:
        raise ValueError("当前模型未报告可选推理强度，已保留原设置")
    if any(value not in available for value in requested):
        raise ValueError("当前模型仅支持以下推理强度：" + "、".join(available))
    if _reported.get() is not None:
        _reported.set(available)


def _status(runtime, levels):
    return ReasoningStatus(**reasoning.current_efforts(runtime.store), efforts=list(levels), available=bool(levels))


async def status(runtime):
    return _status(runtime, await reasoning.supported_efforts(runtime.settings))


async def update(controls, patch: ReasoningPatch):
    # Return the card used by the engine for this request, without a second probe or shared cache.
    token = _reported.set(())
    try:
        await controls.apply_t0(patch.batch(), request_id=uuid4().hex)
        return _status(controls.runtime, _reported.get())
    finally:
        _reported.reset(token)
