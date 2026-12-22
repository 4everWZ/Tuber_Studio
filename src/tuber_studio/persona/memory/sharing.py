"""Owner-approved saved memory for a verified recipient's private reply only."""

from __future__ import annotations

import json
from uuid import uuid4

from pydantic import Field

from ...core.models import StrictModel, content_hash
from ...core.store import dump
from .daily.models import MemoryChanged, contains_memory_credential
from .sources import memory_transaction


class Recipient(StrictModel):
    platform: str = Field(min_length=1, max_length=64)
    uid: str = Field(min_length=1, max_length=256)


class SharingGrant(Recipient):
    memory_id: str = Field(min_length=1, max_length=256)


class SharingRequest(StrictModel):
    revision: str = Field(min_length=1, max_length=128)
    grants: list[SharingGrant]


class SharedItem(StrictModel):
    id: str
    content: str


class SharingOptions(SharingRequest):
    enabled: bool
    recipients: list[Recipient]
    memories: list[SharedItem]


def linked_actors(character, platform, uid, private_owner, registry=None):
    """Only authenticated Studio and verified endpoints of its owner form a group."""
    if not private_owner or not registry:
        return ()
    actors = (("studio", private_owner), *registry.private_actors(character))
    actor = (platform, str(uid))
    return tuple(peer for peer in actors if peer != actor) if actor in actors else ()


class PrivateSharing:
    """Store grant references, never another copy of the original content.

    The authority epoch also changes on switch-away-and-back. A new replacement
    nonce prevents queued replies from reviving after revoke and re-grant.
    """

    def __init__(self, store, daily_memory, unified_memory):
        self.store, self.daily, self.saved = store, daily_memory, unified_memory
        self.authority = self.registry = None
        store.execute("""
            CREATE TABLE IF NOT EXISTS private_memory_sharing(
                account_id TEXT, character_id TEXT, principal TEXT, revision TEXT NOT NULL,
                grants TEXT NOT NULL, PRIMARY KEY(account_id,character_id,principal))
        """)

    def bind_authority(self, authority, registry):
        self.authority, self.registry = authority, registry

    def _scope(self, character, account_id):
        if not self.authority or not account_id or not self.daily.private_owner:
            return None
        scope = self.authority()
        if scope[:-1] != self._binding(character, account_id):
            return None
        return scope

    def _binding(self, character, account_id):
        return [
            str(account_id), character["id"], character["version"], character.get("_edit_identity"),
            self.daily.private_owner,
        ]

    def _recipients(self, scope, character):
        account, role = scope[:2]
        endpoints = self.registry.private_endpoints(character) if hasattr(self.registry, "private_endpoints") else {}
        for platform, uid in linked_actors(character, "studio", scope[-2], scope[-2], self.registry):
            row = self.store.one(
                """SELECT r.data FROM account_relations r JOIN users u ON u.id=r.user_id
                   WHERE r.account_id=? AND r.character_id=? AND u.platform=? AND u.platform_user_id=?""",
                (account, role, platform, uid),
            )
            data = json.loads(row["data"]) if row else {}
            if data.get("personalization_enabled") is not False:
                stamp = data.get("opt_out_updated_at")
                if revision := endpoints.get((platform, uid)):
                    stamp = [stamp, revision]
                yield Recipient(platform=platform, uid=uid), stamp

    def _record(self, binding):
        return self.store.one(
            "SELECT revision,grants FROM private_memory_sharing WHERE account_id=? AND character_id=? AND principal=?",
            (binding[0], binding[1], binding[4]),
        ) or {"revision": "", "grants": "[]"}

    def _snapshot(self, scope, character, *, recipient=None):
        disabled = SharingOptions(enabled=False, revision="disabled", grants=[], recipients=[], memories=[])
        if not scope or not self.authority.grant_current(scope) or self.authority.binding() != scope[:4]:
            return disabled, {}
        preference = self.daily.preference(scope[:3])
        if not preference["enabled"]:
            return disabled, {}
        targets = [
            (peer, stamp) for peer, stamp in self._recipients(scope, character)
            if recipient is None or recipient == (peer.platform, peer.uid)
        ]
        if not targets:
            return disabled, {}
        items = [
            item for item in self.saved.for_prompt("owner", character_id=scope[1], account_id=scope[0])
            if not contains_memory_credential(item["content"])
        ]
        record = self._record(scope)
        # Bind both the source and its content, including edits made to the same ID.
        stamps = {item["id"]: content_hash(item) for item in items}
        eligible = {
            (target.platform, target.uid, key): content_hash(
                [scope, preference, target.model_dump(), opt_out, stamp, "private_reply"]
            )
            for target, opt_out in targets for key, stamp in stamps.items()
        }
        grants = []
        for entry in json.loads(record["grants"]):
            grant = SharingGrant.model_validate(entry["grant"])
            if eligible.get(self._key(grant)) == entry["stamp"]:
                grants.append(grant)
        revision = content_hash([
            scope, preference, record["revision"], stamps,
            [(target.model_dump(), opt_out) for target, opt_out in targets],
        ])
        return SharingOptions(
            enabled=True, revision=revision, grants=grants,
            recipients=[target for target, _ in targets],
            memories=[SharedItem(id=item["id"], content=item["content"]) for item in items],
        ), eligible

    @staticmethod
    def _key(grant):
        return grant.platform, grant.uid, grant.memory_id

    def options(self, character, account_id):
        return self._snapshot(self._scope(character, account_id), character)[0]

    def replace(self, character, account_id, request: SharingRequest):
        scope = self._scope(character, account_id)
        with memory_transaction(self.store.db):
            options, eligible = self._snapshot(scope, character)
            if not options.enabled or options.revision != request.revision:
                raise ValueError("账号、角色、绑定或记忆已变化，请刷新后重新选择")
            keys = [self._key(grant) for grant in request.grants]
            if len(set(keys)) != len(keys) or not set(keys) <= eligible.keys():
                raise ValueError("只能授权当前已核实的私信对象与可用的私人记忆，每项限一次")
            entries = [{"grant": g.model_dump(), "stamp": eligible[self._key(g)]} for g in request.grants]
            self.store.db.execute(
                "INSERT OR REPLACE INTO private_memory_sharing VALUES (?,?,?,?,?)",
                (scope[0], scope[1], scope[-2], uuid4().hex, dump(entries)),
            )
            return self._snapshot(scope, character)[0]

    def _projection(self, scope, character, platform, uid):
        if not scope:
            return None
        record = self._record(scope)
        if not any(
            (entry["grant"]["platform"], entry["grant"]["uid"]) == (platform, uid)
            for entry in json.loads(record["grants"])
        ):
            return None
        options, eligible = self._snapshot(scope, character, recipient=(platform, uid))
        if not options.grants:
            return None
        stamps = {g.memory_id: eligible[self._key(g)] for g in options.grants}
        audit = {
            "account_id": scope[0], "platform": platform, "uid": uid,
            "character_id": scope[1], "character_version": scope[2],
            "epoch": scope[-1], "revision": record["revision"], "sources": stamps,
        }
        content = [item.content for item in options.memories if item.id in stamps]
        return "号主授权在这次私信中使用的记忆：" + dump(content), audit

    def project_message(self, character, event):
        uid = event.get("platform_user_id")
        if (
            not uid or event.get("delivery_channel") != "private_message"
            or event.get("contact_type") != "reply" or (event.get("recipient") or {}).get("uid") != uid
        ):
            return None
        binding = self._binding(character, event.get("account_id"))
        if not binding[-1] or self._record(binding)["grants"] == "[]":
            return None
        scope = self._scope(character, event.get("account_id"))
        return self._projection(scope, character, event.get("platform"), uid)

    def validate(self, audit, character):
        if audit is None:
            return
        if self.authority and isinstance(audit, dict):
            scope = [*self._binding(character, audit.get("account_id")), audit.get("epoch")]
            if self.authority.grant_current(scope):
                current = self._projection(scope, character, audit.get("platform"), audit.get("uid"))
                if current and current[1] == audit:
                    return
        raise MemoryChanged("私信记忆授权已失效，请重新生成")
