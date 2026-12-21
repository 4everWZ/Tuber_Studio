"""Control-plane field declarations and persistence helpers for private call authorization policy."""

from __future__ import annotations

from typing import Any

from ...core.control_plane import ControlFieldSpec, system_policy_specs
from .policy import (
    CallAuthorizationDecision,
    CallType,
    PrivateCallPolicy,
    build_auth_version,
    is_in_quiet_hours,
)

PRIVATE_CALL_POLICY_KEY = "private_call_policy"
PRIVATE_CALL_POLICY_VERSION_KEY = "private_call_policy_version"

PRIVATE_CALL_CONTROL_SPECS: tuple[ControlFieldSpec, ...] = system_policy_specs(
    PrivateCallPolicy,
    "private_call",
    {
        "incoming_enabled": ("允许主动来电", "T2"),
        "allowed_channels": ("允许来电的渠道列表", "T2"),
        "allowed_types": ("允许主动来电的类型", "T1"),
        "quiet_hours_start": ("免打扰开始时间", "T0"),
        "quiet_hours_end": ("免打扰结束时间", "T0"),
        "quiet_hours_timezone": ("免打扰时区", "T0"),
        "allow_urgent_during_quiet_hours": ("免打扰时段允许紧急来电", "T1"),
        "paused": ("暂停主动来电", "T0"),
    },
    settings_href="#settings",
)


def private_call_policy(store: Any) -> PrivateCallPolicy:
    """Read the persisted private call authorization policy."""
    raw = store.get(PRIVATE_CALL_POLICY_KEY, {}) if store is not None else {}
    return PrivateCallPolicy.model_validate(raw if isinstance(raw, dict) else {})


def private_call_policy_version(store: Any) -> int:
    """Return the monotonic revision counter for private call authorization changes."""
    if store is None:
        return 1
    raw = store.get(PRIVATE_CALL_POLICY_VERSION_KEY, 1)
    return int(raw) if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 1 else 1


def save_private_call_policy(store: Any, patch: PrivateCallPolicy | dict[str, Any]) -> tuple[PrivateCallPolicy, int]:
    """Validate and persist a private call policy update, bumping policy version."""
    current = private_call_policy(store).model_dump()
    if isinstance(patch, PrivateCallPolicy):
        changes = patch.model_dump(exclude_unset=True)
    elif isinstance(patch, dict):
        changes = dict(patch)
    else:
        raise ValueError("无效的来电授权配置")
    if not changes:
        raise ValueError("请提供至少一项要更新的来电授权配置")
    updated = PrivateCallPolicy.model_validate(current | changes)
    next_version = private_call_policy_version(store) + 1
    store.set(PRIVATE_CALL_POLICY_KEY, updated.model_dump())
    store.set(PRIVATE_CALL_POLICY_VERSION_KEY, next_version)
    return updated, next_version


class DefaultCallAuthorizationPolicy:
    """Default studio authorization evaluator backed by persisted PrivateCallPolicy."""

    def __init__(self, store: Any):
        self.store = store

    def current_auth_version(self, *, account_id: str, character_id: str) -> str:
        return build_auth_version(account_id, character_id, private_call_policy_version(self.store))

    def authorize_call(
        self,
        *,
        account_id: str,
        character_id: str,
        channel: str,
        call_type: CallType,
        session_id: str | None,
        auth_version: str | None,
        now: float,
    ) -> CallAuthorizationDecision:
        del session_id
        policy = private_call_policy(self.store)
        current_version = self.current_auth_version(account_id=account_id, character_id=character_id)
        if auth_version is not None and auth_version != current_version:
            return CallAuthorizationDecision(
                allowed=False,
                reason="authorization_version_changed",
                auth_version=current_version,
                revoked=True,
            )
        if policy.paused:
            return CallAuthorizationDecision(
                allowed=False,
                reason="call_policy_paused",
                auth_version=current_version,
                revoked=True,
            )
        if not policy.incoming_enabled:
            return CallAuthorizationDecision(
                allowed=False,
                reason="incoming_calls_disabled",
                auth_version=current_version,
            )
        if channel not in policy.allowed_channels:
            return CallAuthorizationDecision(
                allowed=False,
                reason="channel_not_authorized",
                auth_version=current_version,
                channel_allowed=False,
            )
        if call_type not in policy.allowed_types:
            return CallAuthorizationDecision(
                allowed=False,
                reason="call_type_not_authorized",
                auth_version=current_version,
                type_allowed=False,
            )
        if is_in_quiet_hours(policy, now) and not (call_type == "urgent" and policy.allow_urgent_during_quiet_hours):
            return CallAuthorizationDecision(
                allowed=False,
                reason="quiet_hours_active",
                auth_version=current_version,
                quiet_hours_blocked=True,
            )
        return CallAuthorizationDecision(
            allowed=True,
            reason="authorized",
            auth_version=current_version,
        )
