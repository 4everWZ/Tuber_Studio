"""Time-bounded temporary social authorization overrides scoped to account, role, and binding."""

from __future__ import annotations

import json
import time
from uuid import uuid4

from ...core.store import dump
from .accounts import caps
from .models import SocialAccess, SocialPermissionOverride, SocialPolicy, SocialTemporaryOverrideRequest

_POLICY_OVERRIDE_FIELDS = frozenset({"preferred_contact_channel", "studio_incoming_calls"})
_CHANNEL_OVERRIDE_FIELDS = frozenset(
    {"mode", "owner_commands", "approval_confirmations", "proactive_media", "incoming_calls"}
)


class SocialOverrides:
    def _purge_expired_overrides(self) -> None:
        now = time.time()
        self.store.execute(
            "UPDATE social_permission_overrides SET revoked_at=? WHERE revoked_at IS NULL AND expires_at<=?",
            (now, now),
        )

    def _revoke_channel_overrides(self, db, channel: str) -> None:
        now = time.time()
        db.execute(
            "UPDATE social_permission_overrides SET revoked_at=? "
            "WHERE revoked_at IS NULL AND (channel=? OR (channel='' AND json_extract(overrides_json, '$.preferred_contact_channel')=?))",
            (now, channel, channel),
        )

    def _active_override_rows(self, *, channel: str | None = None) -> list[dict]:
        """Pure read-only query of unexpired, binding-valid overrides (safe inside active DB transactions)."""
        scope = self.scope_key()
        now = time.time()
        if channel is None:
            rows = self.store.all(
                "SELECT * FROM social_permission_overrides "
                "WHERE scope_key=? AND revoked_at IS NULL AND expires_at>? ORDER BY created_at ASC, rowid ASC",
                (scope, now),
            )
        else:
            rows = self.store.all(
                "SELECT * FROM social_permission_overrides "
                "WHERE scope_key=? AND channel=? AND revoked_at IS NULL AND expires_at>? "
                "ORDER BY created_at ASC, rowid ASC",
                (scope, channel, now),
            )
        accounts = {row["channel"]: row for row in self.active_accounts()}
        valid: list[dict] = []
        for row in rows:
            ch = row["channel"]
            if not ch:
                valid.append(row)
                continue
            account = accounts.get(ch)
            if (
                not account
                or not self.registry.is_enabled(ch)
                or account["account_id"] != row["account_id"]
                or account["owner"] != row["owner_uid"]
                or account["binding"] != row["binding"]
            ):
                continue
            valid.append(row)
        return valid

    def list_overrides(self) -> list[SocialPermissionOverride]:
        return [
            SocialPermissionOverride(
                id=row["id"],
                channel=row["channel"],
                overrides=json.loads(row["overrides_json"]),
                reason=row["reason"],
                created_at=float(row["created_at"]),
                expires_at=float(row["expires_at"]),
            )
            for row in self._active_override_rows()
        ]

    def effective_access(self, channel_or_row) -> tuple[SocialAccess, float | None]:
        row = self.connected(channel_or_row) if isinstance(channel_or_row, str) else channel_or_row
        base = caps(row)
        data = base.model_dump()
        override_expires: float | None = None
        for ov in self._active_override_rows(channel=row["channel"]):
            patch = json.loads(ov["overrides_json"])
            for key, value in patch.items():
                if key in _CHANNEL_OVERRIDE_FIELDS:
                    if key == "mode" and value not in ("manual", "draft"):
                        continue
                    data[key] = value
            override_expires = max(override_expires or 0.0, float(ov["expires_at"]))
        access = SocialAccess.model_validate(data)
        allowed = set(access.capabilities) & set(json.loads(row["caps"]))
        if not row["owner"] or "direct" not in allowed:
            access = access.model_copy(
                update={
                    "owner_commands": False,
                    "approval_confirmations": False,
                    "incoming_calls": False,
                }
            )
        if "direct" not in allowed or not (allowed & {"image_direct", "gif_direct", "voice_direct"}):
            access = access.model_copy(update={"proactive_media": False})
        return access, override_expires

    def effective_policy(self) -> SocialPolicy:
        base = self.policy()
        preferred = base.preferred_contact_channel
        studio_calls = base.studio_incoming_calls
        for ov in self._active_override_rows(channel=""):
            patch = json.loads(ov["overrides_json"])
            if "preferred_contact_channel" in patch:
                preferred = str(patch["preferred_contact_channel"] or "")
            if "studio_incoming_calls" in patch:
                studio_calls = bool(patch["studio_incoming_calls"])
        channels: dict[str, SocialAccess] = {}
        verified_preferred_candidates: set[str] = set()
        for account in self.active_accounts():
            if not self.registry.is_enabled(account["channel"]):
                continue
            access, _ = self.effective_access(account)
            channels[account["channel"]] = access
            if account["owner"] and "direct" in access.capabilities:
                verified_preferred_candidates.add(account["channel"])
        if preferred and preferred not in verified_preferred_candidates:
            preferred = ""
        return SocialPolicy(
            channels=channels,
            preferred_contact_channel=preferred,
            studio_incoming_calls=studio_calls,
        )

    def _validate_preferred_channel(self, channel: str) -> str:
        channel = channel.strip()
        if not channel:
            return ""
        account = self.connected(channel)
        access = caps(account)
        if not account["owner"] or "direct" not in access.capabilities:
            raise ValueError("首选联系渠道须先连接、核验号主并开启私聊能力")
        return channel

    def set_temporary_override(self, request: SocialTemporaryOverrideRequest) -> SocialPermissionOverride:
        patch = {k: v for k, v in request.overrides.model_dump().items() if v is not None}
        if not patch:
            raise ValueError("请至少指定一项临时覆盖权限")
        channel = request.channel.strip()
        scope = self.scope_key()
        now = time.time()
        expires_at = now + request.duration_minutes * 60
        account_id = ""
        owner_uid = ""
        binding = ""
        if not channel:
            if set(patch) - _POLICY_OVERRIDE_FIELDS:
                raise ValueError("全局临时覆盖仅支持首选联系渠道与工坊来电权限")
            if "preferred_contact_channel" in patch:
                patch["preferred_contact_channel"] = self._validate_preferred_channel(
                    str(patch["preferred_contact_channel"])
                )
        else:
            if set(patch) - _CHANNEL_OVERRIDE_FIELDS:
                raise ValueError("渠道临时覆盖包含不支持的字段")
            account = self.connected(channel)
            allowed = set(caps(account).capabilities) & set(json.loads(account["caps"]))
            if patch.get("owner_commands") and (not account["owner"] or "direct" not in allowed):
                raise ValueError("临时开启私聊委派前请先核验号主并启用私聊")
            if patch.get("approval_confirmations") and (not account["owner"] or "direct" not in allowed):
                raise ValueError("临时开启外部确认前请先核验号主并启用私聊")
            if patch.get("incoming_calls") and (not account["owner"] or "direct" not in allowed):
                raise ValueError("临时开启来电通知前请先核验号主并启用私聊")
            if patch.get("proactive_media") and (
                "direct" not in allowed or not (allowed & {"image_direct", "gif_direct", "voice_direct"})
            ):
                raise ValueError("临时开启主动媒体前请先授权私聊及至少一项图片或语音能力")
            account_id = account["account_id"]
            owner_uid = account["owner"]
            binding = account["binding"]

        oid = uuid4().hex
        with self.store._lock, self.store.db as db:
            db.execute(
                """INSERT INTO social_permission_overrides
                (id, scope_key, channel, account_id, owner_uid, binding, overrides_json, reason, created_at, expires_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    oid,
                    scope,
                    channel,
                    account_id,
                    owner_uid,
                    binding,
                    dump(patch),
                    request.reason,
                    now,
                    expires_at,
                ),
            )
            if channel and patch.get("approval_confirmations") is False:
                self._revoke_channel_approvals(db, channel, "外部确认权限已临时关闭")
        self.wake.set()
        return SocialPermissionOverride(
            id=oid,
            channel=channel,
            overrides=patch,
            reason=request.reason,
            created_at=now,
            expires_at=expires_at,
        )

    def revoke_temporary_override(self, override_id: str) -> bool:
        scope = self.scope_key()
        now = time.time()
        with self.store._lock, self.store.db as db:
            row = db.execute(
                "SELECT channel FROM social_permission_overrides WHERE id=? AND scope_key=? AND revoked_at IS NULL",
                (override_id, scope),
            ).fetchone()
            if not row:
                return False
            db.execute(
                "UPDATE social_permission_overrides SET revoked_at=? WHERE id=?",
                (now, override_id),
            )
            if row["channel"]:
                self._revoke_channel_approvals(db, row["channel"], "临时授权已撤销")
        self.wake.set()
        return True

    def clear_overrides(self, *, channel: str | None = None) -> dict:
        scope = self.scope_key()
        now = time.time()
        with self.store._lock, self.store.db as db:
            if channel is None:
                affected = db.execute(
                    "SELECT DISTINCT channel FROM social_permission_overrides "
                    "WHERE scope_key=? AND revoked_at IS NULL AND channel<>''",
                    (scope,),
                ).fetchall()
                db.execute(
                    "UPDATE social_permission_overrides SET revoked_at=? WHERE scope_key=? AND revoked_at IS NULL",
                    (now, scope),
                )
                for row in affected:
                    self._revoke_channel_approvals(db, row["channel"], "临时授权已清除")
            else:
                db.execute(
                    "UPDATE social_permission_overrides SET revoked_at=? "
                    "WHERE scope_key=? AND channel=? AND revoked_at IS NULL",
                    (now, scope, channel),
                )
                if channel:
                    self._revoke_channel_approvals(db, channel, "临时授权已清除")
        self.wake.set()
        return self.active_overrides()

    def active_overrides(self) -> dict:
        items = self.list_overrides()
        if not items:
            return {"active": False, "count": 0, "scope": None, "overrides": {}, "flat_overrides": {}, "items": []}
        flat: dict[str, object] = {}
        nested: dict[str, object] = {}
        earliest_created = min(item.created_at for item in items)
        latest_expires = max(item.expires_at for item in items)
        for item in items:
            prefix = f"social.{item.channel}" if item.channel else "system.social"
            for key, value in item.overrides.items():
                flat[f"{prefix}.{key}"] = value
                if item.channel:
                    nested.setdefault(item.channel, {})[key] = value
                else:
                    nested[key] = value
        return {
            "active": True,
            "count": len(flat),
            "scope": "session",
            "created_at": earliest_created,
            "expires_at": latest_expires,
            "overrides": nested,
            "flat_overrides": flat,
            "items": [item.model_dump(mode="json") for item in items],
        }

    def configure_policy(self, patch: dict, *, scope: str = "persistent") -> SocialPolicy:
        """Unified control-plane entry point for T0 writable social settings."""
        allowed = {"preferred_contact_channel"}
        if set(patch) - allowed:
            raise ValueError("该社交设置属于高风险权限，请在工作台设置页修改")
        if "preferred_contact_channel" not in patch:
            return self.effective_policy() if scope == "session" else self.policy()
        preferred = self._validate_preferred_channel(str(patch["preferred_contact_channel"] or ""))
        if scope == "session":
            self.set_temporary_override(
                SocialTemporaryOverrideRequest(
                    channel="",
                    overrides={"preferred_contact_channel": preferred},
                    duration_minutes=120,
                    reason="控制面临时切换首选联系渠道",
                )
            )
            return self.effective_policy()
        now = time.time()
        scope_key = self.scope_key()
        with self.store._lock, self.store.db as db:
            db.execute(
                """INSERT INTO social_policy_settings
                (scope_key, preferred_contact_channel, studio_incoming_calls, revision, updated_at)
                VALUES (?, ?, 0, 1, ?)
                ON CONFLICT(scope_key) DO UPDATE SET
                    preferred_contact_channel=excluded.preferred_contact_channel,
                    revision=social_policy_settings.revision+1,
                    updated_at=excluded.updated_at""",
                (scope_key, preferred, now),
            )
        self.wake.set()
        return self.policy()
