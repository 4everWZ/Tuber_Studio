"""Generate social text in an unprivileged context. Only original verified private turns can enter owner skills."""

import time
from uuid import uuid4

from ...core.identity import without_model_identity
from ...core.models import content_hash
from ...core.skill_plugins import OwnerTurn, execute_command, matching_commands
from ...core.store import dump
from ...core.turns import model_request_guard
from ...persona.assets.meme_selection import curation_intent
from ...persona.interaction import Interaction
from ...persona.memory.activity_gaps import long_gap
from ...persona.memory.association import RecallRequest, with_recall
from ...persona.memory.projection import automatic_public_memory, validate_memory_projection
from ...persona.self_model import build_self_model_system_message
from .accounts import caps
from .history import dialogue, history_before, prepare_decision
from .models import Decision, Send
from .threads import require_scope


class Decisions:
    async def decide(self, payload):
        message = build_self_model_system_message(
            self.runtime.character,
            channel="dynamic",
            scene="社交会话",
            task_intent=(
                "按当前心情、关系和话题决定是否回应。先看有没有找自己、未答的问题或没完成的约定。"
                "用 signals 描述这次有没有新信息、情绪变化、表达欲和相关性。topic 用能承接前文的简短主题。"
                "pending 表示仍欠答复或行动，resolved 只在原问题或约定确实已解决时使用。"
                "普通附和无需回敬，群里没被点名时，只有独立补充才接话，在 contribution 中概括增量。silence 表示自然收尾。"
                "在 available_actions 内选动作。meme 只选一个候选 meme_id，不写字；reply_meme 才搭配正文。"
                "按动作、心情、关系和共同梗选图。familiar_here 只表示本会话曾多次用过。"
                "所选图想常用可设 curation=save，想取消收藏用 archive，其余用 auto。"
                "outreach 是号主私下提供的联系缘由，由你决定是否主动联系，不转述内部要求。"
            ),
        )
        async with self.runtime.offline_generation("background" if "outreach" in payload else "direct"):
            with without_model_identity():
                schema = Decision.model_json_schema()
                if payload.get("may_recall_public_memory"):
                    schema = with_recall(schema)
                messages = await prepare_decision(self.runtime, message, payload, schema, 768)
                output = await self.runtime.operation_llm.generate_json(messages, schema, max_tokens=768)
        if payload.get("may_recall_public_memory") and isinstance(output, dict) and output.get("action") == "recall_public_memory":
            return RecallRequest.model_validate(output)
        return Decision.model_validate(output)

    async def choose(self, t, a, payload, audit, *, event, manual=False):
        service = Interaction(self.store)
        options = self.media_options(
            t, a, payload.get("input", payload.get("outreach", "")), relationship=payload.get("relationship"),
        )
        allowed = ["reply"]
        if options.candidates and options.standalone:
            allowed.append("meme")
        if options.candidates and options.bundled:
            allowed.append("reply_meme")
        actor = (payload.get("sender") or {}).get("id", t["peer"])
        params = dict(
            channel=t["channel"],
            account=self.scope()[0],
            character=self.runtime.character["id"],
            thread=t["id"],
            actor=actor,
            event=event,
            addressed=bool(payload.get("addressed", True)),
            relationship=payload.get("relationship"),
            participation="discussion" if payload.get("addressed") is False else "direct",
            allowed=allowed,
            text=payload.get("input", payload.get("outreach", "")),
        )
        payload["interaction"] = service.context(**params)
        if options.candidates:
            payload["memes"] = [item.model_dump(exclude={"url"}) for item in options.candidates]
        def recall(query=None):
            char = self.runtime.character
            projection = automatic_public_memory(
                self.runtime, (params["account"], char["id"], char["version"]), "direct_message",
                cues=params["text"], search=query, emotion=(params["relationship"] or {}).get("current_emotion"),
            )
            if projection.enabled:
                audit["public_recall"] = projection.audit
                if not query:
                    payload["may_recall_public_memory"] = True
                if projection.items or query:
                    payload["public_memories"] = projection.context_items

        if t["scope"] == "direct" and not payload.get("shared_memory") and "input" in payload:
            recall()
        with model_request_guard(lambda: self.check_audit(t, a, audit)):
            self.check_audit(t, a, audit)
            decision = await self.decide(payload)
            if isinstance(decision, RecallRequest) and payload.pop("may_recall_public_memory", False):
                self.check_audit(t, a, audit)
                recall(decision.query)
                self.check_audit(t, a, audit)
                decision = await self.decide(payload)
            decision = Decision.model_validate(decision)
        self.check_audit(t, a, audit)
        image = decision.action in ("meme", "reply_meme")
        if image and decision.meme_id not in {item.meme_id for item in options.candidates}:
            allowed.clear()
        if decision.action == "meme" and decision.text.strip() or not image and decision.meme_id:
            allowed.clear()
        outcome = service.decide(
            **params,
            proposed=decision.action,
            reply=decision.text,
            signals=decision.signals,
            preview=manual,
            defer=True,
        )
        if outcome.action == "silence":
            return "", "", outcome.reason
        audit["interaction"] = outcome.id
        if image:
            audit["meme_id"] = decision.meme_id
            if intent := curation_intent(decision.curation):
                audit["curation"] = intent
        return decision.text.strip(), decision.meme_id, outcome.reason

    def check_audit(self, t, a, audit):
        self.current(a)
        if audit.get("public_recall"):
            validate_memory_projection(self.runtime, audit["public_recall"])
        if audit.get("revision") != self.guard_key(self.conversation(t["id"])[0], a):
            raise ValueError("会话已变化，请重新生成")
        if audit.get("sharing"):
            if t["scope"] != "direct" or t["peer"] != a["owner"]:
                raise ValueError("私聊授权不足")
            self.runtime.private_sharing.validate(audit["sharing"], self.runtime.character)
        if audit.get("linked_sources") and self.contact_memory(t)[1] != audit["linked_sources"]:
            raise ValueError("联系人私聊共享授权已失效，请重新生成")
        if stamp := audit.get("history"):
            history, _, _ = history_before(self, t, a, stamp["before"])
            if content_hash(history) != stamp["revision"]:
                raise ValueError("会话原文或送达记录已变化，请重新生成")
        if recency := audit.get("contact_recency"):
            preference = self.runtime.daily_memory.preference(recency["memory_scope"])
            if not preference["enabled"] or preference["revision"] != recency["memory_revision"] or (
                self.runtime.relationships.profile_revision(
                    *recency["memory_scope"][:2], a["platform"], recency["sender"],
                ) != recency["profile_revision"]
            ):
                raise ValueError("联系记录授权已变化，请重新生成")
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
        recent, audit["history"] = dialogue(self, t, a, m)
        payload = {
            "scope": t["scope"],
            "addressed": m["mentioned"] or t["scope"] == "direct",
            "sender": {"id": m["sender"], "name": m["name"], "owner": owner},
            "relationship": self.actor_view(t, a, m["sender"]),
            "story": story,
            "conversation": recent,
            "input": m["text"],
            "voice_transcript": bool(m["voice"]),
            "quoted": bool(m["quote"]),
            "forwarded": bool(m["forwarded"]),
        }
        memory_scope = [self.scope()[0], character["id"], character["version"]]
        preference = self.runtime.daily_memory.preference(memory_scope)
        if payload["relationship"] and preference["enabled"]:
            previous = max((item["at"] for item in recent if item["direction"] == "in" and item["sender"] == m["sender"]
                            and 0 < item["at"] < m["at"]), default=None)
            if elapsed := long_gap(previous, now=m["at"], timezone=self.runtime.world_state.timezone()):
                payload["contact_recency"] = f"在此会话中，上次收到对方发言为{elapsed}。"
                audit["contact_recency"] = {"memory_scope": memory_scope, "memory_revision": preference["revision"],
                    "sender": m["sender"], "profile_revision": self.runtime.relationships.profile_revision(
                        *memory_scope[:2], a["platform"], m["sender"],
                    )}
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

    def retain(self, t, a, mid, text, audit, *, action_id="", digest="", state="draft", voice=False):
        key = uuid4().hex
        self.store.execute(
            """INSERT INTO social_messages(id,thread,direction,wire_id,sender,name,text,at,
            state,reply_to,grant,audit,request_hash,voice) VALUES(?,?,'out',?,?,?,?,?,?,?,?,?,?,?)""",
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
                voice,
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
            text, meme_id, reason = await self.choose(t, a, payload, audit, event=action_id)
            # A linked conversation may already be handling this same occasion.
            if self.store.one(
                """SELECT 1 FROM social_messages WHERE json_extract(NULLIF(audit,''),'$.outreach')=?
                AND direction='out' AND state IN ('draft','sending','uncertain','accepted','verified')""",
                (digest,),
            ):
                raise ValueError("同一联系人已在另一渠道处理此事")
            if not text and not meme_id:
                mid = self.retain(t, a, "", "", audit, action_id=action_id, digest=digest, state="silent")
                self.mark(mid, "silent", reason)
            else:
                self.retain(t, a, "", text, audit, action_id=action_id, digest=digest)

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
            text, meme_id, reason = await self.choose(
                t,
                a,
                payload,
                audit,
                event=m["wire_id"],
                manual=not automatic and m["state"] in ("silent", "draft"),
            )
            if self.message(mid)["state"] != m["state"]:
                raise ValueError("原消息已有变化")
            if not text and not meme_id:
                self.mark(mid, "silent", reason)
                return
            voice = bool(m["voice"] and text and not meme_id and self.can_send_voice(t, a))
            draft = self.retain(t, a, mid, text, audit, voice=voice)
            self.mark(mid, "draft", "已生成待审回复")
            effective_access, _ = self.effective_access(a)
            if (
                automatic
                and effective_access.mode == "auto"
                and policy["epoch"] == self.runtime.operations.policy()["epoch"]
            ):
                await self.send(
                    key,
                    Send(text=text, voice=voice, meme_id=meme_id, request_id=draft, draft_id=draft, reply_to=mid),
                    automatic=True,
                )

    async def try_command(self, t, a, m):
        effective_access, _ = self.effective_access(a)
        if (
            t["scope"] != "direct"
            or m["voice"]
            or not effective_access.owner_commands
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
            fresh_access, _ = self.effective_access(self.connected(a["channel"]))
            if (
                not fresh_access.owner_commands
                or not self.runtime.tasks.identity.grant_current(scope)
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
        if result.result.get("already_dispatched"):
            return True
        reply = result.result["reply_text"].strip()
        if not reply:
            return True
        audit = {"revision": self.guard_key(t, a), "owner_binding": a["binding"]}
        if receipt_ref := result.result.get("receipt_ref"):
            audit["delegation_receipt_ref"] = receipt_ref
            audit["delegation_skill_id"] = plugin.meta.id
        if tool_receipt := result.result.get("tool_receipt"):
            audit["tool_receipt"] = tool_receipt
        draft = self.retain(t, a, m["id"], reply, audit)
        # This single private result belongs to the operator's explicit action grant.
        await self.send(t["id"], Send(text=reply, request_id=draft, draft_id=draft, reply_to=m["id"]))
        return True
