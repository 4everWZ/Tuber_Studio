"""Unified external channel approvals (inline buttons & reply codes) bound to ControlService previews."""

from __future__ import annotations

import json
import re
import secrets
import time
from datetime import datetime
from uuid import uuid4

from ...core.models import content_hash
from ...core.social import SocialActionButton
from ...core.store import dump
from .models import ExternalApprovalDispatch, Send

_CODE_PATTERN = re.compile(r"^(T2CONFIRM|T2CANCEL|CONFIRM|CANCEL)-([A-F0-9]{6,32})$", re.IGNORECASE)
_CALLBACK_PATTERN = re.compile(r"^(apv|cnl|t2a|t2c):([a-f0-9]{12}):([a-f0-9]{12,32})$")
_SCOPE_LABELS = {"session": "仅本次有效", "persistent": "永久设置", "schedule": "排班预设"}


def is_approval_code_text(text: str) -> bool:
    return bool(_CODE_PATTERN.fullmatch((text or "").strip()))


def _format_expiry(expires_at: float | None) -> str:
    if not expires_at:
        return "未限定"
    remaining = max(0, int(expires_at - time.time()))
    minutes = max(1, (remaining + 59) // 60)
    stamp = datetime.fromtimestamp(expires_at).strftime("%H:%M")
    return f"约 {minutes} 分钟内有效（至 {stamp}）"


def _format_value(value) -> str:
    if isinstance(value, bool):
        return "开启" if value else "关闭"
    if value is None:
        return "未设置"
    if isinstance(value, (int, float, str)):
        return str(value)
    return dump(value)[:120]


class SocialApprovals:
    def _revoke_channel_approvals(self, db, channel: str, reason: str) -> None:
        now = time.time()
        db.execute(
            "UPDATE social_approval_grants SET state='revoked', resolved_at=?, resolution_reason=? "
            "WHERE channel=? AND state='pending'",
            (now, reason, channel),
        )

    def _expire_stale_approvals(self) -> None:
        now = time.time()
        self.store.execute(
            "UPDATE social_approval_grants SET state='expired', resolved_at=?, resolution_reason='已超过有效时间' "
            "WHERE state='pending' AND expires_at<=?",
            (now, now),
        )

    def _approval_row_to_model(self, row: dict, delivery_state: str = "accepted") -> ExternalApprovalDispatch:
        method = "inline_buttons" if row["approve_token_hash"] else "reply_code"
        if row["dispatch_message_id"]:
            msg = self.store.one("SELECT state FROM social_messages WHERE id=?", (row["dispatch_message_id"],))
            if msg and msg["state"] in {"verified", "accepted", "uncertain", "rejected"}:
                delivery_state = msg["state"]
        return ExternalApprovalDispatch(
            grant_id=row["id"],
            grant_kind="t2" if row.get("grant_kind") == "t2" else "t1",
            request_id=row["request_id"],
            channel=row["channel"],
            thread_id=row["thread_id"],
            owner_uid=row["owner_uid"],
            delivery_method=method,
            delivery_state=delivery_state,
            preview_version=row["preview_version"],
            expires_at=float(row["expires_at"]),
            state=row["state"],
            created_at=float(row["created_at"]),
            resolved_at=float(row["resolved_at"]) if row["resolved_at"] is not None else None,
            resolution_reason=row["resolution_reason"],
        )

    def list_approval_dispatches(self, request_id: str = "", *, grant_kind: str = "") -> list[ExternalApprovalDispatch]:
        self._expire_stale_approvals()
        scope = self.scope_key()
        clauses = ["scope_key=?"]
        args: list = [scope]
        if request_id:
            clauses.append("request_id=?")
            args.append(request_id)
        if grant_kind in {"t1", "t2"}:
            clauses.append("grant_kind=?")
            args.append(grant_kind)
        rows = self.store.all(
            f"SELECT * FROM social_approval_grants WHERE {' AND '.join(clauses)} ORDER BY created_at DESC LIMIT 50",
            tuple(args),
        )
        return [self._approval_row_to_model(row) for row in rows]

    def _format_approval_text(
        self,
        summary,
        *,
        delivery_method: str,
        expires_at: float,
        approve_code: str = "",
        cancel_code: str = "",
    ) -> str:
        lines = [
            f"【待确认控制操作 · {summary.max_risk_tier}】",
            f"作用域：{_SCOPE_LABELS.get(summary.scope, summary.scope)}",
            f"时效：{_format_expiry(expires_at)}",
            f"预览版本：{summary.preview_version[:12]}",
            "变更项：",
        ]
        for diff in summary.diffs:
            title = diff.title or diff.target
            lines.append(
                f"- {title}（{diff.domain}.{diff.target}）：{_format_value(diff.before)} -> {_format_value(diff.after)}"
            )
        if summary.blocked_t2_ops:
            lines.append(f"注：另有 {len(summary.blocked_t2_ops)} 项高风险 T2 设置已跳过，需在工作台手动操作。")
        if delivery_method == "inline_buttons":
            lines.append("请点击下方按钮确认执行或取消（单次生效，仅限本人私聊）。")
        else:
            lines.append(f"确认执行请直接回复：{approve_code}")
            lines.append(f"取消操作请直接回复：{cancel_code}")
            lines.append("（单次生效，转发、引用或群聊无效）")
        return "\n".join(lines)

    async def dispatch_approval(
        self,
        request_id: str,
        *,
        channel: str = "",
        ttl_seconds: int = 600,
        reply_to: str = "",
    ) -> ExternalApprovalDispatch:
        """Send a pending ControlService T1 preview to an authorized owner channel as buttons or reply codes."""
        controls = getattr(self.runtime, "control_service", None)
        if controls is None:
            raise ValueError("统一控制服务未就绪")
        summary = controls.approval_summary(request_id)
        if summary.status != "pending":
            raise ValueError("该控制预览已结束或已取消，无法派发外部确认")
        if summary.max_risk_tier == "T2" or not summary.executable_op_ids:
            raise ValueError("高风险 T2 操作不能通过外部渠道确认，请在工作台设置页手动操作")

        required_permission = "high_risk_confirmation"
        grant = self.resolve_owner_session(channel=channel, required_permission=required_permission)
        if not reply_to and not grant.permissions.proactive_chat:
            raise ValueError("目标渠道未授权主动私聊，无法主动派发确认消息")

        account = self.connected(grant.channel)
        with self.store._lock, self.store.db as db:
            thread = self.find_or_create(db, account, "direct", account["owner"])
        if thread["muted"] or thread["departed"]:
            raise ValueError("号主私聊会话已静音或已离开")

        now = time.time()
        expires_at = now + ttl_seconds
        if summary.expires_at is not None:
            expires_at = min(expires_at, float(summary.expires_at))
        if expires_at <= now:
            raise ValueError("该控制预览已过期，请刷新后再派发")

        grant_id = uuid4().hex
        use_buttons = grant.permissions.inline_buttons
        delivery_method = "inline_buttons" if use_buttons else "reply_code"
        approve_code = cancel_code = ""
        approve_code_hash = cancel_code_hash = ""
        approve_token_hash = cancel_token_hash = ""
        buttons: list[list[SocialActionButton]] = []

        if use_buttons:
            approve_token = secrets.token_hex(8)
            cancel_token = secrets.token_hex(8)
            approve_data = f"apv:{grant_id[:12]}:{approve_token}"
            cancel_data = f"cnl:{grant_id[:12]}:{cancel_token}"
            approve_token_hash = content_hash(approve_data)
            cancel_token_hash = content_hash(cancel_data)
            buttons = [
                [
                    SocialActionButton(label="确认执行", callback_data=approve_data),
                    SocialActionButton(label="取消操作", callback_data=cancel_data),
                ]
            ]
        else:
            approve_code = "CONFIRM-" + secrets.token_hex(4).upper()
            cancel_code = "CANCEL-" + secrets.token_hex(4).upper()
            approve_code_hash = content_hash(approve_code)
            cancel_code_hash = content_hash(cancel_code)

        text = self._format_approval_text(
            summary,
            delivery_method=delivery_method,
            expires_at=expires_at,
            approve_code=approve_code,
            cancel_code=cancel_code,
        )

        with self.store._lock, self.store.db as db:
            db.execute(
                "UPDATE social_approval_grants SET state='revoked', resolved_at=?, resolution_reason='已重新派发新确认' "
                "WHERE grant_kind='t1' AND request_id=? AND channel=? AND state='pending'",
                (now, request_id, grant.channel),
            )
            db.execute(
                """INSERT INTO social_approval_grants
                (id, request_id, scope_key, channel, account_id, thread_id, owner_uid, binding, account_epoch,
                 preview_version, optimistic_scope_hash, scope, selected_op_ids_json,
                 approve_code_hash, cancel_code_hash, approve_token_hash, cancel_token_hash,
                 state, created_at, expires_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?)""",
                (
                    grant_id,
                    request_id,
                    self.scope_key(),
                    grant.channel,
                    account["account_id"],
                    thread["id"],
                    account["owner"],
                    account["binding"],
                    account["epoch"],
                    summary.preview_version,
                    summary.optimistic_scope_hash,
                    summary.scope,
                    dump(summary.executable_op_ids),
                    approve_code_hash,
                    cancel_code_hash,
                    approve_token_hash,
                    cancel_token_hash,
                    now,
                    expires_at,
                ),
            )

        send_req_id = f"approval-dispatch:{grant_id}"
        await self.send(
            thread["id"],
            Send(request_id=send_req_id, text=text, reply_to=reply_to),
            buttons=buttons,
            owner_approval_dispatch=True,
        )
        msg = self.store.one(
            "SELECT id, state FROM social_messages WHERE thread=? AND direction='out' AND wire_id=?",
            (thread["id"], send_req_id),
        )
        delivery_state = msg["state"] if msg else "uncertain"
        if msg:
            self.store.execute(
                "UPDATE social_approval_grants SET dispatch_message_id=? WHERE id=?",
                (msg["id"], grant_id),
            )
        if delivery_state == "rejected":
            self.store.execute(
                "UPDATE social_approval_grants SET state='revoked', resolved_at=?, resolution_reason='确认消息发送失败' "
                "WHERE id=?",
                (time.time(), grant_id),
            )
        row = self.store.one("SELECT * FROM social_approval_grants WHERE id=?", (grant_id,))
        return self._approval_row_to_model(row, delivery_state=delivery_state)

    async def _ack_callback(self, account: dict, callback_query_id: str, text: str) -> None:
        if not callback_query_id:
            return
        try:
            await self.invoke(
                account["channel"],
                "answer_callback",
                self.secrets.read(account["token"]),
                callback_query_id,
                text[:180],
                timeout=10,
            )
        except Exception:
            pass

    async def _reply_approval_notice(self, thread: dict, account: dict, text: str, *, reply_to: str = "") -> None:
        access, _ = self.effective_access(account)
        if not reply_to and "proactive_direct" not in access.capabilities:
            return
        req_id = f"approval-reply:{uuid4().hex}"
        try:
            await self.send(
                thread["id"],
                Send(request_id=req_id, text=text, reply_to=reply_to),
                owner_approval_dispatch=True,
            )
        except Exception:
            pass

    def _format_t2_approval_text(
        self,
        summary,
        *,
        delivery_method: str,
        expires_at: float,
        approve_code: str = "",
        cancel_code: str = "",
    ) -> str:
        lines = [
            "【高风险 T2 二次确认 · 永久设置】",
            f"操作：{summary.title}",
            f"目标：{summary.domain}.{summary.target}",
            f"变更：{_format_value(summary.before)} -> {_format_value(summary.after)}",
            "风险分级：T2（仅限已注册运营自动发布/私信自动发送开关）",
            f"时效：{_format_expiry(expires_at)}",
            f"预览版本：{summary.preview_version[:12]}",
        ]
        if delivery_method == "inline_buttons":
            lines.append("请点击下方高危确认按钮完成二次确认，或点击取消（单次生效，仅限本人授权私聊）。")
        else:
            lines.append(f"确认高风险变更请直接回复：{approve_code}")
            lines.append(f"取消请直接回复：{cancel_code}")
            lines.append("（单次生效，群聊、语音、转发或引用无效）")
        return "\n".join(lines)

    async def dispatch_t2_approval(
        self,
        approval_id: str,
        *,
        channel: str = "",
        ttl_seconds: int = 180,
        reply_to: str = "",
    ) -> ExternalApprovalDispatch:
        """Dispatch a dedicated restricted T2 auto-publish/auto-send preview to an explicitly authorized channel."""
        controls = getattr(self.runtime, "control_service", None)
        if controls is None or getattr(controls, "t2", None) is None:
            raise ValueError("统一高危审批服务未就绪")
        summary = controls.t2.get(approval_id)
        if summary.status != "pending":
            raise ValueError("该高危 T2 审批已结束或已失效，无法派发外部确认")
        target_channel = (channel or summary.origin_channel or "").strip()
        if summary.origin_channel and target_channel != summary.origin_channel:
            raise ValueError("外部发起的高危确认只能发回原授权渠道与会话")
        if not target_channel:
            raise ValueError("高危 T2 外部确认必须显式指定已在设置页开启高危确认的渠道")

        grant = self.check_owner_action(
            channel=target_channel,
            permission="high_risk_confirmation",
            thread_id=summary.origin_thread_id,
        )
        if not reply_to and not grant.permissions.proactive_chat:
            raise ValueError("目标渠道未授权主动私聊，无法主动派发高危确认消息")

        account = self.connected(grant.channel)
        with self.store._lock, self.store.db as db:
            thread = self.find_or_create(db, account, "direct", account["owner"])
        if summary.origin_thread_id and thread["id"] != summary.origin_thread_id:
            raise ValueError("目标会话与原高危申请私聊不一致")
        if thread["muted"] or thread["departed"]:
            raise ValueError("号主私聊会话已静音或已离开")

        now = time.time()
        capped_ttl = max(30, min(300, int(ttl_seconds)))
        expires_at = min(float(summary.expires_at), now + capped_ttl)
        if expires_at <= now:
            raise ValueError("该高危 T2 预览已过期，请重新发起")

        grant_id = uuid4().hex
        use_buttons = grant.permissions.inline_buttons
        delivery_method = "inline_buttons" if use_buttons else "reply_code"
        approve_code = cancel_code = ""
        approve_code_hash = cancel_code_hash = ""
        approve_token_hash = cancel_token_hash = ""
        buttons: list[list[SocialActionButton]] = []

        if use_buttons:
            approve_token = secrets.token_hex(8)
            cancel_token = secrets.token_hex(8)
            approve_data = f"t2a:{grant_id[:12]}:{approve_token}"
            cancel_data = f"t2c:{grant_id[:12]}:{cancel_token}"
            approve_token_hash = content_hash(approve_data)
            cancel_token_hash = content_hash(cancel_data)
            buttons = [
                [
                    SocialActionButton(label="二次确认执行 (T2)", callback_data=approve_data),
                    SocialActionButton(label="取消高危变更", callback_data=cancel_data),
                ]
            ]
        else:
            approve_code = "T2CONFIRM-" + secrets.token_hex(4).upper()
            cancel_code = "T2CANCEL-" + secrets.token_hex(4).upper()
            approve_code_hash = content_hash(approve_code)
            cancel_code_hash = content_hash(cancel_code)

        text = self._format_t2_approval_text(
            summary,
            delivery_method=delivery_method,
            expires_at=expires_at,
            approve_code=approve_code,
            cancel_code=cancel_code,
        )

        with self.store._lock, self.store.db as db:
            db.execute(
                "UPDATE social_approval_grants SET state='revoked', resolved_at=?, resolution_reason='已重新派发高危确认' "
                "WHERE grant_kind='t2' AND request_id=? AND channel=? AND state='pending'",
                (now, approval_id, grant.channel),
            )
            db.execute(
                """INSERT INTO social_approval_grants
                (id, grant_kind, request_id, scope_key, channel, account_id, thread_id, owner_uid, binding,
                 account_epoch, preview_version, optimistic_scope_hash, scope, selected_op_ids_json,
                 expected_value, approve_code_hash, cancel_code_hash, approve_token_hash, cancel_token_hash,
                 state, created_at, expires_at)
                VALUES (?, 't2', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'persistent', ?, ?, ?, ?, ?, ?, 'pending', ?, ?)""",
                (
                    grant_id,
                    approval_id,
                    self.scope_key(),
                    grant.channel,
                    account["account_id"],
                    thread["id"],
                    account["owner"],
                    account["binding"],
                    account["epoch"],
                    summary.preview_version,
                    summary.state_hash,
                    dump([summary.target]),
                    int(summary.after),
                    approve_code_hash,
                    cancel_code_hash,
                    approve_token_hash,
                    cancel_token_hash,
                    now,
                    expires_at,
                ),
            )

        send_req_id = f"t2-approval-dispatch:{grant_id}"
        await self.send(
            thread["id"],
            Send(request_id=send_req_id, text=text, reply_to=reply_to),
            buttons=buttons,
            owner_approval_dispatch=True,
        )
        msg = self.store.one(
            "SELECT id, state FROM social_messages WHERE thread=? AND direction='out' AND wire_id=?",
            (thread["id"], send_req_id),
        )
        delivery_state = msg["state"] if msg else "uncertain"
        if msg:
            self.store.execute(
                "UPDATE social_approval_grants SET dispatch_message_id=? WHERE id=?",
                (msg["id"], grant_id),
            )
        if delivery_state == "rejected":
            self.store.execute(
                "UPDATE social_approval_grants SET state='revoked', resolved_at=?, resolution_reason='高危确认消息发送失败' "
                "WHERE id=?",
                (time.time(), grant_id),
            )
        row = self.store.one("SELECT * FROM social_approval_grants WHERE id=?", (grant_id,))
        return self._approval_row_to_model(row, delivery_state=delivery_state)

    async def handle_approval_callback(self, account: dict, event) -> tuple[bool, str]:
        """Handle an interactive inline-button callback event from a transport (e.g. Telegram)."""
        callback_data = (event.callback_data or "").strip()
        callback_query_id = (event.callback_query_id or event.context.get("callback_query_id") or "").strip()
        match = _CALLBACK_PATTERN.fullmatch(callback_data)
        if not match:
            await self._ack_callback(account, callback_query_id, "无效的确认按钮")
            return False, "无效的确认按钮"
        prefix = match.group(1)
        grant_kind = "t2" if prefix in {"t2a", "t2c"} else "t1"
        action = "approve" if prefix in {"apv", "t2a"} else "cancel"
        grant_prefix = match.group(2)
        if event.scope != "direct" or event.sender != event.peer:
            await self._ack_callback(account, callback_query_id, "群聊或非本人私聊不能执行确认")
            return False, "群聊或非本人私聊不能执行确认"
        if event.source_kind != "user" or event.forwarded or event.quote:
            await self._ack_callback(account, callback_query_id, "转发、引用或非用户事件不能执行确认")
            return False, "转发、引用或非用户事件不能执行确认"

        with self.store._lock, self.store.db as db:
            thread = self.find_or_create(db, account, "direct", event.peer, event.name)
        consumer = self._consume_t2_approval_grant if grant_kind == "t2" else self._consume_approval_grant
        ok, message = await consumer(
            thread=thread,
            account=account,
            sender=event.sender,
            action=action,
            token_hash=content_hash(callback_data),
            grant_prefix=grant_prefix,
            method="inline_buttons",
        )
        await self._ack_callback(account, callback_query_id, message)
        await self._reply_approval_notice(thread, account, message)
        return ok, message

    async def try_approval_code(self, t: dict, a: dict, m: dict) -> bool:
        """Handle a text reply confirmation code (T1 CONFIRM-/CANCEL- or T2 T2CONFIRM-/T2CANCEL-) in an owner DM."""
        raw = (m["text"] or "").strip()
        match = _CODE_PATTERN.fullmatch(raw)
        if not match:
            return False
        prefix = match.group(1).upper()
        grant_kind = "t2" if prefix.startswith("T2") else "t1"
        action = "approve" if prefix.endswith("CONFIRM") else "cancel"
        if (
            t["scope"] != "direct"
            or m["voice"]
            or m["forwarded"]
            or m["quote"]
            or a["owner"] != m["sender"]
            or t["peer"] != m["sender"]
        ):
            self.mark(m["id"], "blocked", "仅已核验号主在本人私聊直接回复原确认码有效，群聊、语音、转发或引用无效")
            return True
        consumer = self._consume_t2_approval_grant if grant_kind == "t2" else self._consume_approval_grant
        ok, message = await consumer(
            thread=t,
            account=a,
            sender=m["sender"],
            action=action,
            code_hash=content_hash(raw.upper()),
            method="reply_code",
        )
        self.mark(m["id"], "command" if ok else "blocked", message)
        await self._reply_approval_notice(t, a, message, reply_to=m["id"])
        return True

    async def _consume_t2_approval_grant(
        self,
        *,
        thread: dict,
        account: dict,
        sender: str,
        action: str,
        method: str,
        code_hash: str = "",
        token_hash: str = "",
        grant_prefix: str = "",
    ) -> tuple[bool, str]:
        try:
            self.check_owner_action(
                channel=account["channel"],
                permission="high_risk_confirmation",
                thread_id=thread["id"],
                owner_uid=sender,
                binding=account["binding"],
                epoch=account["epoch"],
            )
        except ValueError as exc:
            return False, str(exc)

        now = time.time()
        scope = self.scope_key()
        col = "approve_token_hash" if (method == "inline_buttons" and action == "approve") else (
            "cancel_token_hash" if method == "inline_buttons" else (
                "approve_code_hash" if action == "approve" else "cancel_code_hash"
            )
        )
        expected_hash = token_hash if method == "inline_buttons" else code_hash

        claimed = None
        with self.store._lock, self.store.db as db:
            rows = db.execute(
                f"SELECT * FROM social_approval_grants WHERE grant_kind='t2' AND {col}=? ORDER BY created_at DESC LIMIT 5",
                (expected_hash,),
            ).fetchall()
            matched = None
            for row in rows:
                row_dict = dict(row)
                if grant_prefix and not row_dict["id"].startswith(grant_prefix):
                    continue
                if secrets.compare_digest(row_dict[col], expected_hash):
                    matched = row_dict
                    break
            if matched is None:
                return False, "高危确认码或按钮无效、已使用或不属于高危 T2 通道"
            if (
                matched["scope_key"] != scope
                or matched["channel"] != account["channel"]
                or matched["account_id"] != account["account_id"]
                or matched["thread_id"] != thread["id"]
                or matched["owner_uid"] != sender
                or matched["binding"] != account["binding"]
                or matched["account_epoch"] != account["epoch"]
            ):
                return False, "高危确认与当前账号、渠道、会话、号主绑定或权限代次不匹配，已拒绝"
            if matched["state"] != "pending":
                return False, "该高危确认已处理或已失效，未重复执行"
            if now > float(matched["expires_at"]):
                db.execute(
                    "UPDATE social_approval_grants SET state='expired', resolved_at=?, resolution_reason='已超过有效时间' "
                    "WHERE id=? AND state='pending'",
                    (now, matched["id"]),
                )
                return False, "该高危确认已过期，请重新发起预览"
            updated = db.execute(
                "UPDATE social_approval_grants SET state='processing' WHERE id=? AND state='pending' AND grant_kind='t2'",
                (matched["id"],),
            ).rowcount
            if updated != 1:
                return False, "该高危确认正在处理或已消费，未重复执行"
            claimed = matched

        controls = getattr(self.runtime, "control_service", None)
        if controls is None or getattr(controls, "t2", None) is None:
            self.store.execute(
                "UPDATE social_approval_grants SET state='revoked', resolved_at=?, resolution_reason='高危审批服务未就绪' WHERE id=?",
                (time.time(), claimed["id"]),
            )
            return False, "统一高危审批服务未就绪"

        def verify_live():
            fresh = self.connected(account["channel"])
            self.check_owner_action(
                channel=fresh["channel"],
                permission="high_risk_confirmation",
                thread_id=thread["id"],
                owner_uid=sender,
                binding=claimed["binding"],
                epoch=claimed["account_epoch"],
            )

        actor = {
            "channel": account["channel"],
            "thread_id": thread["id"],
            "owner_uid": sender,
            "binding": claimed["binding"],
            "account_epoch": claimed["account_epoch"],
            "method": method,
            "grant_id": claimed["id"],
        }
        try:
            if action == "approve":
                summary = await controls.t2.confirm(
                    claimed["request_id"],
                    preview_version=claimed["preview_version"],
                    expected_value=bool(claimed["expected_value"]),
                    external_actor=actor,
                    verify_external=verify_live,
                )
                now_done = time.time()
                with self.store._lock, self.store.db as db:
                    db.execute(
                        "UPDATE social_approval_grants SET state='consumed', resolved_at=?, resolution_reason='已完成高危二次确认' "
                        "WHERE id=?",
                        (now_done, claimed["id"]),
                    )
                    db.execute(
                        "UPDATE social_approval_grants SET state='consumed', resolved_at=?, resolution_reason='已在另一授权入口确认' "
                        "WHERE grant_kind='t2' AND request_id=? AND id<>? AND state='pending'",
                        (now_done, claimed["request_id"], claimed["id"]),
                    )
                return True, f"已完成高风险 T2 二次确认：「{summary.title}」已设为{'开启' if summary.after else '关闭'}（批次 {summary.audit_batch_id[:8]}）。"

            await controls.t2.cancel(claimed["request_id"], actor=actor)
            now_done = time.time()
            with self.store._lock, self.store.db as db:
                db.execute(
                    "UPDATE social_approval_grants SET state='cancelled', resolved_at=?, resolution_reason='已取消高危变更' "
                    "WHERE id=?",
                    (now_done, claimed["id"]),
                )
                db.execute(
                    "UPDATE social_approval_grants SET state='cancelled', resolved_at=?, resolution_reason='已在另一入口取消' "
                    "WHERE grant_kind='t2' AND request_id=? AND id<>? AND state='pending'",
                    (now_done, claimed["request_id"], claimed["id"]),
                )
            return True, "已取消本次高风险 T2 变更。"
        except Exception as exc:
            self.store.execute(
                "UPDATE social_approval_grants SET state='revoked', resolved_at=?, resolution_reason=? WHERE id=?",
                (time.time(), str(exc)[:200], claimed["id"]),
            )
            return False, f"高危审批未执行：{exc}"

    async def _consume_approval_grant(
        self,
        *,
        thread: dict,
        account: dict,
        sender: str,
        action: str,
        method: str,
        code_hash: str = "",
        token_hash: str = "",
        grant_prefix: str = "",
    ) -> tuple[bool, str]:
        try:
            self.check_owner_action(
                channel=account["channel"],
                permission="high_risk_confirmation",
                thread_id=thread["id"],
                owner_uid=sender,
                binding=account["binding"],
                epoch=account["epoch"],
            )
        except ValueError as exc:
            return False, str(exc)

        now = time.time()
        scope = self.scope_key()
        col = "approve_token_hash" if (method == "inline_buttons" and action == "approve") else (
            "cancel_token_hash" if method == "inline_buttons" else (
                "approve_code_hash" if action == "approve" else "cancel_code_hash"
            )
        )
        expected_hash = token_hash if method == "inline_buttons" else code_hash

        claimed = None
        reject_reason = "确认码或按钮无效、已使用、已失效或不属于当前授权会话"
        with self.store._lock, self.store.db as db:
            rows = db.execute(
                f"SELECT * FROM social_approval_grants WHERE grant_kind='t1' AND {col}=? ORDER BY created_at DESC LIMIT 5",
                (expected_hash,),
            ).fetchall()
            matched = None
            for row in rows:
                row_dict = dict(row)
                if grant_prefix and not row_dict["id"].startswith(grant_prefix):
                    continue
                if secrets.compare_digest(row_dict[col], expected_hash):
                    matched = row_dict
                    break
            if matched is None:
                return False, reject_reason
            if (
                matched["scope_key"] != scope
                or matched["channel"] != account["channel"]
                or matched["account_id"] != account["account_id"]
                or matched["thread_id"] != thread["id"]
                or matched["owner_uid"] != sender
                or matched["binding"] != account["binding"]
                or matched["account_epoch"] != account["epoch"]
            ):
                return False, "确认请求与当前账号、渠道、会话或号主绑定不匹配，已拒绝"
            if matched["state"] != "pending":
                return False, "该确认请求已处理或已失效，未重复执行"
            if now > float(matched["expires_at"]):
                db.execute(
                    "UPDATE social_approval_grants SET state='expired', resolved_at=?, resolution_reason='已超过有效时间' "
                    "WHERE id=? AND state='pending'",
                    (now, matched["id"]),
                )
                return False, "该确认请求已过期，请在工作台重新发起"
            updated = db.execute(
                "UPDATE social_approval_grants SET state='processing' WHERE id=? AND state='pending'",
                (matched["id"],),
            ).rowcount
            if updated != 1:
                return False, "该确认请求正在处理或已消费，未重复执行"
            claimed = matched

        controls = getattr(self.runtime, "control_service", None)
        if controls is None:
            self.store.execute(
                "UPDATE social_approval_grants SET state='revoked', resolved_at=?, resolution_reason='控制服务未就绪' WHERE id=?",
                (time.time(), claimed["id"]),
            )
            return False, "统一控制服务未就绪"

        try:
            summary = controls.approval_summary(claimed["request_id"])
            if summary.status != "pending":
                self.store.execute(
                    "UPDATE social_approval_grants SET state='revoked', resolved_at=?, resolution_reason=? WHERE id=?",
                    (time.time(), f"原预览已变为 {summary.status}", claimed["id"]),
                )
                return False, "该控制操作已在其他入口处理或已失效，未重复执行"
            if summary.max_risk_tier == "T2":
                self.store.execute(
                    "UPDATE social_approval_grants SET state='revoked', resolved_at=?, resolution_reason='高风险T2禁止外部确认' WHERE id=?",
                    (time.time(), claimed["id"]),
                )
                return False, "高风险 T2 设置不能经外部渠道确认"
            if (
                summary.preview_version != claimed["preview_version"]
                or summary.optimistic_scope_hash != claimed["optimistic_scope_hash"]
            ):
                self.store.execute(
                    "UPDATE social_approval_grants SET state='revoked', resolved_at=?, resolution_reason='预览版本已变化' WHERE id=?",
                    (time.time(), claimed["id"]),
                )
                return False, "目标状态或预览版本已变化，请刷新后再确认"

            actor = {
                "channel": account["channel"],
                "owner_uid": sender,
                "binding": account["binding"],
                "method": method,
                "grant_id": claimed["id"],
            }
            if action == "approve":
                selected_op_ids = json.loads(claimed["selected_op_ids_json"])
                receipt = await controls.confirm(
                    claimed["request_id"],
                    selected_op_ids,
                    scope_override=claimed["scope"],
                    actor=actor,
                )
                now_done = time.time()
                with self.store._lock, self.store.db as db:
                    db.execute(
                        "UPDATE social_approval_grants SET state='consumed', resolved_at=?, resolution_reason='已确认执行' "
                        "WHERE id=?",
                        (now_done, claimed["id"]),
                    )
                    db.execute(
                        "UPDATE social_approval_grants SET state='consumed', resolved_at=?, resolution_reason='已在另一授权渠道确认' "
                        "WHERE request_id=? AND id<>? AND state='pending'",
                        (now_done, claimed["request_id"], claimed["id"]),
                    )
                label = _SCOPE_LABELS.get(receipt.scope, receipt.scope)
                return True, f"已确认并执行 {len(receipt.diffs)} 项控制调整（{label}，批次 {receipt.batch_id[:8]}）。"

            await controls.cancel(claimed["request_id"], actor=actor)
            now_done = time.time()
            with self.store._lock, self.store.db as db:
                db.execute(
                    "UPDATE social_approval_grants SET state='cancelled', resolved_at=?, resolution_reason='已取消' "
                    "WHERE id=?",
                    (now_done, claimed["id"]),
                )
                db.execute(
                    "UPDATE social_approval_grants SET state='cancelled', resolved_at=?, resolution_reason='已在另一授权渠道取消' "
                    "WHERE request_id=? AND id<>? AND state='pending'",
                    (now_done, claimed["request_id"], claimed["id"]),
                )
            return True, "已取消本次待批控制操作。"
        except Exception as exc:
            self.store.execute(
                "UPDATE social_approval_grants SET state='revoked', resolved_at=?, resolution_reason=? WHERE id=?",
                (time.time(), str(exc)[:200], claimed["id"]),
            )
            return False, f"审批未执行：{exc}"
