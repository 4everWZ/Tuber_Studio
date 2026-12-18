"""Shared owner resource control. Domain plugins own effective state and revision receipts."""

import asyncio
import time
from contextlib import suppress
from uuid import uuid4

from ...core.models import content_hash
from ...core.resource_plugins import ResourceCapability, ResourceProposal, ResourceState, ResourceUndo
from ...persona.memory.observations import assert_safe_observation_text
from .audit import ControlAuditStore
from .resource_control import ProposalControl
from .resource_design import draft_edits
from .resource_ledger import ProposalLedger, owner_key
from .updates import ControlUpdates

PREVIEW_SECONDS = 30 * 60


class ResourceConflict(ValueError):
    pass


class ResourceService:
    def __init__(self, runtime, *, command_id):
        self.runtime = runtime
        self.command_id = command_id
        self.registry = runtime.plugins.get_registry("resource")
        self.audit = ControlAuditStore(runtime.store)
        self.ledger = ProposalLedger(runtime.store)
        self._lock = asyncio.Lock()
        self._worker = None
        self._committing = None

    @property
    def identity(self):
        return self.runtime.tasks.identity

    def _owner(self):
        return owner_key(self.identity.principal, *self.identity.binding()[:2])

    def _authority(self, plugin_id, origin):
        scope = self.identity()
        domains = [(self.registry, plugin_id)]
        if origin == "chat":
            domains.append((self.runtime.plugins.get_registry("skill"), self.command_id))
        stamp = [scope]
        for registry, name in domains:
            if not registry.is_enabled(name):
                raise ResourceConflict("编辑能力已停用")
            stamp.append((name, registry.generation(name), registry.get_meta(name).version))
        return content_hash(stamp)

    def _call(self, plugin_id, fn):
        if not self.registry.is_enabled(plugin_id):
            raise ResourceConflict("编辑能力不可用")

        def invoke():
            try:
                return fn(self.registry.get(plugin_id))
            except ValueError as exc:
                return exc

        result = self.registry.run_isolated(plugin_id, invoke, timeout_seconds=None, mark_success=False)
        if not result.ok:
            raise ValueError("资源插件暂时不可用，请检查插件状态")
        if isinstance(result.result, ValueError):
            raise result.result
        return result.result

    def _capability(self, plugin_id):
        def describe(plugin):
            return ResourceCapability(
                id=plugin_id, title=plugin.meta.name, keywords=list(plugin.keywords),
                fields=plugin.fields(), resource_id=plugin.active_resource_id(),
            )
        return self._call(plugin_id, describe)

    def catalog(self):
        capabilities = []
        for meta in self.registry.list_meta():
            with suppress(ValueError):
                capabilities.append(self._capability(meta.id))
        return capabilities

    def _read(self, plugin_id, resource_id):
        capability = self._capability(plugin_id)
        if resource_id != capability.resource_id:
            raise ResourceConflict("当前资源已切换，请重新选择")
        return capability, self._call(plugin_id, lambda plugin: plugin.snapshot(resource_id))

    def _history(self, plugin_id, resource_id):
        return self._call(plugin_id, lambda plugin: plugin.history(resource_id))

    def state(self, plugin_id, resource_id):
        cap, snap = self._read(plugin_id, resource_id)
        history = self._history(plugin_id, resource_id)
        rows = self.ledger.recent(self._owner(), plugin_id, resource_id)
        proposals = [self._resolve(row, snap, history) for row in rows]
        return ResourceState(capability=cap, snapshot=snap, history=history, proposals=proposals)

    def _resolve(self, row, snapshot=None, history=None):
        item = ResourceProposal.model_validate_json(row["payload"])
        if item.status != "pending" or self._committing == item.id:
            return item
        # A crash after the domain commit must never authorize a second write.
        if self.registry.is_enabled(item.plugin_id):
            if snapshot is None:
                _, snapshot = self._read(item.plugin_id, item.resource_id)
            if history is None:
                history = self._history(item.plugin_id, item.resource_id)
            for revision in history:
                if revision.proposal_id == item.id:
                    return self._applied(item, revision, self.audit.applied_batch_id(item.id))
        if time.time() >= item.expires_at:
            return self.ledger.transition(item, "expired")
        if (snapshot is None or snapshot.revision != item.expected_revision
                or not self._granted(item, row)):
            return self.ledger.transition(item, "conflict")
        return item

    def _granted(self, item, row):
        try:
            return self._authority(item.plugin_id, item.origin) == row["authority"]
        except ResourceConflict:
            return False

    def get(self, proposal_id):
        _, _, row = self.ledger.load(self._owner(), proposal_id)
        return self._resolve(row)

    def experiences(self, account_id, character_id):
        scope = self.identity.binding()[:3]
        if (str(account_id or ""), character_id) != tuple(scope[:2]):
            return []
        if not self.runtime.daily_memory.preference(scope)["enabled"]:
            return []
        records = []
        for row in self.ledger.applied(self._owner()):
            item = ResourceProposal.model_validate_json(row["payload"])
            with suppress(ValueError):
                _, current = self._read(item.plugin_id, item.resource_id)
                records.append((item, row["updated_at"], current.revision == item.revision))
        return records

    def _begin(self, plugin_id, resource_id, request, origin, verify):
        verify()
        owner = self._owner()
        fingerprint = content_hash([plugin_id, resource_id, origin, request.model_dump()])
        previous = self.ledger.by_request(owner, request.request_id, fingerprint)
        if previous:
            return self.get(previous)
        cap, snapshot = self._read(plugin_id, resource_id)
        if request.expected_revision != snapshot.revision:
            raise ResourceConflict("当前修订已变化，请刷新后重新预览")
        return owner, fingerprint, cap, snapshot, self._authority(plugin_id, origin)

    async def design(self, plugin_id, resource_id, request, *, verify, model, origin="chat"):
        context = self._begin(plugin_id, resource_id, request, origin, verify)
        if isinstance(context, ResourceProposal):
            return context
        _, _, capability, snapshot, _ = context
        assert_safe_observation_text(request.goal, field_name="目标")
        patch, rationale = await draft_edits(model, request, capability, snapshot)
        assert_safe_observation_text(rationale, field_name="设计理由")
        return self._preview(context, request, origin, verify, patch, rationale)

    def undo(self, plugin_id, resource_id, request, *, verify, origin="chat"):
        context = self._begin(plugin_id, resource_id, request, origin, verify)
        if isinstance(context, ResourceProposal):
            return context
        if request.revision != request.expected_revision:
            raise ResourceConflict("只能撤销当前修订")
        return self._preview(context, request, origin, verify, {}, "按记录恢复修改前的内容。")

    def _preview(self, context, request, origin, verify, patch, rationale):
        owner, fingerprint, cap, snapshot, authority = context
        verify()
        if authority != self._authority(cap.id, origin) or owner != self._owner():
            raise ResourceConflict("授权范围已变化，请重新预览")
        _, current = self._read(cap.id, cap.resource_id)
        if current.revision != snapshot.revision:
            raise ResourceConflict("生成期间发生修改，请重新预览")
        undo = isinstance(request, ResourceUndo)
        revision = request.revision if undo else ""
        duration = None if undo else request.duration_minutes
        suggestion = not undo and request.proposal_only
        spec, plan = self._call(cap.id, lambda plugin: (
            plugin.control_spec(), plugin.preview(
                cap.resource_id, patch, undo_revision=revision, duration_minutes=duration,
            ),
        ))
        allowed = {field.path for field in cap.fields} if undo else set(patch)
        if not plan.changes or any(change.path not in allowed for change in plan.changes):
            raise ValueError("修改超出所选范围，请先处理临时覆盖或重新选择字段")
        now = time.time()
        item = ResourceProposal(
            id=uuid4().hex, resource_id=cap.resource_id, plugin_id=cap.id, title=cap.title,
            goal=f"撤销{cap.title}的当前修订" if undo else request.goal.strip(), rationale=rationale,
            status="suggestion" if suggestion else "pending", changes=plan.changes, impacts=plan.impacts,
            origin=origin, expected_revision=current.revision, undo_revision=revision,
            duration_minutes=duration, created_at=now, expires_at=None if suggestion else now + PREVIEW_SECONDS,
        )
        if suggestion:
            return item
        lock = ProposalControl(spec, item, self.audit).preview(self.runtime)
        verify()
        saved = self.ledger.save(owner, request.request_id, fingerprint, item, patch, authority, lock)
        return item if saved == item.id else self.get(saved)

    def cancel(self, proposal_id, *, verify):
        verify()
        item = self.get(proposal_id)
        if item.id == self._committing:
            raise ResourceConflict("正在执行已确认的方案，请核对回执")
        if item.status not in ("pending", "cancelled"):
            raise ResourceConflict("只能取消待确认的方案")
        return self.ledger.transition(item, "cancelled")

    def feedback(self, proposal_id, text, *, verify):
        verify()
        assert_safe_observation_text(text, field_name="反馈")
        return self.ledger.feedback(self.get(proposal_id), text)

    def _applied(self, item, revision, batch_id=""):
        return self.ledger.transition(
            item, "applied", revision=revision.revision, batch_id=batch_id, expires_at=revision.expires_at,
        )

    async def confirm(self, proposal_id, *, verify):
        async with self._lock:
            verify()
            owner = self._owner()
            _, patch, row = self.ledger.load(owner, proposal_id)
            item = self._resolve(row)
            if item.status != "pending":
                return item
            target = item.plugin_id
            spec = self._call(target, lambda plugin: plugin.control_spec())

            def guard():
                verify()
                if (owner != self._owner() or not self._granted(item, row)
                        or self.ledger.load(owner, proposal_id)[0].status != "pending"
                        or time.time() >= item.expires_at):
                    raise ResourceConflict("授权或预览已失效")
                _, current = self._read(target, item.resource_id)
                if current.revision != item.expected_revision:
                    raise ResourceConflict("当前修订已变化")
                plan = self._call(target, lambda plugin: plugin.preview(
                    item.resource_id, patch, undo_revision=item.undo_revision,
                    duration_minutes=item.duration_minutes,
                ))
                if plan.changes != item.changes or plan.impacts != item.impacts:
                    raise ResourceConflict("修改内容或影响已变化，请重新预览")

            async def commit_domain():
                return await self.registry.get(target).apply(
                    item.resource_id, patch, expected_revision=item.expected_revision, proposal_id=item.id,
                    verify=guard, undo_revision=item.undo_revision, duration_minutes=item.duration_minutes,
                )

            async def apply():
                guard()
                result = await self.registry.arun_isolated(target, commit_domain, timeout_seconds=None)
                if result.ok and getattr(result.result, "proposal_id", None) == item.id:
                    return result.result
                # A failed refresh after a durable commit is not a rollback.
                for revision in self._history(target, item.resource_id):
                    if revision.proposal_id == item.id:
                        return revision
                guard()
                raise ValueError("提交未得到有效回执，请核对修订记录")

            control = ProposalControl(spec, item, self.audit, apply=apply)
            try:
                self._committing = item.id
                try:
                    revision, batch_id = await control.commit(self.runtime, row["scope_hash"])
                finally:
                    self._committing = None
            except ResourceConflict:
                return self.ledger.transition(item, "conflict")
            except ValueError:
                resolved = self.get(item.id)
                if resolved.status != "pending":
                    return resolved
                raise
            updated = self._applied(item, revision, batch_id)
            ControlUpdates.for_runtime(self.runtime).notify(
                domains=[spec.domain], scope=control.batch.scope, batch_id=batch_id,
            )
            return updated

    async def expire(self):
        # Removing expired grants remains necessary after ordinary editing has been disabled.
        async def cleanup(plugin_id):
            await self.registry.get(plugin_id).expire()

        for meta in self.registry.list_meta():
            await self.registry.arun_isolated(meta.id, cleanup, meta.id, timeout_seconds=None, mark_success=False)

    async def _maintain(self):
        while True:
            await asyncio.sleep(10)
            await self.expire()

    async def open(self):
        await self.expire()
        self._worker = asyncio.create_task(self._maintain())

    async def close(self):
        if self._worker is not None:
            self._worker.cancel()
            with suppress(asyncio.CancelledError):
                await self._worker
            self._worker = None
