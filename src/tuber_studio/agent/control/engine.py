"""Control Plane execution engine: macro expansion, T0/T1/T2 triage, optimistic locks, rollback, and undo."""

from __future__ import annotations

import inspect
import json
import re
import time
from contextlib import ExitStack
from typing import Any
from uuid import uuid4

from ...core.control_plane import (
    BlockedT2Item,
    ControlBatch,
    ControlDiffItem,
    ControlExecutionReceipt,
    ControlFieldSpec,
    ControlOp,
    ControlPlanPreview,
    ControlScope,
    ControlUndoResult,
)
from .audit import ControlAuditStore
from .registry import ControlRegistry, _runtime_identity_tuple

_SCHEDULE_CREATIONS = frozenset({"schedule.create", "schedules.create"})


class ControlConflictError(ValueError):
    """Raised when optimistic scope hash or undo post-state conflicts with current state."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "CONTROL_CONFLICT",
        conflicts: list[dict[str, Any]] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.conflicts = conflicts or []


def _matches_json_type(value: Any, expected: str) -> bool:
    if expected == "null":
        return value is None
    if expected == "boolean":
        return isinstance(value, bool)
    if expected == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if expected == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if expected == "string":
        return isinstance(value, str)
    if expected == "array":
        return isinstance(value, list)
    if expected == "object":
        return isinstance(value, dict)
    return True


def _validate_against_schema(value: Any, schema: dict[str, Any], *, title: str) -> None:
    if not schema:
        return
    if "anyOf" in schema and isinstance(schema["anyOf"], list):
        errors: list[str] = []
        for branch in schema["anyOf"]:
            try:
                _validate_against_schema(value, branch, title=title)
                return
            except ValueError as err:
                errors.append(str(err))
        raise ValueError(errors[0] if errors else f"「{title}」参数格式无效")

    expected_type = schema.get("type")
    if isinstance(expected_type, list):
        if not any(_matches_json_type(value, t) for t in expected_type):
            raise ValueError(f"「{title}」类型不匹配，期望 {expected_type}")
    elif isinstance(expected_type, str):
        if not _matches_json_type(value, expected_type):
            raise ValueError(f"「{title}」类型不匹配，期望 {expected_type}")

    if "enum" in schema and value not in schema["enum"]:
        raise ValueError(f"「{title}」取值无效，可选：{schema['enum']}")

    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if "minimum" in schema and value < schema["minimum"]:
            raise ValueError(f"「{title}」不能小于 {schema['minimum']}")
        if "exclusiveMinimum" in schema and value <= schema["exclusiveMinimum"]:
            raise ValueError(f"「{title}」必须大于 {schema['exclusiveMinimum']}")
        if "maximum" in schema and value > schema["maximum"]:
            raise ValueError(f"「{title}」不能大于 {schema['maximum']}")
        if "exclusiveMaximum" in schema and value >= schema["exclusiveMaximum"]:
            raise ValueError(f"「{title}」必须小于 {schema['exclusiveMaximum']}")

    if isinstance(value, str):
        if "minLength" in schema and len(value) < schema["minLength"]:
            raise ValueError(f"「{title}」长度不能少于 {schema['minLength']} 个字符")
        if "maxLength" in schema and len(value) > schema["maxLength"]:
            raise ValueError(f"「{title}」长度不能超过 {schema['maxLength']} 个字符")
        if "pattern" in schema and not re.search(schema["pattern"], value):
            raise ValueError(f"「{title}」格式不符合要求")

    if isinstance(value, list):
        if "minItems" in schema and len(value) < schema["minItems"]:
            raise ValueError(f"「{title}」至少需要 {schema['minItems']} 项")
        if "maxItems" in schema and len(value) > schema["maxItems"]:
            raise ValueError(f"「{title}」最多允许 {schema['maxItems']} 项")
        item_schema = schema.get("items")
        if isinstance(item_schema, dict):
            for item in value:
                _validate_against_schema(item, item_schema, title=title)

    if isinstance(value, dict):
        props = schema.get("properties")
        required = schema.get("required") or []
        for req_key in required:
            if req_key not in value:
                raise ValueError(f"「{title}」缺少必填字段 {req_key}")
        if isinstance(props, dict):
            if schema.get("additionalProperties") is False:
                unknown = set(value) - set(props)
                if unknown:
                    raise ValueError(f"「{title}」包含未定义字段：{sorted(unknown)}")
            for key, subval in value.items():
                if key in props and isinstance(props[key], dict):
                    _validate_against_schema(subval, props[key], title=f"{title}.{key}")


def _validate_op(spec: ControlFieldSpec, op: ControlOp, scope: ControlScope) -> None:
    if spec.read_only:
        if op.value is not None or op.params:
            raise ValueError(f"「{spec.title}」为只读状态，不可修改")
        return
    if scope not in spec.allowed_scopes:
        raise ValueError(f"「{spec.title}」不支持作用域 {scope}")
    if spec.kind == "action" and op.value is None and not spec.value_schema.get("required"):
        # Actions like session.start or overrides.clear may take value=None or params
        return
    _validate_against_schema(op.value, spec.value_schema, title=spec.title)


async def _maybe_await(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


_SENSITIVE_ACTION_KEYS = frozenset(
    {
        "deployment",
        "character",
        "credentials",
        "token",
        "cookie",
        "business_host",
        "business_data",
        "inference_url",
        "provider_keys",
    }
)
_ACTION_AFTER_MAX_BYTES = 1024
_SAFE_SCHEDULE_DISPLAY_KEYS = (
    "id",
    "kind",
    "label",
    "status",
    "start_local_display",
    "end_local_display",
    "start_local",
    "end_local",
    "start_time",
    "end_time",
    "duration_minutes",
    "next_start_local_display",
    "weekday_labels",
    "scope_discovery",
    "scope_inbox",
    "stop_on_end",
    "end_behavior",
    "timezone",
    "session_override",
)


def _contains_sensitive_key(value: Any) -> bool:
    if isinstance(value, dict):
        for k, v in value.items():
            if str(k).lower() in _SENSITIVE_ACTION_KEYS or _contains_sensitive_key(v):
                return True
    elif isinstance(value, list):
        return any(_contains_sensitive_key(item) for item in value)
    return False


def _json_byte_size(value: Any) -> int:
    try:
        return len(json.dumps(value, ensure_ascii=False, default=str).encode("utf-8"))
    except Exception:
        return len(str(value).encode("utf-8"))


def _safe_fallback(fallback: Any) -> Any:
    if fallback is None or isinstance(fallback, (bool, int, float)):
        return fallback
    if isinstance(fallback, str) and _json_byte_size(fallback) <= _ACTION_AFTER_MAX_BYTES:
        return fallback
    if (
        isinstance(fallback, dict)
        and not _contains_sensitive_key(fallback)
        and _json_byte_size(fallback) <= _ACTION_AFTER_MAX_BYTES
    ):
        return fallback
    return True


def _sanitize_action_after(target: str, result: Any, fallback: Any) -> Any:
    """Project action execution results into compact, privacy-safe values for receipts & audit."""
    if result is None:
        return _safe_fallback(fallback)

    if target == "session.start":
        if isinstance(result, dict):
            state = result.get("state")
            return {
                "started": bool(result.get("started", True)),
                "state": str(state or "live"),
            }
        if isinstance(result, str):
            return result
        return _safe_fallback(fallback)

    if target in {"automation.start", "automation.stop"}:
        default_enabled = target == "automation.start"
        if isinstance(result, dict):
            policy = result.get("policy") if isinstance(result.get("policy"), dict) else {}
            enabled = result.get("enabled")
            if enabled is None:
                enabled = policy.get("enabled", default_enabled)
            if target == "automation.stop":
                enabled = False
            state = result.get("state") or ("running" if enabled else "off")
            out: dict[str, Any] = {
                "enabled": bool(enabled),
                "state": str(state),
            }
            if "emergency" in result or "emergency" in policy:
                out["emergency"] = bool(result.get("emergency", policy.get("emergency", False)))
            return out
        if isinstance(result, str):
            return result
        return _safe_fallback(fallback)

    if target in _SCHEDULE_CREATIONS or target == "schedules.update":
        if isinstance(result, dict) and any(
            k in result for k in ("id", "kind", "label", "status", "start_local_display", "end_local_display")
        ):
            projected = {
                key: result[key]
                for key in _SAFE_SCHEDULE_DISPLAY_KEYS
                if key in result and not _contains_sensitive_key(result[key])
            }
            if projected:
                return projected

    if target == "schedules.cancel" and isinstance(result, dict):
        if _contains_sensitive_key(result) or _json_byte_size(result) > _ACTION_AFTER_MAX_BYTES:
            compact = {k: result[k] for k in ("id", "kind", "label", "status") if k in result}
            return compact or _safe_fallback(fallback)

    if target.startswith("memory.public.") and isinstance(result, (str, bool)):
        return result

    if isinstance(result, (dict, list)):
        if _contains_sensitive_key(result) or _json_byte_size(result) > _ACTION_AFTER_MAX_BYTES:
            return _safe_fallback(fallback)
        return result

    return result


def _operations_master_enabled(prov: Any, runtime: Any) -> bool | None:
    try:
        return bool(prov.read_value(runtime, "automation.enabled", scope="session"))
    except Exception:
        return None


class ControlPlaneEngine:
    """Executes control batches with macro expansion, T0/T1/T2 gating, rollback, and drift-safe undo."""

    def __init__(self, registry: ControlRegistry, audit: ControlAuditStore) -> None:
        self.registry = registry
        self.audit = audit

    def _expand_batch_ops(self, ops: list[ControlOp]) -> list[ControlOp]:
        # Group by domain preserving first appearance order, run provider.expand_macros,
        # then deduplicate repeated field targets (last explicit op wins).
        by_domain: dict[str, list[ControlOp]] = {}
        domain_order: list[str] = []
        for op in ops:
            if op.domain not in by_domain:
                by_domain[op.domain] = []
                domain_order.append(op.domain)
            by_domain[op.domain].append(op)

        expanded: list[ControlOp] = []
        for domain in domain_order:
            prov = self.registry.provider(domain)
            expanded.extend(prov.expand_macros(by_domain[domain]))

        # Deduplicate repeated field ops per (domain, target): last explicit op overrides earlier preset expansion.
        deduped: list[ControlOp] = []
        seen_field_idx: dict[tuple[str, str], int] = {}
        for op in expanded:
            spec = self.registry.spec_for(op.domain, op.target)
            if spec is not None and spec.kind == "field":
                key = (op.domain, op.target)
                if key in seen_field_idx:
                    deduped[seen_field_idx[key]] = op
                    continue
                seen_field_idx[key] = len(deduped)
            deduped.append(op)
        return deduped

    def _collect_active_overrides(self, runtime: Any, domains: list[str]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for domain in domains:
            if not self.registry.has_domain(domain):
                continue
            ov = self.registry.provider(domain).active_overrides(runtime)
            if isinstance(ov, dict) and ov.get("active"):
                result[domain] = ov
        return result

    def _schedule_values(self, runtime, ops, scope):
        if scope != "schedule":
            return {}
        values = {}
        for domain in dict.fromkeys(op.domain for op in ops):
            validate = getattr(self.registry.provider(domain), "preview_schedule_batch", None)
            if callable(validate):
                values.update(validate(runtime, [op for op in ops if op.domain == domain]))
        return values

    def preview_batch(self, runtime: Any, batch: ControlBatch) -> ControlPlanPreview:
        """Deterministically expand macros, split T2 ops, validate values, and compute diffs & scope hash."""
        expanded = self._expand_batch_ops(batch.ops)
        has_schedule_create = any(op.target in _SCHEDULE_CREATIONS for op in expanded)
        has_ops_start = any(
            op.domain == "operations"
            and op.target in {"automation.start", "automation.enabled"}
            and op.value is True
            for op in expanded
        )

        executable_ops: list[ControlOp] = []
        diffs: list[ControlDiffItem] = []
        blocked_t2_ops: list[BlockedT2Item] = []
        warnings: list[str] = []
        touched_domains: list[str] = []
        ops_master_inactive_warning = False

        for op in expanded:
            if op.domain not in touched_domains:
                touched_domains.append(op.domain)
            prov = self.registry.provider(op.domain)
            spec = self.registry.spec_for(op.domain, op.target)
            if spec is None:
                raise ValueError(f"未知控制项：{op.domain}.{op.target}")

            bind_schedule = getattr(prov, "bind_schedule", None)
            if callable(bind_schedule):
                op = bind_schedule(op, batch.schedule_ref)
            tier = prov.resolve_risk_tier(op.target, op.value, op.params)
            if tier == "T2":
                blocked_t2_ops.append(
                    BlockedT2Item(
                        op_id=op.op_id,
                        domain=op.domain,
                        target=op.target,
                        title=spec.title,
                        risk_tier="T2",
                        settings_href=spec.settings_href or "#settings",
                        reason=f"「{spec.title}」属于高风险设置，需在工作台对应设置页手动操作。",
                    )
                )
                continue

            _validate_op(spec, op, batch.scope)
            before = prov.read_value(runtime, op.target, scope=batch.scope)
            preview_fn = getattr(prov, "preview_value", None)
            preview_val = (
                preview_fn(runtime, op.target, op.value, op.params, scope=batch.scope)
                if (not spec.read_only and callable(preview_fn))
                else None
            )
            if spec.read_only:
                after = before
                reversible = False
            elif preview_val is not None:
                after = preview_val
                reversible = (
                    False
                    if spec.kind == "action"
                    else not (batch.scope == "schedule" and has_schedule_create)
                )
            elif spec.kind == "action":
                after = op.value if op.value is not None else (dict(op.params) if op.params else True)
                reversible = False
            else:
                after = op.value
                # Schedule creation consumes field ops into a future schedule; Undo must never cancel schedules.
                reversible = not (batch.scope == "schedule" and has_schedule_create)

            # Clarify dormant pipeline configuration when autonomous operations master switch is off
            # so schedule/pipeline diffs never read like a misleading active-to-active no-op.
            if (
                op.domain == "operations"
                and op.target in {"pipelines.inbox_enabled", "pipelines.discovery_enabled"}
            ):
                master_enabled = _operations_master_enabled(prov, runtime)
                if master_enabled is False:
                    if batch.scope == "schedule" and has_schedule_create:
                        if before is True:
                            before = "未运行（总开关关闭）"
                        ops_master_inactive_warning = True
                    elif not has_ops_start:
                        ops_master_inactive_warning = True

            executable_ops.append(op)
            diffs.append(
                ControlDiffItem(
                    op_id=op.op_id,
                    domain=op.domain,
                    target=op.target,
                    title=spec.title,
                    kind=spec.kind,
                    risk_tier=tier,
                    allowed_scopes=list(spec.allowed_scopes),
                    before=before,
                    after=after,
                    reversible=reversible,
                    description=spec.description,
                )
            )

        # A blocked schedule cannot consume its staged fields. Never leave them queued for the next request.
        if batch.scope == "schedule":
            blocked_creates = {
                op.domain for op in blocked_t2_ops if op.target in _SCHEDULE_CREATIONS
            }
            if blocked_creates:
                kept = [
                    (op, diff) for op, diff in zip(executable_ops, diffs)
                    if op.domain not in blocked_creates or diff.kind == "action"
                ]
                if len(kept) != len(diffs):
                    warnings.append("排班包含高风险设置，关联的临时设置也未执行。")
                    executable_ops = [op for op, _ in kept]
                    diffs = [diff for _, diff in kept]
                    if "operations" in blocked_creates:
                        ops_master_inactive_warning = False
            creates = [op.domain for op in executable_ops if op.target in _SCHEDULE_CREATIONS]
            if any(diff.kind == "field" and creates.count(diff.domain) != 1 for diff in diffs):
                raise ValueError("排班字段必须与创建排班一同设置；已有排班请使用排班编辑入口")

        schedule_values = self._schedule_values(runtime, executable_ops, batch.scope)
        if schedule_values:
            diffs = [diff.model_copy(update={"after": schedule_values[diff.op_id]})
                     if diff.op_id in schedule_values else diff for diff in diffs]
        if not touched_domains:
            touched_domains = ["live"]
        scope_hash = self.registry.scope_hash(runtime, touched_domains, scope=batch.scope)
        max_tier = "T1" if any(d.risk_tier == "T1" for d in diffs) else "T0"
        dual_scope = bool(diffs) and all(
            "session" in d.allowed_scopes and "persistent" in d.allowed_scopes
            for d in diffs
        )
        if blocked_t2_ops and diffs:
            warnings.append("已跳过需在设置页手动操作的高风险项。")
        if ops_master_inactive_warning:
            if has_schedule_create:
                warnings.append("当前自主运营总开关处于关闭状态，以下管道设置将在排班时段内自动生效。")
            else:
                warnings.append("当前自主运营总开关处于关闭状态，调整管道开关后需开启自主运营才会生效。")

        return ControlPlanPreview(
            scope=batch.scope,
            scope_source=batch.scope_source,
            dual_scope=dual_scope,
            schedule_ref=(next(iter(schedule_values.values())) if len(schedule_values) == 1 else batch.schedule_ref),
            max_risk_tier=max_tier,
            optimistic_scope_hash=scope_hash,
            executable_ops=executable_ops,
            diffs=diffs,
            blocked_t2_ops=blocked_t2_ops,
            warnings=warnings,
        )

    async def _validate_selected(self, runtime, ops, scope):
        """Check live capabilities before any field changes, including during undo."""
        def identity():
            authority = getattr(getattr(runtime, "tasks", None), "scope", None)
            return authority() if callable(authority) else _runtime_identity_tuple(runtime, scope)

        for domain in dict.fromkeys(op.domain for op in ops):
            validate = getattr(self.registry.provider(domain), "validate_selected", None)
            if not callable(validate):
                continue
            before = identity()
            await validate(runtime, [op for op in ops if op.domain == domain])
            if before != identity():
                raise ControlConflictError("授权已变化，请重新发起调整。", code="CONTROL_SCOPE_CONFLICT")

    async def commit_batch(
        self,
        runtime: Any,
        batch: ControlBatch,
        *,
        request_id: str,
        selected_op_ids: list[str] | None = None,
    ) -> ControlExecutionReceipt:
        """Verify optimistic lock, apply executable ops sequentially with rollback on error, and record audit."""
        preview = self.preview_batch(runtime, batch)
        if batch.optimistic_scope_hash and batch.optimistic_scope_hash != preview.optimistic_scope_hash:
            raise ControlConflictError(
                "当前设置或会话状态已变化，请刷新后再确认。",
                code="CONTROL_SCOPE_CONFLICT",
            )

        if selected_op_ids is not None:
            selected_set = set(selected_op_ids)
            selected_pairs = [
                (op, diff)
                for op, diff in zip(preview.executable_ops, preview.diffs)
                if op.op_id in selected_set
            ]
        else:
            selected_pairs = list(zip(preview.executable_ops, preview.diffs))

        if not selected_pairs:
            domains = sorted({item.domain for item in preview.blocked_t2_ops} or {"live"})
            return ControlExecutionReceipt(
                batch_id=f"noop_{uuid4().hex[:12]}",
                request_id=str(request_id),
                scope=batch.scope,
                status="noop",
                max_risk_tier="T0",
                applied_ops=[],
                diffs=[],
                blocked_t2_ops=preview.blocked_t2_ops,
                active_overrides=self._collect_active_overrides(runtime, domains),
                undoable=False,
                undone_at=None,
                created_at=time.time(),
            )

        selected_ops = [op for op, _ in selected_pairs]
        selected_diffs = [diff for _, diff in selected_pairs]
        await self._validate_selected(runtime, selected_ops, batch.scope)
        if batch.scope == "schedule":
            creates = [op.domain for op in selected_ops if op.target in _SCHEDULE_CREATIONS]
            if any(
                diff.kind != "action" and "schedule" in diff.allowed_scopes and creates.count(diff.domain) != 1
                for diff in selected_diffs
            ):
                raise ValueError("排班临时设置需要同时选择对应的创建排班操作")
        # A partial confirmation may alter the effective schedule. Validate the
        # selected combination before staging any override or starting a run.
        schedule_values = self._schedule_values(runtime, selected_ops, batch.scope)
        if schedule_values:
            selected_pairs = [
                (op, diff.model_copy(update={"after": schedule_values[op.op_id]}))
                if op.op_id in schedule_values else (op, diff) for op, diff in selected_pairs
            ]
            selected_diffs = [diff for _, diff in selected_pairs]
        max_tier = "T1" if any(diff.risk_tier == "T1" for diff in selected_diffs) else "T0"

        account_id, character_id, _, _ = _runtime_identity_tuple(runtime, batch.scope)

        batch_id = uuid4().hex
        created_at = time.time()
        before_entries = [
            {
                "op_id": diff.op_id,
                "domain": diff.domain,
                "target": diff.target,
                "title": diff.title,
                "value": diff.before,
                "reversible": diff.reversible,
            }
            for diff in selected_diffs
        ]

        applied_entries: list[tuple[ControlOp, ControlDiffItem]] = []
        action_results: dict[str, Any] = {}
        try:
            with ExitStack() as stack:
                if batch.scope == "schedule":
                    for domain in dict.fromkeys(op.domain for op in selected_ops):
                        scope = getattr(self.registry.provider(domain), "schedule_batch", None)
                        if callable(scope):
                            stack.enter_context(scope(runtime))
                for op, diff in selected_pairs:
                    spec = self.registry.spec_for(op.domain, op.target)
                    if spec is not None and spec.read_only:
                        applied_entries.append((op, diff))
                        continue
                    prov = self.registry.provider(op.domain)
                    applied_result = await _maybe_await(
                        prov.apply_op(
                            runtime,
                            op,
                            scope=batch.scope,
                            schedule_ref=batch.schedule_ref,
                        )
                    )
                    action_results[op.op_id] = applied_result
                    applied_entries.append((op, diff))
        except Exception:
            for applied_op, applied_diff in reversed(applied_entries):
                if not applied_diff.reversible:
                    continue
                prov = self.registry.provider(applied_op.domain)
                rb_op = ControlOp(
                    op_id=f"rb_{applied_op.op_id}",
                    domain=applied_op.domain,
                    target=applied_op.target,
                    value=applied_diff.before,
                    params={"rollback_batch_id": batch_id},
                )
                try:
                    await _maybe_await(
                        prov.apply_op(
                            runtime,
                            rb_op,
                            scope=batch.scope,
                            schedule_ref=batch.schedule_ref,
                        )
                    )
                except Exception:
                    pass
            self.audit.record_batch(
                batch_id=batch_id,
                request_id=str(request_id),
                account_id=account_id,
                character_id=character_id,
                scope=batch.scope,
                max_risk_tier=max_tier,
                status="applied",
                ops=[op.model_dump(mode="json") for op in selected_ops],
                before=before_entries,
                after=[],
                created_at=created_at,
            )
            self.audit.mark_rolled_back(batch_id)
            raise

        final_diffs: list[ControlDiffItem] = []
        after_entries: list[dict[str, Any]] = []
        has_schedule_create = any(op.target in _SCHEDULE_CREATIONS for op in selected_ops)
        for op, diff in selected_pairs:
            prov = self.registry.provider(op.domain)
            actual_after = diff.after
            if diff.kind == "field" and not (batch.scope == "schedule" and has_schedule_create):
                try:
                    actual_after = prov.read_value(runtime, op.target, scope=batch.scope)
                except Exception:
                    actual_after = diff.after
            elif diff.kind == "action" and op.op_id in action_results:
                actual_after = _sanitize_action_after(op.target, action_results[op.op_id], diff.after)
            updated_diff = diff.model_copy(update={"after": actual_after})
            final_diffs.append(updated_diff)
            after_entries.append(
                {
                    "op_id": updated_diff.op_id,
                    "domain": updated_diff.domain,
                    "target": updated_diff.target,
                    "title": updated_diff.title,
                    "value": updated_diff.after,
                    "reversible": updated_diff.reversible,
                }
            )

        self.audit.record_batch(
            batch_id=batch_id,
            request_id=str(request_id),
            account_id=account_id,
            character_id=character_id,
            scope=batch.scope,
            max_risk_tier=max_tier,
            status="applied",
            ops=[op.model_dump(mode="json") for op in selected_ops],
            before=before_entries,
            after=after_entries,
            created_at=created_at,
        )

        domains = sorted({op.domain for op in selected_ops})
        return ControlExecutionReceipt(
            batch_id=batch_id,
            request_id=str(request_id),
            scope=batch.scope,
            status="applied",
            max_risk_tier=max_tier,
            applied_ops=selected_ops,
            diffs=final_diffs,
            blocked_t2_ops=preview.blocked_t2_ops,
            active_overrides=self._collect_active_overrides(runtime, domains),
            undoable=any(d.reversible for d in final_diffs),
            undone_at=None,
            created_at=created_at,
        )

    async def undo_batch(self, runtime: Any, batch_id: str) -> ControlUndoResult:
        """Undo reversible config/override ops in reverse order, refusing on drift or non-reversible batches."""
        record = self.audit.get_batch(batch_id)
        if record is None:
            raise LookupError(f"找不到控制审计记录：{batch_id}")
        if record["status"] == "undone":
            return ControlUndoResult(
                batch_id=batch_id,
                status="already_undone",
                restored_ops=[],
                conflicts=[],
                undone_at=record["undone_at"],
                error="该次改动已经撤销过。",
            )
        if record["status"] != "applied":
            return ControlUndoResult(
                batch_id=batch_id,
                status="not_reversible",
                restored_ops=[],
                conflicts=[],
                undone_at=None,
                error="该控制记录未处于可撤销状态。",
            )

        before_items = record["before"]
        after_items = record["after"]
        reversible_indices = [
            idx
            for idx, item in enumerate(before_items)
            if item.get("reversible", True) and idx < len(after_items)
        ]
        if not reversible_indices:
            return ControlUndoResult(
                batch_id=batch_id,
                status="not_reversible",
                restored_ops=[],
                conflicts=[],
                undone_at=None,
                error="该批次仅包含开播或排班等不可逆动作，不支持自动撤销。",
            )

        scope: ControlScope = record["scope"]
        conflicts: list[dict[str, Any]] = []
        for idx in reversible_indices:
            after_item = after_items[idx]
            prov = self.registry.provider(after_item["domain"])
            current = prov.read_value(runtime, after_item["target"], scope=scope)
            if current != after_item["value"]:
                conflicts.append(
                    {
                        "target": after_item["target"],
                        "title": after_item.get("title", after_item["target"]),
                        "expected": after_item["value"],
                        "current": current,
                    }
                )
        if conflicts:
            return ControlUndoResult(
                batch_id=batch_id,
                status="conflict",
                restored_ops=[],
                conflicts=conflicts,
                undone_at=None,
                error="相关配置在执行后已被再次修改，为避免覆盖最新设置已拒绝撤销。",
            )

        undo_ops = [
            ControlOp(
                op_id=f"undo_{before_item['op_id']}",
                domain=before_item["domain"],
                target=before_item["target"],
                value=before_item["value"],
                params={"undo_batch_id": batch_id},
            )
            for before_item in (before_items[idx] for idx in reversed(reversible_indices))
        ]
        await self._validate_selected(runtime, undo_ops, scope)
        restored: list[ControlDiffItem] = []
        for idx, undo_op in zip(reversed(reversible_indices), undo_ops):
            before_item = before_items[idx]
            after_item = after_items[idx]
            prov = self.registry.provider(before_item["domain"])
            await _maybe_await(prov.apply_op(runtime, undo_op, scope=scope, schedule_ref=None))
            spec = self.registry.spec_for(before_item["domain"], before_item["target"])
            restored.append(
                ControlDiffItem(
                    op_id=undo_op.op_id,
                    domain=before_item["domain"],
                    target=before_item["target"],
                    title=before_item.get("title", spec.title if spec else before_item["target"]),
                    kind="field",
                    risk_tier="T0",
                    allowed_scopes=[scope],
                    before=after_item["value"],
                    after=before_item["value"],
                    reversible=True,
                    description=spec.description if spec else "",
                )
            )

        updated = self.audit.mark_undone(batch_id)
        return ControlUndoResult(
            batch_id=batch_id,
            status="undone",
            restored_ops=restored,
            conflicts=[],
            undone_at=updated["undone_at"] if updated else time.time(),
            error=None,
        )
