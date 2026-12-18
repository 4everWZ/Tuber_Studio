"""Bind an authenticated remote identity, independent of any received display name."""

import base64
import io
import json
import time
from uuid import uuid4

import qrcode

from ...core.models import content_hash
from ...core.social import Login, SessionExpired, SocialProfile
from ...core.store import dump
from .models import SocialAccess, SocialAccount, SocialOverview, SocialPolicy

PREFIX = "/api/v1/operations/social"


def qr_image(value):
    if not value:
        return ""
    image = io.BytesIO()
    qrcode.make(value).save(image, format="PNG")
    return "data:image/png;base64," + base64.b64encode(image.getvalue()).decode()


def caps(row):
    return SocialAccess.model_validate_json(row["policy"])


class Accounts:
    def scope(self):
        # The operator's epoch, not a remote nickname or relationship score.
        identity = getattr(getattr(self.runtime, "tasks", None), "identity", None)
        if identity is None:
            raise ValueError("工坊号主身份尚未就绪")
        return tuple(identity())

    def scope_key(self):
        return content_hash(self.scope())

    def profiles(self):
        for meta in self.registry.list_meta():
            if "social" not in meta.capabilities:
                continue
            if not self.registry.is_enabled(meta.id):
                yield SocialProfile(
                    id=meta.id, name=meta.name, platform=meta.id, description="渠道插件已停用"
                )
                continue

            def describe():
                result = SocialProfile.model_validate(self.registry.get(meta.id).social_profile())
                if result.id != meta.id:
                    raise ValueError("渠道声明不一致")
                return result

            result = self.registry.run_isolated(meta.id, describe, mark_success=False, timeout_seconds=None)
            if result.ok:
                yield result.result
            else:
                yield SocialProfile(
                    id=meta.id, name=meta.name, platform=meta.id, description="渠道插件不可用"
                )

    def profile(self, key):
        for profile in self.profiles():
            if profile.id == key and self.registry.is_enabled(key) and profile.capabilities:
                return profile
        raise ValueError("渠道插件未就绪")

    def account(self, key):
        return self.store.one("SELECT * FROM social_accounts WHERE channel=?", (key,))

    def connected(self, key):
        row = self.account(key)
        if not row or row["state"] != "connected" or row["scope_key"] != self.scope_key():
            raise ValueError("渠道尚未登录或创作者身份已变化，请重新连接")
        if not self.registry.is_enabled(key):
            raise ValueError("渠道已停用")
        return row

    def current(self, old):
        row = self.connected(old["channel"])
        if row["epoch"] != old["epoch"]:
            raise ValueError("渠道或授权发生变化，请刷新")
        return row

    def active_accounts(self):
        return self.store.all(
            "SELECT * FROM social_accounts WHERE scope_key=? AND state='connected'", (self.scope_key(),)
        )

    def policy(self):
        return SocialPolicy(channels={a["channel"]: caps(a) for a in self.active_accounts()})

    def revision(self):
        return content_hash(
            [self.scope_key(), self.store.all("SELECT channel,epoch FROM social_accounts ORDER BY channel")]
        )

    def save_policy(self, update):
        if self.revision() != update.revision:
            raise ValueError("身份或授权已更新，请刷新")
        accounts = {a["channel"]: a for a in self.active_accounts()}
        if set(update.policy.channels) - accounts.keys():
            raise ValueError("请先登录要授权的账号")
        changes = []
        for key, row in accounts.items():
            access = update.policy.channels.get(key, SocialAccess())
            if access == caps(row):
                continue
            allowed = set(access.capabilities)
            if not allowed <= set(json.loads(row["caps"])):
                raise ValueError("账号未核实这项能力")
            if not self.registry.is_enabled(key) and allowed:
                raise ValueError("渠道已停用")
            if access.owner_commands and ("direct" not in allowed or not row["owner"]):
                raise ValueError("请先核验号主私聊身份")
            changes.append((access.model_dump_json(), uuid4().hex, time.time(), key))
        with self.store._lock, self.store.db as db:
            db.executemany(
                "UPDATE social_accounts SET policy=?,epoch=?,granted_at=? WHERE channel=?", changes
            )
        self.wake.set()

    def overview(self):
        accounts = []
        scope = self.scope_key()
        for profile in self.profiles():
            key = profile.id
            a = self.account(key) or {}
            changed = bool(a and a["scope_key"] != scope)
            accounts.append(
                SocialAccount(
                    profile=profile,
                    state="revoked" if changed else a.get("state", "offline"),
                    account_id="" if changed else a.get("account_id", ""),
                    name="" if changed else a.get("name", ""),
                    capabilities=[] if changed else json.loads(a.get("caps", "[]")),
                    qr_image="" if changed else qr_image(self.secrets.read(a.get("qr"), "")),
                    reason="创作者身份已变化，请退出并重新登录" if changed else a.get("reason", ""),
                    last_sync=a.get("last_sync", 0),
                    enabled=self.registry.is_enabled(key),
                    callback_path=f"{PREFIX}/callbacks/{key}" if profile.webhook else "",
                    owner_uid="" if changed else a.get("owner", ""),
                )
            )
        return SocialOverview(
            channels=accounts,
            conversations=self.conversations(scope),
            character=self.runtime.character.get("name", ""),
            policy=self.policy(),
            revision=self.revision(),
        )

    async def invoke(self, key, action, *args, model=None, timeout=50):
        if not self.registry.is_enabled(key):
            raise ValueError("渠道已停用")
        plugin = self.registry.get(key)
        expired = False

        async def call():
            nonlocal expired
            try:
                result = await getattr(plugin, action)(*args)
                return model.model_validate(result) if model else result
            except SessionExpired:
                expired = True
            except Exception:
                pass
            # Do not expose transport URLs, tokens, or third-party exceptions to plugin diagnostics.
            raise ValueError("渠道请求未通过校验")

        result = await self.registry.arun_isolated(key, call, timeout_seconds=timeout)
        if expired:
            raise SessionExpired
        if not result.ok:
            raise ValueError("渠道访问失败，请核对账号与服务状态")
        return result.result

    async def login(self, key, fields):
        async with self.login_locks[key]:
            profile = self.profile(key)
            before = self.account(key)
            scope = self.scope_key()
            if before and (before["state"] == "connected" or before["scope_key"] != scope):
                raise ValueError("请先退出原渠道身份")
            previous = self.secrets.read(before["token"], {}) if before else {}
            if set(fields) - {field.key for field in profile.fields} or (
                not previous
                and any(field.required and not fields.get(field.key, "").strip() for field in profile.fields)
            ):
                raise ValueError("请按渠道要求填写登录信息")
            try:
                login = await self.invoke(key, "login", fields, previous, model=Login)
            except SessionExpired:
                self.revoke(key)
                raise ValueError("授权已过期，请重新登录") from None
            if self.scope_key() != scope or self.account(key) != before or not self.registry.is_enabled(key):
                raise ValueError("授权期间身份或渠道已变化")
            if login.state == "connected" and (not login.account_id or not login.session):
                raise ValueError("未能核实渠道账号")
            allowed = (
                sorted(set(login.capabilities) & set(profile.capabilities))
                if login.state == "connected"
                else []
            )
            self.store.execute(
                """INSERT OR REPLACE INTO social_accounts
                (channel,platform,scope_key,state,account_id,name,token,caps,epoch,qr,reason)
                VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    key,
                    profile.platform,
                    scope,
                    login.state,
                    login.account_id,
                    login.name,
                    self.secrets.seal(login.session),
                    dump(allowed),
                    uuid4().hex,
                    self.secrets.seal(login.qr_url),
                    login.reason,
                ),
            )
            self.wake.set()

    def revoke(self, key):
        with self.store._lock, self.store.db as db:
            db.execute("DELETE FROM social_challenges WHERE channel=?", (key,))
            db.execute(
                """UPDATE social_accounts SET state='revoked',policy='{}',token='',cursor='',owner='',
               binding='',caps='[]',qr='',reason='身份授权已撤销',epoch=? WHERE channel=?""",
                (uuid4().hex, key),
            )
            for t in self.store.all("SELECT * FROM social_threads WHERE channel=? AND person_id<>''", (key,)):
                self.detach(db, t)
            db.execute("UPDATE social_threads SET revision=revision+1 WHERE channel=?", (key,))
            db.execute(
                "UPDATE social_messages SET context='' WHERE thread IN (SELECT id FROM social_threads WHERE channel=?)",
                (key,),
            )

    async def logout(self, key):
        async with self.login_locks[key]:
            row = self.account(key)
            if not row:
                return
            self.revoke(key)
            self.store.execute("DELETE FROM social_accounts WHERE channel=?", (key,))
            if row["token"] and self.registry.is_enabled(key):
                try:
                    await self.invoke(key, "logout", self.secrets.read(row["token"]), timeout=8)
                except (ValueError, SessionExpired):
                    raise ValueError("本机授权已解除，远端退出结果未确认") from None
