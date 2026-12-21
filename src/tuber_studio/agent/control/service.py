"""Runtime control ownership and durable confirmation, independent of any conversation."""

from __future__ import annotations

import asyncio
import inspect
import time
from collections.abc import Callable

from ...core.control_plane import (
    ControlApprovalSummary,
    ControlBatch,
    ControlExecutionReceipt,
    ControlScope,
)
from ...core.models import content_hash
from .audit import ControlAuditStore
from .engine import ControlConflictError, ControlPlaneEngine
from .registry import ControlRegistry, _runtime_identity_tuple
from .t2_approvals import T2ApprovalService
from .updates import ControlUpdates

DEFAULT_PREVIEW_TTL_SECONDS = 900.0


class ControlService:
    def __init__(self, runtime):
        self.runtime = runtime
        self.registry = ControlRegistry.for_runtime(runtime)
        self.audit = ControlAuditStore(runtime.store)
        self.engine = ControlPlaneEngine(self.registry, self.audit)
        self.updates = ControlUpdates.for_runtime(runtime)
        self.lock = asyncio.Lock()
        self.t2 = T2ApprovalService(self)

    @classmethod
    def for_runtime(cls, runtime):
        service = getattr(runtime, "control_service", None)
        if service is None:
            service = runtime.control_service = cls(runtime)
        return service

    def authority(self):
        return self.runtime.tasks.scope()

    def catalog(self):
        domains = {}
        specs = [spec.model_dump(mode="json") for spec in self.registry.catalog()]
        for spec in specs:
            domains.setdefault(spec["domain"], []).append(spec)
        return {"specs": specs, "domains": domains}

    def active_overrides(self):
        return {
            domain: state for domain, provider in self.registry.providers().items()
            if (state := provider.active_overrides(self.runtime)) and state.get("active")
        }

    def overrides(self, domain=None):
        if domain is not None:
            return {"overrides": {domain: self.registry.provider(domain).active_overrides(self.runtime)}}
        return {"overrides": self.active_overrides()}

    def notify(self, domains, *, action="applied", scope="persistent", batch_id=None, active_overrides=None):
        self.updates.notify(
            domains=sorted(set(domains)), action=action, scope=scope, batch_id=batch_id,
            active_overrides=self.active_overrides() if active_overrides is None else active_overrides,
        )

    def preview(self, batch):
        return self.engine.preview_batch(self.runtime, batch)

    def _binding(self, request_id, batch, preview, *, expires_at: float | None = None):
        """Remember both permitted scopes; switching must not silently overwrite another scope."""
        hashes = {batch.scope: preview.optimistic_scope_hash}
        if preview.dual_scope:
            alternate = "persistent" if batch.scope == "session" else "session"
            alternative = batch.model_copy(update={"scope": alternate, "optimistic_scope_hash": ""})
            hashes[alternate] = self.preview(alternative).optimistic_scope_hash
        version = content_hash([
            str(request_id),
            preview.optimistic_scope_hash,
            batch.scope,
            round(float(expires_at or 0.0), 3),
        ])
        return {
            "authority": self.authority(),
            "hashes": hashes,
            "preview_version": version,
            "expires_at": expires_at,
        }

    def _bound_record(self, request_id):
        record = self.audit.preview_record(request_id)
        if record is None:
            raise LookupError("找不到对应的控制确认预览。")
        if not record["binding"] or record["binding"]["authority"] != self.authority():
            raise ControlConflictError("控制预览的账号、角色或授权已变化，请重新发起操作。", code="CONTROL_SCOPE_CONFLICT")
        return record

    def _save_preview(self, request_id, batch, preview, *, ttl_seconds: float = DEFAULT_PREVIEW_TTL_SECONDS):
        expires_at = time.time() + max(1.0, float(ttl_seconds))
        payload = batch.model_copy(update={"optimistic_scope_hash": preview.optimistic_scope_hash})
        binding = self._binding(request_id, payload, preview, expires_at=expires_at)
        self.audit.save_pending_preview(
            request_id,
            payload.model_dump(mode="json"),
            binding=binding,
            expires_at=expires_at,
        )
        return preview.model_copy(
            update={
                "preview_version": binding["preview_version"],
                "expires_at": expires_at,
            }
        )

    @staticmethod
    def _record_expiry(record: dict) -> float | None:
        expires = record.get("expires_at")
        if expires is None and isinstance(record.get("binding"), dict):
            expires = record["binding"].get("expires_at")
        return float(expires) if expires is not None else None

    @staticmethod
    def _record_version(request_id: str, record: dict, scope_hash: str) -> str:
        binding = record.get("binding") or {}
        if binding.get("preview_version"):
            return str(binding["preview_version"])
        return content_hash([str(request_id), scope_hash, record["batch"].get("scope", "")])

    def _check_not_expired(self, request_id: str, record: dict) -> None:
        expires_at = self._record_expiry(record)
        if record["status"] == "expired" or (
            record["status"] == "pending" and expires_at is not None and time.time() > expires_at
        ):
            if record["status"] == "pending":
                self.audit.resolve_preview(request_id, "expired", {"reason": "expired"})
            raise ControlConflictError("该控制确认已过期，请重新发起请求。", code="CONTROL_PREVIEW_EXPIRED")

    @staticmethod
    def _intent(batch):
        return {
            **batch.model_dump(exclude={"optimistic_scope_hash", "ops"}),
            "ops": [op.model_dump(exclude={"op_id"}) for op in batch.ops],
        }

    async def stage(self, request_id: str, batch: ControlBatch, *, ttl_seconds: float = DEFAULT_PREVIEW_TTL_SECONDS):
        async with self.lock:
            existing = self.audit.preview_record(request_id)
            if existing is not None:
                existing = self._bound_record(request_id)
                self._check_not_expired(request_id, existing)
                original = ControlBatch.model_validate(existing["batch"])
                if (existing["status"] != "pending" or
                        self._intent(original) != self._intent(batch)):
                    raise ControlConflictError("请求号已有不同的控制操作，请重新发起。")
                preview = self.preview(original)
                if preview.optimistic_scope_hash != original.optimistic_scope_hash:
                    raise ControlConflictError("当前状态已发生变化，请刷新预览后再确认。", code="CONTROL_SCOPE_CONFLICT")
                return preview.model_copy(
                    update={
                        "preview_version": self._record_version(request_id, existing, preview.optimistic_scope_hash),
                        "expires_at": self._record_expiry(existing),
                    }
                )
            preview = self.preview(batch)
            if batch.optimistic_scope_hash and batch.optimistic_scope_hash != preview.optimistic_scope_hash:
                raise ControlConflictError("当前状态已发生变化，请刷新后再确认。", code="CONTROL_SCOPE_CONFLICT")
            return self._save_preview(request_id, batch, preview, ttl_seconds=ttl_seconds)

    async def apply_t0(self, batch: ControlBatch, *, request_id: str, verify: Callable | None = None):
        async with self.lock:
            if verify is not None:
                verify()
            preview = self.preview(batch)
            if preview.max_risk_tier != "T0":
                raise ValueError("该批次包含需要确认的控制项")
            receipt = await self.engine.commit_batch(self.runtime, batch, request_id=request_id)
            self._notify_receipt(receipt)
            return receipt

    def _notify_receipt(self, receipt):
        if receipt.status == "applied":
            if receipt.scope == "session" and receipt.undoable:
                self.audit.bind_batch_context(receipt.batch_id, self._session_context(
                    {diff.domain for diff in receipt.diffs if diff.reversible},
                ))
            changed = [diff.domain for diff in receipt.diffs if diff.kind == "action" or diff.before != diff.after]
            if changed:
                self.notify(changed, scope=receipt.scope, batch_id=receipt.batch_id)
                return True
        return False

    def _session_context(self, domains):
        generations = {}
        for domain in domains:
            state = self.registry.provider(domain).active_overrides(self.runtime)
            generations[domain] = [state.get("created_at"), state.get("schedule_id"), state.get("scope")]
        return {"authority": self.authority(), "generations": generations}

    def approval_summary(self, request_id: str) -> ControlApprovalSummary:
        record = self._bound_record(request_id)
        batch = ControlBatch.model_validate(record["batch"])
        status = record["status"]
        expires_at = self._record_expiry(record)
        if status == "pending" and expires_at is not None and time.time() > expires_at:
            self.audit.resolve_preview(request_id, "expired", {"reason": "expired"})
            status = "expired"
        preview = self.preview(batch)
        scope_hash = batch.optimistic_scope_hash or preview.optimistic_scope_hash
        resolution = record.get("resolution") or {}
        return ControlApprovalSummary(
            request_id=str(request_id),
            status=status,
            scope=batch.scope,
            scope_source=batch.scope_source,
            dual_scope=preview.dual_scope,
            max_risk_tier=preview.max_risk_tier,
            optimistic_scope_hash=scope_hash,
            preview_version=self._record_version(request_id, record, scope_hash),
            expires_at=expires_at,
            created_at=float(record.get("created_at") or 0.0),
            diffs=preview.diffs,
            blocked_t2_ops=preview.blocked_t2_ops,
            warnings=preview.warnings,
            executable_op_ids=[op.op_id for op in preview.executable_ops],
            resolved_by=resolution.get("actor"),
        )

    def list_approvals(self, *, limit: int = 30) -> list[ControlApprovalSummary]:
        authority = self.authority()
        items: list[ControlApprovalSummary] = []
        for record in self.audit.list_preview_records(limit=limit):
            binding = record.get("binding") or {}
            if binding.get("authority") != authority:
                continue
            try:
                items.append(self.approval_summary(record["request_id"]))
            except Exception:
                continue
        return items

    async def confirm(
        self,
        request_id: str,
        selected_op_ids: list[str],
        *,
        scope_override: ControlScope | None = None,
        actor: dict | None = None,
    ):
        async with self.lock:
            record = self._bound_record(request_id)
            if record["status"] == "applied":
                if actor is not None:
                    raise ControlConflictError("该控制操作已在其他入口确认，未重复执行。", code="CONTROL_ALREADY_APPLIED")
                resolution = record["resolution"]
                scope = scope_override or record["batch"]["scope"]
                if resolution["scope"] != scope or resolution["selected_op_ids"] != sorted(set(selected_op_ids)):
                    raise ControlConflictError("请求号已按其他选项确认")
                return ControlExecutionReceipt.model_validate(resolution["receipt"])
            self._check_not_expired(request_id, record)
            if record["status"] != "pending":
                raise ControlConflictError("该次控制调整已取消，请重新发起请求。", code="CONTROL_PREVIEW_CANCELLED")
            if self.audit.applied_batch_id(request_id):
                raise ControlConflictError("该次操作已记录执行，请核对原审计回执。")

            batch = ControlBatch.model_validate(record["batch"])
            original = self.preview(batch)
            if original.optimistic_scope_hash != batch.optimistic_scope_hash:
                raise ControlConflictError("当前状态已发生变化，请先刷新状态后再确认。", code="CONTROL_SCOPE_CONFLICT")
            scope = scope_override or batch.scope
            expected = record["binding"]["hashes"].get(scope)
            if not expected:
                raise ValueError("当前批次不支持切换到该作用域")
            if scope != batch.scope:
                batch = batch.model_copy(update={"scope": scope, "scope_source": "explicit", "optimistic_scope_hash": expected})
            preview = self.preview(batch)
            if preview.optimistic_scope_hash != expected:
                raise ControlConflictError("目标作用域已发生变化，请刷新状态后再确认。", code="CONTROL_SCOPE_CONFLICT")
            if set(selected_op_ids) - {op.op_id for op in preview.executable_ops}:
                raise ValueError("选择包含当前预览以外的控制项")
            receipt = await self.engine.commit_batch(
                self.runtime, batch, request_id=request_id, selected_op_ids=selected_op_ids,
            )
            self.audit.resolve_preview(request_id, "applied", {
                "scope": scope, "scope_source": batch.scope_source, "selected_op_ids": sorted(set(selected_op_ids)),
                "receipt": receipt.model_dump(mode="json"),
                "actor": actor or {"channel": "studio"},
            })
            if not self._notify_receipt(receipt):
                self.notify([op.domain for op in batch.ops], scope=receipt.scope, batch_id=receipt.batch_id)
            return receipt

    async def refresh(self, request_id: str, *, ttl_seconds: float = DEFAULT_PREVIEW_TTL_SECONDS):
        async with self.lock:
            record = self._bound_record(request_id)
            if record["status"] != "pending":
                raise ControlConflictError("该次调整已结束，请重新提出操作。")
            batch = ControlBatch.model_validate(record["batch"])
            return self._save_preview(request_id, batch, self.preview(batch), ttl_seconds=ttl_seconds)

    async def cancel(self, request_id: str, *, actor: dict | None = None):
        async with self.lock:
            record = self._bound_record(request_id)
            if record["status"] == "applied":
                raise ControlConflictError("该次控制调整已执行，无法取消。")
            if record["status"] == "pending":
                self.audit.resolve_preview(request_id, "cancelled", {"actor": actor or {"channel": "studio"}})
                self.notify([op["domain"] for op in record["batch"]["ops"]], action="cancelled")
            return {"request_id": request_id, "status": "cancelled"}

    async def undo(self, batch_id):
        async with self.lock:
            record = self.audit.get_batch(batch_id)
            if record is None:
                raise LookupError("找不到对应的控制执行记录")
            account, role, _, _ = _runtime_identity_tuple(self.runtime, record["scope"])
            if record["account_id"] != account or record["character_id"] != role:
                raise ControlConflictError("请切换回原账号和角色后再撤销。", code="CONTROL_SCOPE_CONFLICT")
            if record["scope"] == "session" and record["status"] == "applied":
                domains = {item["domain"] for item in record["before"] if item.get("reversible", True)}
                if domains and record["context"] != self._session_context(domains):
                    raise ControlConflictError("原临时覆盖或会话授权已结束，不能撤销到当前会话。", code="CONTROL_UNDO_CONFLICT")
            result = await self.engine.undo_batch(self.runtime, batch_id)
            if result.status == "undone":
                self.notify([op.domain for op in result.restored_ops], scope=record["scope"], action="undone", batch_id=batch_id)
            return result

    async def clear_overrides(self, domain):
        async with self.lock:
            provider = self.registry.provider(domain)
            persona_active = domain == "live" and self.registry.has_domain("persona") and bool(
                self.registry.provider("persona").active_overrides(self.runtime).get("active")
            )
            result = provider.clear_overrides(self.runtime)
            if inspect.isawaitable(result):
                result = await result
            domains = [domain]
            if persona_active:
                persona = self.registry.provider("persona")
                if persona.active_overrides(self.runtime).get("active"):
                    cleared = persona.clear_overrides(self.runtime)
                    if inspect.isawaitable(cleared):
                        await cleared
                domains.append("persona")
            self.notify(domains, action="cleared")
            return {"domain": domain, "cleared": True, "active_overrides": result}
