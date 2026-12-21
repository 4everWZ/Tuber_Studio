"""Deterministic owner command skill for staging restricted T2 auto-publish/auto-send confirmations."""

from __future__ import annotations

import re

from ...core.control_plane import RESTRICTED_T2_OPERATION_TARGETS
from ...core.plugins import PluginHealth, PluginMeta
from .service import ControlService

_VERB_RE = re.compile(r"^/高危(开启|关闭)[ \t]+([^\s]+)$")
_KV_RE = re.compile(r"^/t2[ \t]+([^\s=]+)[ \t]*=[ \t]*(true|false|开启|关闭)$", re.IGNORECASE)


class HighRiskSwitchCommand:
    """Only stages a bounded two-step T2 preview; never executes directly or via generic model tools."""

    meta = PluginMeta(
        id="high_risk_switch",
        name="高危自动发布确认申请",
        domain="skill",
        capabilities=["owner_command", "revision_receipt"],
        description="由已鉴权号主或获准高危确认的私聊发起受限 T2 运营自动发布/私信自动发送开关预览，须二次确认后才生效。",
    )

    def __init__(self, runtime):
        self.runtime = runtime

    def health(self):
        return PluginHealth(plugin_id=self.meta.id, domain="skill", enabled=True, status="ready")

    @staticmethod
    def match_owner_command(text: str):
        cleaned = (text or "").strip()
        if match := _VERB_RE.fullmatch(cleaned):
            return match.group(2), match.group(1) == "开启"
        if match := _KV_RE.fullmatch(cleaned):
            raw = match.group(2).lower()
            return match.group(1), raw in {"true", "开启"}
        return None

    def _resolve_target(self, key: str) -> str:
        controls = ControlService.for_runtime(self.runtime)
        if key in RESTRICTED_T2_OPERATION_TARGETS:
            return key
        for spec in controls.registry.provider("operations").specs():
            if spec.target in RESTRICTED_T2_OPERATION_TARGETS and key in {spec.target, spec.title}:
                return spec.target
        return key

    def current_receipt(self, reference: str):
        controls = ControlService.for_runtime(self.runtime)
        try:
            summary = controls.t2.get(reference)
        except Exception:
            return None
        status_text = {
            "pending": "高风险 T2 变更预览等待二次确认。",
            "applied": f"高风险 T2 开关「{summary.title}」已二次确认并生效（{'开启' if summary.after else '关闭'}）。",
            "cancelled": f"高风险 T2 开关「{summary.title}」确认已取消。",
            "expired": f"高风险 T2 开关「{summary.title}」确认已过期，请重新发起。",
            "stale": f"高风险 T2 开关「{summary.title}」预览已失效（状态或授权变化），未执行。",
        }.get(summary.status, "请核对高风险确认状态。")
        return {
            "reply_text": status_text,
            "card": {"type": "control_t2_confirmation", "data": summary.model_dump(mode="json")},
        }

    async def handle_owner_command(self, turn, selection, model):
        del model
        turn.verify()
        raw_key, desired = selection
        target = self._resolve_target(raw_key)
        controls = ControlService.for_runtime(self.runtime)

        if turn.direct_chat:
            try:
                summary = await controls.t2.stage(
                    domain="operations",
                    target=target,
                    value=bool(desired),
                    request_id=turn.request_id,
                    origin_source="studio_chat",
                    include_confirm_token=False,
                )
            except ValueError as exc:
                return {"reply_text": str(exc), "card": None}
            return {
                "reply_text": f"已生成高风险 T2 预览：「{summary.title}」{'开启' if summary.after else '关闭'}，请在下方卡片核对后完成一次性二次确认。",
                "card": {"type": "control_t2_confirmation", "data": summary.model_dump(mode="json")},
                "receipt_ref": summary.approval_id,
            }

        # External social owner DM path: requires BOTH owner_commands (verified by caller) AND approval_confirmations!
        if not turn.conversation.startswith("social:"):
            return {"reply_text": "当前入口不支持高危 T2 审批申请。"}
        social = getattr(self.runtime, "social", None)
        if social is None:
            return {"reply_text": "社交授权服务未就绪，未创建高危审批。"}
        thread_id = turn.conversation.removeprefix("social:")
        try:
            thread, account = social.conversation(thread_id)
            grant = social.check_owner_action(
                channel=account["channel"],
                permission="high_risk_confirmation",
                thread_id=thread["id"],
                owner_uid=account["owner"],
                binding=account["binding"],
                epoch=account["epoch"],
            )
            summary = await controls.t2.stage(
                domain="operations",
                target=target,
                value=bool(desired),
                request_id=turn.request_id,
                origin_source=f"social:{grant.channel}",
                origin_channel=grant.channel,
                origin_thread_id=thread["id"],
                origin_owner_uid=grant.owner_uid,
                origin_binding=grant.binding,
                origin_account_epoch=grant.epoch,
                include_confirm_token=False,
            )
            source_msg_id = turn.request_id.removeprefix("social-") if turn.request_id.startswith("social-") else ""
            await social.dispatch_t2_approval(
                summary.approval_id,
                channel=grant.channel,
                reply_to=source_msg_id,
            )
        except ValueError as exc:
            return {"reply_text": str(exc)}
        return {"reply_text": "", "already_dispatched": True, "receipt_ref": summary.approval_id}
