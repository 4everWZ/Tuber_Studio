"""A narrow, deterministic owner skill. Only declared persistent T0 system fields are writable."""

import json
import re

from ...core.control_plane import ControlBatch, ControlOp
from ...core.plugins import PluginHealth, PluginMeta
from .service import ControlService


class OwnerSettingCommand:
    meta = PluginMeta(
        id="owner_setting",
        name="号主设置",
        domain="skill",
        capabilities=["owner_command"],
        description="使用精确名称查询或设置可写的低风险系统字段，不支持提权或登录。",
    )

    def __init__(self, runtime):
        self.runtime = runtime

    def health(self):
        return PluginHealth(plugin_id=self.meta.id, domain="skill", enabled=True, status="ready")

    @staticmethod
    def match_owner_command(text):
        match = re.fullmatch(r"/设置[ \t]+([^\s=]+)(?:[ \t]*=[ \t]*([^\r\n]+))?", text.strip())
        return match.groups() if match else None

    def current_receipt(self, reference):
        return None

    async def handle_owner_command(self, turn, selection, model):
        turn.verify()
        key, raw = selection
        controls = ControlService.for_runtime(self.runtime)
        registry = controls.registry
        provider = registry.provider("system")
        fields = [
            spec
            for spec in provider.specs()
            if key in (spec.title, spec.target)
            and spec.kind == "field"
            and spec.risk_tier == "T0"
            and not spec.read_only
            and spec.model_binding
            and "persistent" in spec.allowed_scopes
        ]
        if len(fields) != 1:
            return {"reply_text": "这一项不能通过私聊设置，请在工作台核对。"}
        field = fields[0]
        if raw is not None:
            try:
                if field.value_schema.get("type") == "string":
                    value = json.loads(raw) if raw.startswith('"') else raw.strip()
                    if not isinstance(value, str):
                        raise ValueError
                else:
                    value = json.loads(raw)
                    if type(value) not in (float, int, bool):
                        raise ValueError
                op = ControlOp(domain=field.domain, target=field.target, value=value)
                batch = ControlBatch(scope="persistent", ops=[op])
                preview = controls.preview(batch)
                batch.optimistic_scope_hash = preview.optimistic_scope_hash
                receipt = await controls.apply_t0(batch, request_id=turn.request_id, verify=turn.verify)
                if receipt.status not in ("applied", "noop"):
                    raise ValueError
            except (ValueError, PermissionError):
                return {"reply_text": "设置未通过校验，请在工作台核对当前值和范围。"}
        turn.verify()
        result = provider.read_value(self.runtime, field.target)
        return {"reply_text": f"{field.title}当前为 {result}。"}
