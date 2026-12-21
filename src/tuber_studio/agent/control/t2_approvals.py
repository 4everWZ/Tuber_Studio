"""Dedicated restricted two-step T2 approval service for registered operations auto-publish/auto-send switches."""

from __future__ import annotations

import json
import secrets
import time
from collections.abc import Callable
from typing import Any
from uuid import uuid4

from ...core.control_plane import (
    RESTRICTED_T2_OPERATION_TARGETS,
    T2ApprovalSummary,
)
from ...core.models import content_hash
from ...core.store import dump
from ...operations.facade import operations_facade
from .engine import ControlConflictError
from .registry import _runtime_identity_tuple

DEFAULT_T2_TTL_SECONDS = 180.0
MAX_T2_TTL_SECONDS = 300.0

_SCHEMA = """
CREATE TABLE IF NOT EXISTS control_t2_approvals(
    approval_id TEXT PRIMARY KEY,
    request_id TEXT NOT NULL UNIQUE,
    authority_json TEXT NOT NULL,
    domain TEXT NOT NULL,
    target TEXT NOT NULL,
    title TEXT NOT NULL,
    before_value INTEGER NOT NULL,
    after_value INTEGER NOT NULL,
    state_hash TEXT NOT NULL,
    preview_version TEXT NOT NULL,
    second_confirm_hash TEXT NOT NULL,
    origin_source TEXT NOT NULL,
    origin_channel TEXT NOT NULL DEFAULT '',
    origin_thread_id TEXT NOT NULL DEFAULT '',
    origin_owner_uid TEXT NOT NULL DEFAULT '',
    origin_binding TEXT NOT NULL DEFAULT '',
    origin_account_epoch TEXT NOT NULL DEFAULT '',
    reason TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'pending',
    created_at REAL NOT NULL,
    expires_at REAL NOT NULL,
    resolved_at REAL,
    audit_batch_id TEXT NOT NULL DEFAULT '',
    resolved_by_json TEXT,
    resolution_reason TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS control_t2_approvals_lookup
    ON control_t2_approvals(status, expires_at, created_at DESC);
UPDATE control_t2_approvals
   SET status='stale', resolution_reason='进程中断，原高危确认已失效'
 WHERE status='processing';
"""

_DEDICATED_WORKBENCH_ONLY_PREFIXES = (
    "system.bilibili_login",
    "system.provider_credentials",
    "system.gateway_endpoint",
    "system.owner_binding",
    "system.database_cleanup",
    "system.backup_rotation",
    "system.cache.",
    "system.replay.",
)


class T2ApprovalService:
    """Strict two-step approval gate exclusively for registered operations auto-publish & DM auto-send switches."""

    def __init__(self, controls: Any) -> None:
        self.controls = controls
        self.runtime = controls.runtime
        self.store = controls.runtime.store
        self.db = self.store.db
        with self.store._lock, self.db:
            self.db.executescript(_SCHEMA)

    def _validate_target(self, domain: str, target: str, value: Any) -> Any:
        cleaned = (target or "").strip()
        if cleaned.startswith("system.social.") or cleaned.startswith("social."):
            raise ValueError("高危确认通道禁止修改渠道自身授权，请在工作台设置页手动操作")
        if any(cleaned == prefix or cleaned.startswith(prefix) for prefix in _DEDICATED_WORKBENCH_ONLY_PREFIXES):
            raise ValueError("登录、凭据、号主绑定与清库必须通过工作台专用流程操作")
        if domain != "operations" or cleaned not in RESTRICTED_T2_OPERATION_TARGETS:
            raise ValueError("该通道仅受理已注册运营自动发布与私信自动发送 T2 开关，普通 T0/T1 请走常规控制面")
        if type(value) is not bool:
            raise ValueError("目标开关取值必须为布尔值")
        spec = self.controls.registry.spec_for("operations", cleaned)
        if spec is None or spec.risk_tier != "T2" or spec.allowed_scopes != ["persistent"]:
            raise ValueError("目标未注册为受保护的持久 T2 运营开关")
        return spec

    def _assert_not_emergency(self) -> None:
        ops = getattr(self.runtime, "operations", None)
        if ops is not None and callable(getattr(ops, "policy", None)):
            if ops.policy().get("emergency"):
                raise ValueError("紧急停止中，禁止创建或确认高风险自动外发开关")

    def _current_target_state(self, target: str) -> tuple[bool, str]:
        prov = self.controls.registry.provider("operations")
        before = bool(prov.read_value(self.runtime, target, scope="persistent"))
        snapshot = prov.read_snapshot(self.runtime, scope="persistent")
        section = target.split(".", 1)[0]
        section_snapshot = snapshot.get(section)
        authority = list(self.controls.authority())
        state_hash = content_hash([authority, target, before, section_snapshot])
        return before, state_hash

    @staticmethod
    def _row_to_summary(row: Any, *, second_confirm_token: str = "") -> T2ApprovalSummary:
        data = dict(row)
        return T2ApprovalSummary(
            approval_id=data["approval_id"],
            request_id=data["request_id"],
            status=data["status"],
            domain="operations",
            target=data["target"],
            title=data["title"],
            risk_tier="T2",
            scope="persistent",
            before=bool(data["before_value"]),
            after=bool(data["after_value"]),
            preview_version=data["preview_version"],
            state_hash=data["state_hash"],
            origin_source=data["origin_source"],
            origin_channel=data["origin_channel"],
            origin_thread_id=data["origin_thread_id"],
            reason=data["reason"],
            created_at=float(data["created_at"]),
            expires_at=float(data["expires_at"]),
            second_confirm_token=second_confirm_token,
            audit_batch_id=data["audit_batch_id"],
            resolved_by=json.loads(data["resolved_by_json"]) if data.get("resolved_by_json") else None,
            resolution_reason=data["resolution_reason"],
        )

    def _expire_stale_rows(self) -> None:
        now = time.time()
        with self.store._lock, self.db:
            self.db.execute(
                "UPDATE control_t2_approvals SET status='expired', resolved_at=?, resolution_reason='已超过短时效有效期' "
                "WHERE status='pending' AND expires_at<=?",
                (now, now),
            )

    def _load_bound_row(self, approval_id: str) -> dict[str, Any]:
        self._expire_stale_rows()
        row = self.db.execute(
            "SELECT * FROM control_t2_approvals WHERE approval_id=?",
            (str(approval_id),),
        ).fetchone()
        if row is None:
            raise LookupError("找不到对应的高危 T2 审批记录。")
        data = dict(row)
        if json.loads(data["authority_json"]) != list(self.controls.authority()):
            if data["status"] == "pending":
                with self.store._lock, self.db:
                    self.db.execute(
                        "UPDATE control_t2_approvals SET status='stale', resolved_at=?, resolution_reason='账号、角色或号主授权已变化' "
                        "WHERE approval_id=? AND status='pending'",
                        (time.time(), approval_id),
                    )
            raise ControlConflictError(
                "账号、角色版本或号主授权已变化，旧高危审批已失效，请重新发起。",
                code="CONTROL_SCOPE_CONFLICT",
            )
        return data

    def allowed_specs(self) -> list[dict[str, Any]]:
        """List registered operations auto-publish/auto-send switches eligible for dedicated T2 confirmation."""
        prov = self.controls.registry.provider("operations")
        out = []
        for target in sorted(RESTRICTED_T2_OPERATION_TARGETS):
            spec = self.controls.registry.spec_for("operations", target)
            if spec is None or spec.risk_tier != "T2":
                continue
            current = bool(prov.read_value(self.runtime, target, scope="persistent"))
            out.append(
                {
                    "domain": "operations",
                    "target": target,
                    "title": spec.title,
                    "risk_tier": "T2",
                    "scope": "persistent",
                    "current": current,
                }
            )
        return out

    async def stage(
        self,
        *,
        domain: str = "operations",
        target: str,
        value: bool,
        request_id: str = "",
        ttl_seconds: float = DEFAULT_T2_TTL_SECONDS,
        reason: str = "",
        origin_source: str = "studio_api",
        origin_channel: str = "",
        origin_thread_id: str = "",
        origin_owner_uid: str = "",
        origin_binding: str = "",
        origin_account_epoch: str = "",
        include_confirm_token: bool = True,
    ) -> T2ApprovalSummary:
        async with self.controls.lock:
            self._assert_not_emergency()
            spec = self._validate_target(domain, target, value)
            ttl = max(30.0, min(MAX_T2_TTL_SECONDS, float(ttl_seconds)))
            req_id = (request_id or uuid4().hex).strip()
            existing = self.db.execute(
                "SELECT * FROM control_t2_approvals WHERE request_id=?",
                (req_id,),
            ).fetchone()
            if existing is not None:
                raise ControlConflictError("该请求编号已创建高危审批，禁止重复提交。")

            before, state_hash = self._current_target_state(spec.target)
            now = time.time()
            expires_at = now + ttl
            approval_id = uuid4().hex
            preview_version = content_hash(
                [approval_id, req_id, spec.target, before, bool(value), state_hash, round(expires_at, 3)]
            )
            confirm_token = "T2-" + secrets.token_hex(8).upper()
            authority = list(self.controls.authority())

            with self.store._lock, self.db:
                self.db.execute(
                    """INSERT INTO control_t2_approvals(
                        approval_id, request_id, authority_json, domain, target, title,
                        before_value, after_value, state_hash, preview_version, second_confirm_hash,
                        origin_source, origin_channel, origin_thread_id, origin_owner_uid,
                        origin_binding, origin_account_epoch, reason, status, created_at, expires_at
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,'pending',?,?)""",
                    (
                        approval_id,
                        req_id,
                        dump(authority),
                        "operations",
                        spec.target,
                        spec.title,
                        int(before),
                        int(bool(value)),
                        state_hash,
                        preview_version,
                        content_hash(confirm_token),
                        origin_source,
                        origin_channel,
                        origin_thread_id,
                        origin_owner_uid,
                        origin_binding,
                        origin_account_epoch,
                        reason,
                        now,
                        expires_at,
                    ),
                )
            row = self.db.execute(
                "SELECT * FROM control_t2_approvals WHERE approval_id=?",
                (approval_id,),
            ).fetchone()
            self.controls.notify(["operations"], action="staged", scope="persistent")
            return self._row_to_summary(row, second_confirm_token=confirm_token if include_confirm_token else "")

    async def issue_studio_challenge(self, approval_id: str) -> T2ApprovalSummary:
        """Mint a fresh one-time second-confirmation token for the authenticated Studio workbench."""
        async with self.controls.lock:
            row = self._load_bound_row(approval_id)
            if row["status"] != "pending":
                raise ControlConflictError("该高危审批已结束或已失效，无法继续二次确认。")
            if time.time() > float(row["expires_at"]):
                self._expire_stale_rows()
                raise ControlConflictError("该高危审批已过期，请重新发起。", code="CONTROL_PREVIEW_EXPIRED")
            before, current_hash = self._current_target_state(row["target"])
            if before != bool(row["before_value"]) or current_hash != row["state_hash"]:
                with self.store._lock, self.db:
                    self.db.execute(
                        "UPDATE control_t2_approvals SET status='stale', resolved_at=?, resolution_reason='预览后底层配置已变更' "
                        "WHERE approval_id=? AND status='pending'",
                        (time.time(), approval_id),
                    )
                raise ControlConflictError("预览后目标设置已变化，请重新发起高危预览。", code="CONTROL_SCOPE_CONFLICT")
            token = "T2-" + secrets.token_hex(8).upper()
            with self.store._lock, self.db:
                self.db.execute(
                    "UPDATE control_t2_approvals SET second_confirm_hash=? WHERE approval_id=? AND status='pending'",
                    (content_hash(token), approval_id),
                )
            fresh = self.db.execute(
                "SELECT * FROM control_t2_approvals WHERE approval_id=?",
                (approval_id,),
            ).fetchone()
            return self._row_to_summary(fresh, second_confirm_token=token)

    def get(self, approval_id: str) -> T2ApprovalSummary:
        row = self._load_bound_row(approval_id)
        return self._row_to_summary(row)

    def list(self, *, limit: int = 30) -> list[T2ApprovalSummary]:
        self._expire_stale_rows()
        authority = list(self.controls.authority())
        rows = self.db.execute(
            "SELECT * FROM control_t2_approvals ORDER BY created_at DESC LIMIT ?",
            (max(1, int(limit)),),
        ).fetchall()
        items: list[T2ApprovalSummary] = []
        for row in rows:
            if json.loads(row["authority_json"]) != authority:
                continue
            items.append(self._row_to_summary(row))
        return items

    async def _apply_domain_switch(self, target: str, value: bool) -> Any:
        facade = operations_facade(self.runtime)
        if target.startswith("browsing."):
            field = target.split(".", 1)[1]
            return await facade.configure_discovery({field: value}, scope="persistent")
        if target == "messages.auto_send":
            return await facade.configure_messages({"auto_send": value}, scope="persistent")
        if target == "dynamics.auto_publish":
            return await facade.configure_dynamics({"auto_publish": value}, scope="persistent")
        raise ValueError(f"不支持的高危目标：{target}")

    async def confirm(
        self,
        approval_id: str,
        *,
        preview_version: str,
        expected_value: bool,
        confirm_token: str = "",
        external_actor: dict[str, Any] | None = None,
        verify_external: Callable[[], None] | None = None,
    ) -> T2ApprovalSummary:
        async with self.controls.lock:
            self._assert_not_emergency()
            row = self._load_bound_row(approval_id)
            if row["status"] == "applied":
                raise ControlConflictError("该高危 T2 操作已执行，禁止重复确认。", code="CONTROL_ALREADY_APPLIED")
            if row["status"] == "expired" or time.time() > float(row["expires_at"]):
                self._expire_stale_rows()
                raise ControlConflictError("该高危 T2 审批已过期，请重新发起。", code="CONTROL_PREVIEW_EXPIRED")
            if row["status"] != "pending":
                raise ControlConflictError("该高危 T2 审批已取消或已失效，未执行。", code="CONTROL_PREVIEW_CANCELLED")

            if preview_version != row["preview_version"]:
                raise ControlConflictError("预览版本不匹配，已拒绝执行。", code="CONTROL_SCOPE_CONFLICT")
            if type(expected_value) is not bool or expected_value != bool(row["after_value"]):
                with self.store._lock, self.db:
                    self.db.execute(
                        "UPDATE control_t2_approvals SET status='stale', resolved_at=?, resolution_reason='确认值与预览目标值不一致' "
                        "WHERE approval_id=? AND status='pending'",
                        (time.time(), approval_id),
                    )
                raise ControlConflictError("预览后目标值被修改，已拒绝执行，请重新预览。", code="CONTROL_SCOPE_CONFLICT")

            if external_actor is None:
                if not confirm_token or not secrets.compare_digest(
                    content_hash(confirm_token.strip()), row["second_confirm_hash"]
                ):
                    raise PermissionError("缺少有效的一次性二次确认令牌，已拒绝执行。")
                actor = {"channel": "studio", "method": "two_step_token"}
            else:
                if not callable(verify_external):
                    raise PermissionError("外部高危确认缺少运行时鉴权校验。")
                verify_external()
                if row["origin_channel"] and (
                    external_actor.get("channel") != row["origin_channel"]
                    or (row["origin_thread_id"] and external_actor.get("thread_id") != row["origin_thread_id"])
                    or (row["origin_owner_uid"] and external_actor.get("owner_uid") != row["origin_owner_uid"])
                    or (row["origin_binding"] and external_actor.get("binding") != row["origin_binding"])
                    or (row["origin_account_epoch"] and external_actor.get("account_epoch") != row["origin_account_epoch"])
                ):
                    raise ControlConflictError("外部高危确认与原申请会话、号主绑定或权限代次不匹配。", code="CONTROL_SCOPE_CONFLICT")
                actor = dict(external_actor)

            # Re-verify domain state has NOT drifted since preview!
            current_before, current_hash = self._current_target_state(row["target"])
            if current_before != bool(row["before_value"]) or current_hash != row["state_hash"]:
                with self.store._lock, self.db:
                    self.db.execute(
                        "UPDATE control_t2_approvals SET status='stale', resolved_at=?, resolution_reason='预览后底层设置已变更' "
                        "WHERE approval_id=? AND status='pending'",
                        (time.time(), approval_id),
                    )
                raise ControlConflictError("预览后底层设置已变更，已拒绝执行，请重新预览。", code="CONTROL_SCOPE_CONFLICT")

            # Atomic single-use claim
            with self.store._lock, self.db:
                claimed = self.db.execute(
                    "UPDATE control_t2_approvals SET status='processing' WHERE approval_id=? AND status='pending'",
                    (approval_id,),
                ).rowcount
            if claimed != 1:
                raise ControlConflictError("该高危 T2 审批已被并发处理或失效，未重复执行。", code="CONTROL_ALREADY_APPLIED")

            target = row["target"]
            after_val = bool(row["after_value"])
            before_val = bool(row["before_value"])
            batch_id = uuid4().hex
            now = time.time()
            try:
                if verify_external is not None:
                    verify_external()
                await self._apply_domain_switch(target, after_val)
                prov = self.controls.registry.provider("operations")
                actual_after = bool(prov.read_value(self.runtime, target, scope="persistent"))
                if actual_after != after_val:
                    raise RuntimeError("高危开关落库核对失败")
            except Exception as exc:
                with self.store._lock, self.db:
                    self.db.execute(
                        "UPDATE control_t2_approvals SET status='stale', resolved_at=?, resolution_reason=? "
                        "WHERE approval_id=?",
                        (time.time(), f"执行失败：{str(exc)[:180]}", approval_id),
                    )
                raise

            account_id, character_id, _, _ = _runtime_identity_tuple(self.runtime, "persistent")
            self.controls.audit.record_batch(
                batch_id=batch_id,
                request_id=row["request_id"],
                account_id=account_id,
                character_id=character_id,
                scope="persistent",
                max_risk_tier="T2",
                status="applied",
                ops=[{"op_id": approval_id[:12], "domain": "operations", "target": target, "value": after_val, "params": {}}],
                before=[{"op_id": approval_id[:12], "domain": "operations", "target": target, "title": row["title"], "value": before_val, "reversible": False}],
                after=[{"op_id": approval_id[:12], "domain": "operations", "target": target, "title": row["title"], "value": actual_after, "reversible": False}],
                created_at=now,
            )
            self.controls.audit.bind_batch_context(
                batch_id,
                {
                    "t2_approval_id": approval_id,
                    "preview_version": row["preview_version"],
                    "origin_source": row["origin_source"],
                    "actor": actor,
                },
            )
            with self.store._lock, self.db:
                self.db.execute(
                    "UPDATE control_t2_approvals SET status='applied', resolved_at=?, audit_batch_id=?, "
                    "resolved_by_json=?, resolution_reason='已完成二次确认并生效' WHERE approval_id=?",
                    (now, batch_id, dump(actor), approval_id),
                )
            self.controls.notify(["operations"], action="applied", scope="persistent", batch_id=batch_id)
            done = self.db.execute(
                "SELECT * FROM control_t2_approvals WHERE approval_id=?",
                (approval_id,),
            ).fetchone()
            return self._row_to_summary(done)

    async def cancel(self, approval_id: str, *, actor: dict[str, Any] | None = None) -> T2ApprovalSummary:
        async with self.controls.lock:
            row = self._load_bound_row(approval_id)
            if row["status"] == "applied":
                raise ControlConflictError("该高危 T2 操作已执行，无法取消。")
            if row["status"] == "pending":
                with self.store._lock, self.db:
                    self.db.execute(
                        "UPDATE control_t2_approvals SET status='cancelled', resolved_at=?, "
                        "resolved_by_json=?, resolution_reason='已取消高危审批' WHERE approval_id=? AND status='pending'",
                        (time.time(), dump(actor or {"channel": "studio"}), approval_id),
                    )
                self.controls.notify(["operations"], action="cancelled", scope="persistent")
            fresh = self.db.execute(
                "SELECT * FROM control_t2_approvals WHERE approval_id=?",
                (approval_id,),
            ).fetchone()
            return self._row_to_summary(fresh)
