"""Generate social text in an unprivileged context. Only original verified private turns can enter owner skills."""

import time
from uuid import uuid4

from ...core.identity import without_model_identity
from ...core.models import content_hash
from ...core.skill_plugins import OwnerTurn, execute_command, matching_commands
from ...core.store import dump
from ...persona.self_model import build_self_model_system_message
from .accounts import caps
from .models import Decision, Send
from .threads import require_scope


class Decisions:
    async def decide(self, payload):
        message = build_self_model_system_message(
            self.runtime.character,
            channel="dynamic",
            scene="社交会话",
            task_intent="根据当下意愿、对方和话题决定是否接话。群里注意对话对象，有新信息、情绪变化或未答问题时再加入。没有想说的可以选 silence。outreach 是号主提供的私下联系缘由，根据对方和实际情况决定是否主动联系，不转述内部要求。只生成此处能直接发送的文本。",
        )
        async with self.runtime.offline_generation("background" if "outreach" in payload else "direct"):
            with without_model_identity():
                output = await self.runtime.operation_llm.generate_json(
                    [message, {"role": "user", "content": dump(payload)}],
                    Decision.model_json_schema(),
                    max_tokens=768,
                )
        return Decision.model_validate(output)

    def check_audit(self, t, a, audit):
        self.current(a)
        if audit.get("revision") != self.guard_key(self.conversation(t["id"])[0], a):
            raise ValueError("会话已变化，请重新生成")
        if audit.get("sharing"):
            if t["scope"] != "direct" or t["peer"] != a["owner"]:
                raise ValueError("私聊授权不足")
            self.runtime.private_sharing.validate(audit["sharing"], self.runtime.character)
        if audit.get("linked_sources") and self.contact_memory(t)[1] != audit["linked_sources"]:
            raise ValueError("联系人私聊共享授权已失效，请重新生成")
        self.runtime.world_state.validate_story(audit)
        if audit.get("owner_binding") and audit["owner_binding"] != a["binding"]:
            raise ValueError("号主身份已变化")

    def context(self, t, a, m):
        character = self.runtime.character
        owner = t["scope"] == "direct" and a["owner"] == m["sender"]
        story, story_audit = self.runtime.world_state.fictional_context(
            character["id"], self.scope()[0], public=True
        )
        audit = {"revision": self.guard_key(t, a), "fictional_life": story_audit}
        # A previous reply derived from private memory must not resurrect that memory after withdrawal.
        recent = self.store.all(
            """SELECT direction,sender,text FROM social_messages
            WHERE thread=? AND rowid<? AND text<>'' AND
            ((direction='in' AND state NOT IN ('blocked','command')) OR
             (direction='out' AND state='verified' AND
                 json_extract(NULLIF(audit,''),'$.sharing') IS NULL AND
                 json_extract(NULLIF(audit,''),'$.linked_sources') IS NULL AND
                 json_extract(NULLIF(audit,''),'$.owner_binding') IS NULL AND
                 json_extract(NULLIF(audit,''),'$.fictional_life') IS NULL))
            ORDER BY rowid DESC LIMIT 16""",
            (t["id"], m["seq"]),
        )
        payload = {
            "scope": t["scope"],
            "addressed": m["mentioned"] or t["scope"] == "direct",
            "sender": {"id": m["sender"], "name": m["name"], "owner": owner},
            "relationship": self.actor_view(t, a, m["sender"]),
            "story": story,
            "conversation": list(reversed(recent)),
            "input": m["text"],
            "quoted": bool(m["quote"]),
            "forwarded": bool(m["forwarded"]),
        }
        if owner and not m["forwarded"] and not m["quote"]:
            shared = self.runtime.private_sharing.project_message(
                character,
                dict(
                    platform_user_id=t["peer"],
                    recipient={"uid": t["peer"]},
                    contact_type="reply",
                    delivery_channel="private_message",
                    account_id=self.scope()[0],
                    platform=a["platform"],
                ),
            )
            if shared:
                payload["shared_memory"], audit["sharing"] = shared
        if not owner and t["scope"] == "direct" and not m["forwarded"] and not m["quote"]:
            linked, sources = self.contact_memory(t)
            if linked:
                payload["shared_memory"] = linked
                audit["linked_sources"] = sources
        return payload, audit

    def retain(self, t, a, mid, text, audit, *, action_id="", digest="", state="draft"):
        key = uuid4().hex
        self.store.execute(
            """INSERT INTO social_messages(id,thread,direction,wire_id,sender,name,text,at,
            state,reply_to,grant,audit,request_hash) VALUES(?,?,'out',?,?,?,?,?,?,?,?,?,?)""",
            (
                key,
                t["id"],
                action_id or "draft:" + key,
                a["account_id"],
                a["name"],
                text,
                time.time(),
                state,
                mid,
                self.guard_key(t, a),
                dump(audit),
                digest,
            ),
        )
        return key

    async def outreach(self, key, body):
        """One operator-supplied occasion, one decision. Never push a private reply grant."""
        async with self.drafting[key]:
            t, a = self.conversation(key)
            require_scope(t, a)
            if "proactive_" + t["scope"] not in caps(a).capabilities:
                raise ValueError("该账号未获准主动联系")
            target = (
                "owner" if t["scope"] == "direct" and t["peer"] == a["owner"] else (t["person_id"] or key)
            )
            digest = content_hash([a["scope_key"], target, " ".join(body.reason.split())])
            action_id = "outreach:" + body.request_id
            existing = self.store.one(
                "SELECT thread,request_hash FROM social_messages WHERE wire_id=? AND direction='out' AND thread=?",
                (action_id, key),
            )
            if existing:
                if existing["request_hash"] != digest:
                    raise ValueError("请求编号已用于另一项联系")
                return
            story, stamp = self.runtime.world_state.fictional_context(
                self.runtime.character["id"], self.scope()[0], public=True
            )
            audit = {"revision": self.guard_key(t, a), "fictional_life": stamp, "outreach": digest}
            payload = {
                "scope": t["scope"],
                "outreach": body.reason,
                "story": story,
                "relationship": self.actor_view(t, a, t["peer"]) if t["scope"] == "direct" else {},
            }
            choice = Decision.model_validate(await self.decide(payload))
            self.check_audit(t, a, audit)
            # A linked conversation may already be handling this same occasion.
            if self.store.one(
                """SELECT 1 FROM social_messages WHERE json_extract(NULLIF(audit,''),'$.outreach')=?
                AND direction='out' AND state IN ('draft','sending','uncertain','accepted','verified')""",
                (digest,),
            ):
                raise ValueError("同一联系人已在另一渠道处理此事")
            if choice.action == "silence" or not choice.text.strip():
                self.retain(t, a, "", "", audit, action_id=action_id, digest=digest, state="silent")
            else:
                self.retain(t, a, "", choice.text.strip(), audit, action_id=action_id, digest=digest)

    async def draft(self, key, mid, *, automatic=False):
        async with self.drafting[key]:
            t, a = self.conversation(key)
            require_scope(t, a)
            m = self.source(t, a, mid)
            if m["state"] in {"handled", "command", "processing"} and not automatic:
                raise ValueError("消息已经处理或正在处理中")
            if self.store.one(
                "SELECT 1 FROM social_messages WHERE thread=? AND reply_to=? AND state IN ('draft','sending','accepted','verified','uncertain')",
                (key, mid),
            ):
                raise ValueError("已有回复或待审稿")
            policy = self.runtime.operations.policy()
            if automatic and (not policy["enabled"] or policy["emergency"]):
                raise ValueError("自动运营未开启")
            payload, audit = self.context(t, a, m)
            decision = Decision.model_validate(await self.decide(payload))
            self.check_audit(t, a, audit)
            if self.message(mid)["state"] != m["state"]:
                raise ValueError("原消息已有变化")
            if decision.action == "silence" or not decision.text.strip():
                self.mark(mid, "silent", "本次选择不回复")
                return
            draft = self.retain(t, a, mid, decision.text.strip(), audit)
            self.mark(mid, "draft", "已生成待审回复")
            if (
                automatic
                and caps(a).mode == "auto"
                and policy["epoch"] == self.runtime.operations.policy()["epoch"]
            ):
                await self.send(
                    key,
                    Send(text=decision.text, request_id=draft, draft_id=draft, reply_to=mid),
                    automatic=True,
                )

    async def try_command(self, t, a, m):
        if (
            t["scope"] != "direct"
            or not caps(a).owner_commands
            or a["owner"] != m["sender"]
            or t["peer"] != m["sender"]
            or m["quote"]
            or m["forwarded"]
            or m["at"] < a["granted_at"]
        ):
            return False
        registry = self.runtime.plugins.get_registry("skill")
        matches = await matching_commands(registry, m["text"])
        if not matches:
            return False
        if len(matches) != 1:
            self.mark(m["id"], "blocked", "请每次只指定一项操作")
            return True
        plugin, selection = matches[0]
        scope = self.scope()

        def verify():
            self.authorize(t, a)
            if (
                not self.runtime.tasks.identity.grant_current(scope)
                or not registry.is_enabled(plugin.meta.id)
                or registry.get(plugin.meta.id) is not plugin
            ):
                raise ValueError("号主、角色或技能授权发生变化")

        verify()
        self.mark(m["id"], "command", "已交由号主技能核对，不能重复执行")
        turn = OwnerTurn("social-" + m["id"], m["text"], "social:" + t["id"], scope, verify)
        result = await execute_command(registry, plugin, turn, selection, self.command_model)
        if not result.ok:
            self.mark(m["id"], "command", "执行结果待核对，未重试")
            return True
        verify()
        reply = result.result["reply_text"].strip()
        if not reply:
            return True
        audit = {"revision": self.guard_key(t, a), "owner_binding": a["binding"]}
        draft = self.retain(t, a, m["id"], reply, audit)
        # This single private result belongs to the operator's explicit action grant.
        await self.send(t["id"], Send(text=reply, request_id=draft, draft_id=draft, reply_to=m["id"]))
        return True
