"""Admission evidence is supplied by adapters. Only this domain decides what it permits."""

from __future__ import annotations

from typing import Literal

from pydantic import Field, model_validator

from ...core.models import StrictModel, content_hash

UsageScope = Literal["all_channels", "interaction_only"]
AudienceKeys = ("account_id", "character_id", "channel", "session_key")


def audience_key(scope):
    if not scope or not all(isinstance(scope.get(k), str) and scope[k].strip() for k in AudienceKeys):
        return ""
    return content_hash([scope[k] for k in AudienceKeys])


class MemeGrant(StrictModel):
    tier: Literal["owner", "approved", "trusted", "reviewed", "private", "legacy"]
    usage_scope: UsageScope = "all_channels"
    source_id: str = Field(default="", max_length=160)
    account_id: str = Field(default="", max_length=120)
    character_id: str = Field(default="", max_length=80)
    channel: str = Field(default="", max_length=80)
    session_key: str = Field(default="", max_length=240)

    @model_validator(mode="after")
    def binding(self):
        if self.tier == "private":
            if not self.audience or self.usage_scope != "interaction_only":
                raise ValueError("私图须绑定完整的原会话并限互动使用")
        elif any(getattr(self, k) for k in AudienceKeys):
            raise ValueError("私域素材不能取得共享授权")
        return self

    @property
    def audience(self):
        return audience_key({k: getattr(self, k) for k in AudienceKeys})


def has_license(name: str) -> bool:
    """Ignore missing-data placeholders from older imports. The owner determines permitted uses."""
    value = (name or "").strip().casefold()
    if "待号主确认授权" in value or value.endswith(("(远程订阅)", "（远程订阅）")):
        return False
    return bool(value and value not in {
        "unknown", "unspecified", "未声明", "未知", "待确认", "未提供", "来源未声明许可",
        "本地导入图包", "待号主确认授权", "未声明许可", "待确认授权", "待核实", "未指定",
    })


def admission(
    *, origin: Literal["owner", "pack", "subscription", "capture"], authorized: bool,
    source_id: str = "", usage_scope: UsageScope = "all_channels", private: dict | None = None,
    license_name: str = "",
) -> tuple[MemeGrant | None, str]:
    """Tag confidence, manifest trust and a recognized character never convey permission."""
    if private is not None and not audience_key(private):
        return None, "缺少可核验的原会话，不能使用私图"
    if not has_license(license_name):
        return None, "请核对素材来源和允许使用的范围"
    if authorized is not True:
        return None, "需要号主确认原会话使用许可" if private is not None else "来源或用途尚未获号主核准"
    if private is not None:
        return MemeGrant(
            tier="private", usage_scope="interaction_only", source_id=source_id,
            **{k: private[k] for k in AudienceKeys},
        ), ""
    tiers = {"owner": "owner", "pack": "approved", "subscription": "trusted", "capture": "reviewed"}
    if origin not in tiers:
        raise ValueError("未识别的素材登记方式")
    return MemeGrant(tier=tiers[origin], usage_scope=usage_scope, source_id=source_id), ""


class CurationCommand(StrictModel):
    character_id: str = Field(min_length=1, max_length=50)
    action: Literal[
        "favorite", "unfavorite", "release", "organize", "limit", "block", "revoke", "restore",
    ]
    group: str = Field(default="", max_length=60)


def access_view(row):
    private = bool(row.get("audience"))
    tier = row.get("tier") or "legacy"
    scope = row.get("max_scope") or "all_channels"
    state = row.get("restriction") or ""
    if state == "blocked":
        reason = "号主已禁止使用及再次采集"
    elif state == "revoked":
        reason = "授权已撤回，须由号主重新核准"
    elif not row["enabled"]:
        state, reason = "disabled", "已停用"
    elif private:
        state, reason = "limited", "私图仅限原账号、角色与原会话"
    elif row["usage_scope"] == "interaction_only":
        state = "limited"
        reason = "原许可仅限互动" if scope == "interaction_only" else "号主限制为仅互动"
    else:
        state, reason = "active", "按渠道与发送位置复核使用权限"
    return dict(
        tier=tier, status=state, max_scope=scope, source_id=row.get("grant_source") or "",
        private=private, reason=reason,
    )


def allowed(row, audience=None):
    if not row["enabled"] or row.get("restriction"):
        return False
    if row.get("max_scope") == "interaction_only" and row["usage_scope"] != "interaction_only":
        return False
    if row.get("audience"):
        return bool(audience and audience.get("private") is True and audience_key(audience) == row["audience"])
    return True
