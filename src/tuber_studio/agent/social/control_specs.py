"""Account authority and writing are always owner-only persistent operations."""

from ...core.control_plane import ControlFieldSpec, system_policy_specs
from .models import (
    Challenge,
    ExternalApprovalDispatchRequest,
    Link,
    LoginRequest,
    Send,
    ShareMessage,
    SocialAccess,
    SocialPolicy,
    SocialTemporaryOverrideRequest,
)

SOCIAL_CONTROL_SPECS = (
    *system_policy_specs(
        SocialPolicy,
        "social",
        {
            "channels": ("各身份的社交授权", "T2"),
            "preferred_contact_channel": ("首选联系渠道", "T0"),
            "studio_incoming_calls": ("工坊来电权限", "T2"),
        },
        settings_href="#social",
        writable_fields=frozenset({"preferred_contact_channel"}),
        session_fields=frozenset({"preferred_contact_channel"}),
    ),
    *system_policy_specs(
        SocialAccess,
        "social",
        {
            "capabilities": ("渠道收发权限", "T2"),
            "mode": ("社交回复模式", "T2"),
            "owner_commands": ("允许已验证号主私聊委派", "T2"),
            "approval_confirmations": ("允许已验证号主外部确认待批操作", "T2"),
            "proactive_media": ("允许主动联系发送图片与语音媒体", "T2"),
            "incoming_calls": ("允许渠道来电通知", "T2"),
        },
        settings_href="#social",
    ),
)
SOCIAL_OWNER_ACTIONS = tuple(
    ControlFieldSpec(
        domain="system",
        target="system.social." + key,
        title=title,
        kind="action",
        risk_tier="T2",
        value_schema=model.model_json_schema(),
        allowed_scopes=["persistent"],
        settings_href="#social",
    )
    for key, title, model in (
        ("login", "授权渠道账号", LoginRequest),
        ("logout", "退出渠道账号", LoginRequest),
        ("owner", "核验或解除号主身份", Challenge),
        ("share", "授权联系人原话用于关联私聊", ShareMessage),
        ("link", "核对联系人关联", Link),
        ("send", "发送社交消息", Send),
        ("override", "管理渠道临时授权覆盖", SocialTemporaryOverrideRequest),
        ("approval_dispatch", "向授权外部渠道派发待批确认", ExternalApprovalDispatchRequest),
    )
)
