"""Operator dynamic drafting, presentation metadata, and continuation edits."""

import json
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from uuid import uuid4

from ....core.identity import identity_messages, runtime_identity
from ....core.meter import budgeted_json
from ....core.models import content_hash
from ....core.text import detect_reasoning_leak, operation_output_diagnostics
from ....infra.platforms.bilibili.dynamics import read_dynamic_caption, validate_text
from ....persona.memory.observations import ObservationLedger
from ...kernel.closeout_material import closeout_dynamic_sources, public_period_brief
from ...kernel.feedback import FeedbackPublication
from ...kernel.generation import generate_with_recovery
from ..mentions import (
    MENTION_INSTRUCTION,
    MENTION_REQUESTS,
    bind_mentions,
    rebase_mentions,
    retained_mentions,
)
from .dedup import filter_auto_dynamic_sources, guard_auto_dynamic, recent_consumed_source_ids
from .editorial import (
    LIFE_PERSPECTIVE,
    editorial_alignment_review,
    editorial_summary,
    evaluate_structured_dynamic,
)
from .evaluator import dynamic_decision_messages
from .materials import default_link_source_ids
from .mention_intent import draft_mention_selection, retained_selection, validate_dynamic_mentions
from .repository import _content_hash, _has_legacy_chat_lineage, _json
from .turns import (
    check_story_generation,
    dynamic_activity_summary,
    editorial_materials,
    evaluate_native_dynamic,
    revise_native_dynamic_caption,
    should_use_native_dynamic_turns,
    unbound_source_review,
)


@dataclass(frozen=True)
class CloseoutSubmission:
    step_id: str
    binding: dict
    payload: dict
    check: Callable


def _closeout_presentation(source):
    presentation = {"image_choice": "text_only", "link_source_ids": [source["id"]]}
    if "points" in source:
        presentation["points"] = source["points"]
    if "invitation_selection" in source:
        presentation.update(source["invitation_selection"])
    if "editorial_intent" in source:
        presentation["editorial_intent"] = source["editorial_intent"]
    return presentation


class DynamicsDrafterMixin:
    def _valid_sources(self, row):
        if not self._scene_current(row):
            return False
        if _has_legacy_chat_lineage(row):
            return False
        char = self._character()
        sources = row["sources"]
        dependencies = [item for source in sources for item in source.get("memory_dependencies", [])]
        dependencies.extend(json.loads(row.get("context_sources") or "[]"))
        if ObservationLedger.references_desktop(
            self.store, (source.get("id", "") for source in [*sources, *dependencies]),
        ):
            return False
        if len(sources) == 1 and (
            (row.get("manual") and sources[0].get("type") == "operator_topic")
            or sources[0].get("type") == "operations_closeout"
        ):
            decision = self.store.one("SELECT sources FROM dynamic_decisions WHERE id=?", (row["decision_id"],))
            matched = (
                (row["character_id"], row["character_version"]) == (char["id"], char["version"])
                and decision is not None
                and json.loads(decision["sources"]) == sources
            )
            if not matched:
                return False
            source = sources[0]
            if not source.get("closeout_id"):
                return True
            run = self.store.one("SELECT * FROM operation_schedule_closeouts WHERE id=?", (source["closeout_id"],))
            if not run or run["cancelled"] or run["account_id"] != row.get("account_id", self._source_account()):
                return False
            current = {item["id"]: item for item in closeout_dynamic_sources(public_period_brief(self.store, run))}
            return all(current.get(item["id"]) == item for item in source["events"])
        originals = [{key: value for key, value in source.items() if key != "memory_dependencies"} for source in sources]
        bound_ids = [s["id"] for s in originals + dependencies]
        current = {s["id"]: s for s in self._sources(bound_ids=bound_ids)}

        def unchanged(source):
            fresh = current.get(source["id"])
            if not fresh:
                return False
            if source["type"] == "watched_video" and source.get("material_version"):
                return fresh.get("material_version") == source["material_version"]
            if source.get("original_author") and source["original_author"].get("uid") != (
                fresh.get("original_author") or {}
            ).get("uid"):
                return False
            return all(fresh.get(key) == value for key, value in source.items()
                       if key not in {"observed_at", "original_author"})

        return (
            row["character_id"] == char["id"]
            and row["character_version"] == char["version"]
            and all(unchanged(source) for source in originals + dependencies)
        )

    async def prepare_schedule_closeout(self, run, brief, character, *, guard, request_guard=None):
        source_id = f"operations-closeout:{run['id']}"
        async with self.evaluation_lock:
            existing = self.store.one(
                "SELECT id FROM dynamic_posts WHERE account_id=? AND character_id=? AND source_ids=? "
                "AND status<>'reconsidered' ORDER BY id DESC LIMIT 1",
                (run["account_id"], character["id"], _json([source_id])),
            )
            if existing:
                return self._post(existing["id"])
            if run.get("dynamic_retry_at"):
                # Keep the authorized period and refresh its evidence on wakeup.
                brief = public_period_brief(self.store, run)
            sources = closeout_dynamic_sources(brief)
            if not sources:
                return None
            guard()
            current = {item["id"]: item for item in closeout_dynamic_sources(public_period_brief(self.store, run))}
            sources = [item for item in sources if current.get(item["id"]) == item]
            if not sources:
                return None
            coordinator = getattr(self.runtime, "continuations", None)
            evaluation_id = source_id + (f":retry:{run['dynamic_retry_at']}" if run.get("dynamic_retry_at") else "")
            previous = coordinator.find("generation.dynamics", evaluation_id) if coordinator else None
            binding = previous["binding"] if previous else None
            # A receipt for our previous dynamic is history, not a new
            # experience. A liked comment may still supply concrete material.
            candidates = [item for item in sources if item["event_kind"] != "public_dynamic"
                          and (item["event_kind"] != "confirmed_like" or item["text"] != item["title"])]
            if not binding or binding["source_sha256"] == content_hash(candidates):
                sources = candidates
            if not sources:
                return None
            if binding and binding["source_sha256"] != content_hash(sources):
                raise ValueError("收尾动态原取材已变化")
            account = run["account_id"]
            consumed = recent_consumed_source_ids(self.store, account_id=account, character_id=character["id"])
            # Keep the entire frozen pool for follow-ups and continuation bindings.
            if not filter_auto_dynamic_sources(sources, consumed_ids=consumed):
                return None
            closeout_note = "排班收尾仅为可选分享时机，不构成必须发动态的理由；可从本期公开经历中挑选真有新视角的事，也可以直接沉默、积累、合并或搁置。"
            current_time = datetime.now().astimezone().isoformat()
            recent_posts = self._recent_public_posts(character, account_id=account)
            related_posts = self._related_posts(character, account, sources)
            async with self.runtime.offline_generation("background"):
                if should_use_native_dynamic_turns(self):
                    data, audit = await evaluate_native_dynamic(
                        self, char=character, evaluation_account=account,
                        recent_posts=recent_posts,
                        related_posts=related_posts,
                        public_sources=sources, unified_public=[], current_time=current_time,
                        evaluation_id=evaluation_id, history_allowed=False, guard=guard,
                        tool_guard=request_guard or guard,
                        resume_binding=binding,
                        editorial_intent=closeout_note,
                    )
                else:
                    data, audit = await evaluate_structured_dynamic(
                        self,
                        char=character,
                        generation_identity=runtime_identity(self.runtime, character, account or None),
                        evaluation_account=account,
                        recent_posts=recent_posts,
                        related_posts=related_posts,
                        public_sources=sources,
                        sources=sources,
                        current_time=current_time,
                        manual=False,
                        default_interval=self.policy()["evaluate_interval_seconds"],
                        guard=guard,
                        request_guard=request_guard or guard,
                        evaluation_id=evaluation_id,
                        task_context={"sources": sources, "current_time": current_time},
                        resume_binding=binding,
                        editorial_intent=closeout_note,
                        allow_web_fetch=False,
                        dynamic_decision_messages_fn=dynamic_decision_messages,
                        dynamic_activity_summary_fn=dynamic_activity_summary,
                        editorial_materials_fn=editorial_materials,
                        unbound_source_review_fn=unbound_source_review,
                    )
            guard()
            if data["action"] == "post" and not data.get("source_review"):
                if review := unbound_source_review(data["content"], sources, data["source_ids"]):
                    data["source_review"] = review
                elif review := editorial_alignment_review(data, sources):
                    data["source_review"] = review
            data = guard_auto_dynamic(
                self.store, data, account_id=account, character_id=character["id"], sources=sources,
            )
            if data["action"] != "post":
                self._save_decision(character, False, data | {"evaluation_account_id": account}, sources,
                                    schedule=False, account_id=account, decide_image=False,
                                    continuation_id=audit["id"] if audit else None)
                return None
            source_ids = set(data["source_ids"])
            events = [source for source in sources if source["id"] in source_ids]
            review = data.get("source_review") or data.get("mention_review")
            if not review and audit and audit["state"] == "awaiting_review":
                review = audit["feedback"].get("message") or "正文诊断尚待审核"
            if not events and not review:
                return None
            link_ids = set(data["link_source_ids"])
            snapshot = {
                "id": source_id,
                "type": "operations_closeout",
                "text": data["content"],
                "closeout_id": run["id"],
                "events": events,
                "references": [item for item in events if item["id"] in link_ids],
                "points": data["points"],
            }
            if intent := editorial_summary(data.get("editorial_decision")):
                snapshot["editorial_intent"] = intent
            if data.get("invitations"):
                selection = await draft_mention_selection(self, data, events)
                snapshot["invitation_selection"] = selection
                review = review or selection.get("mention_review")
            data["source_ids"] = [source_id]
            data["presentation"] = _closeout_presentation(snapshot)
            decision = self._save_decision(
                character, False, data, [snapshot], review, schedule=False, account_id=run["account_id"], decide_image=False,
                continuation_id=audit["id"] if audit else None,
            )
            if review:
                self._status(decision["post_id"], "pending_review", review)
            return self._post(decision["post_id"])

    async def publish_schedule_closeout(self, draft, scheduled_guard):
        # Only the fresh scheduled result may be sent. Reopening a rejection,
        # even with identical text, belongs to the reviewer.
        source = draft["sources"][0] if len(draft["sources"]) == 1 else {}
        if (
            draft["status"] != "pending_review" or draft.get("attempted_at")
            or draft["updated_at"] != draft["created_at"]
            or not source.get("closeout_id") or draft["content"] != source.get("text")
            or draft.get("error") or draft["presentation"] != _closeout_presentation(source)
            or draft.get("image_ref") or draft.get("meme_id") or draft.get("comment_card")
            or operation_output_diagnostics(draft["content"])["needs_review"]
        ):
            return draft
        character = scheduled_guard()
        binding = self._publication_binding(draft, draft["account_id"], character)
        payload = self._outgoing(draft, character)

        def check(row, *, publishing=False):
            current = scheduled_guard()
            allowed = {"publishing"} if publishing else {"pending_review"}
            policy = self.policy()["base"]
            if (not policy["enabled"] or not policy["auto_publish"] or row["status"] not in allowed
                    or (not publishing and row["review_key"] != draft["review_key"]) or not self._valid_sources(row)
                    or self._publication_binding(row, row["account_id"], current) != binding
                    or self._outgoing(row, current) != payload):
                raise ValueError("收尾动态的自动发布权限、正文或来源已变化，草稿已保留")

        submission = CloseoutSubmission(f"schedule-closeout:{draft['id']}", binding, payload, check)
        return await self.publish(draft["id"], expected_text=draft["content"], submission=submission)

    async def create_operator_draft(self, character, request_id, topic, *, account=""):
        source = {"id": f"operator-topic:{request_id}", "type": "operator_topic",
                  "text": topic or "选一个你自己想分享的话题"}
        sources = [source]
        async with self.evaluation_lock:
            existing = self.store.one(
                "SELECT id, character_id, character_version, sources, account_id FROM dynamic_posts "
                "WHERE manual=1 AND source_ids=?",
                (_json([source["id"]]),),
            )
            if existing:
                if (
                    (existing["character_id"], existing["character_version"])
                    != (character["id"], character["version"])
                    or json.loads(existing["sources"]) != sources
                    or existing["account_id"] != account
                ):
                    raise ValueError("请求已用于其他动态草稿")
                return self._post(existing["id"])
            scope = self.runtime.browsing.discovery.history_scope
            if str(scope()[0] or "") != account:
                raise ValueError("账号已切换，请重新交接动态素材")
            identity = runtime_identity(self.runtime, character, account or None)
            if should_use_native_dynamic_turns(self):
                evaluation_id = f"operator-topic:{request_id}"
                coordinator = getattr(self.runtime, "continuations", None)
                previous = coordinator.find("generation.dynamics", evaluation_id) if coordinator else None
                binding = previous["binding"] if previous else None
                if binding and (binding["source_sha256"] != content_hash(sources) or binding["self_identity"] != identity):
                    raise ValueError("请求的角色、账号或动态素材已变化")
                async with self.runtime.offline_generation("background"):
                    data, _ = await evaluate_native_dynamic(
                        self,
                        char=character,
                        evaluation_account=account,
                        recent_posts=[],
                        related_posts=[],
                        public_sources=sources,
                        unified_public=[],
                        current_time=datetime.now().astimezone().isoformat(),
                        topic=topic or "选一个你自己想分享的话题",
                        manual=True,
                        evaluation_id=evaluation_id,
                        resume_binding=binding,
                        history_allowed=False,
                    )
                current = self._character()
                if (current["id"], current["version"]) != (character["id"], character["version"]) or (
                    runtime_identity(self.runtime, current, account or None) != identity
                ) or str(scope()[0] or "") != account:
                    raise ValueError("生成期间账号或角色已变化")
                if data["action"] != "post":
                    raise ValueError("本次没有可保存的动态正文")
                if source["id"] not in data["source_ids"]:
                    data["source_ids"] = [source["id"], *data["source_ids"]]
            else:
                messages = dynamic_decision_messages(
                    character, [], sources, current_time=datetime.now().astimezone().isoformat()
                )
                messages.append({
                    "role": "system",
                    "content": ("根据 operator_topic 写一条动态草稿，选 post 并引用这项来源。" if topic else
                                "从你自己感兴趣的话题写一条动态草稿，选 post。"),
                })
                async with self.runtime.offline_generation("background"):
                    result = await budgeted_json(
                        self.runtime.operation_llm, identity_messages(messages, identity), self.decision_schema(sources),
                        max_tokens=512,
                    )
                current = self._character()
                if (current["id"], current["version"]) != (character["id"], character["version"]) or (
                    runtime_identity(self.runtime, current, account or None) != identity
                ) or str(scope()[0] or "") != account:
                    raise ValueError("生成期间账号或角色已变化")
                data = self._parse(result, sources)
                if data["action"] != "post" or data["source_ids"] != [source["id"]]:
                    raise ValueError("本次没有可保存的动态正文")
            data["presentation"] = await self._presentation(data, sources)
            if str(scope()[0] or "") != account or self._character() != current:
                raise ValueError("核对提及期间账号或角色已变化")
            review = data.get("source_review") or unbound_source_review(
                data["content"], sources, data["source_ids"],
            )
            saved = self._save_decision(character, True, data, sources, review, generation_identity=identity,
                                        schedule=False, account_id=account)
            if review:
                self._status(saved["post_id"], "pending_review", review)
            return self._post(saved["post_id"])

    async def propose_dynamic_edit(self, character, request_id, identifier, instruction, *, replacement_image=None):
        adapter = self.account.adapter
        account = str(await self.account.account_id())
        if self.store.one("SELECT 1 FROM dynamic_edits WHERE request_id=?", (request_id,)):
            previous = self.dynamic_edit(request_id, account, character["id"])
            if previous["platform_id"] != identifier or previous.get("replacement_image") != replacement_image:
                raise ValueError("这次修订请求已绑定另一条动态")
            return previous
        post = self.store.one(
            "SELECT id FROM dynamic_posts WHERE status='published' AND account_id=? AND character_id=?"
            " AND json_extract(receipt,'$.dynamic_id')=?",
            (account, character["id"], identifier),
        )
        if not post:
            raise ValueError("找不到当前账号和角色从工作台发布的这条动态")
        row = self._post(post["id"])
        if replacement_image is not None:
            return await self.create_manual_dynamic_edit(row["id"], row["content"],
                                                         request_id=request_id, replacement_image=replacement_image)
        original = await read_dynamic_caption(adapter, identifier, account)
        if not self._valid_sources(row):
            raise ValueError("原动态的公开来源已变化")
        if should_use_native_dynamic_turns(self):
            async with self.runtime.offline_generation("background"):
                raw_caption, mentions, pending = await revise_native_dynamic_caption(self, row, original, instruction)
            if adapter is not self.account.adapter or self._post(row["id"]) != row or not self._valid_sources(row):
                raise ValueError("账号、动态或公开来源已变化")
            caption = self._edit_caption(row, raw_caption)
            if pending:
                raise ValueError("请在编辑要求中提供要 @ 的 B 站 UID 和当前昵称")
        else:
            async with self.runtime.offline_generation("background"):
                check_story_generation(self.store, row["sources"])
                result = await budgeted_json(self.runtime.operation_llm, [
                    {"role": "system", "content": (
                        "按号主的要求改写一条已经发布的动态。只输出可直接使用的正文。"
                        "原来的 @ 保留正文中的写法。只有号主要求改提及时才填 mentions，空列表表示全部移除。"
                        + LIFE_PERSPECTIVE + MENTION_INSTRUCTION
                    )},
                    {"role": "user", "content": _json({
                        "instruction": instruction, "original": original["text"], "original_mentions": original.get("mentions", []),
                        "public_sources": [
                            {key: value for key, value in source.items() if key != "memory_dependencies"}
                            for source in row["sources"]
                        ],
                    })},
                ], {
                    "type": "object", "additionalProperties": False, "required": ["caption"],
                    "properties": {"caption": {"type": "string", "minLength": 1}, "mentions": MENTION_REQUESTS},
                }, max_tokens=1024)
            if not isinstance(result, dict) or "caption" not in result or set(result) - {"caption", "mentions"}:
                raise ValueError("模型未返回完整的动态修订")
            if adapter is not self.account.adapter or self._post(row["id"]) != row or not self._valid_sources(row):
                raise ValueError("账号、动态或公开来源已变化")
            caption = self._edit_caption(row, result["caption"])
            if "mentions" in result:
                mentions, pending = await bind_mentions(adapter, caption, result["mentions"], original.get("mentions", []))
                if pending:
                    raise ValueError("请在编辑要求中提供要 @ 的 B 站 UID 和当前昵称")
            else:
                mentions = retained_mentions(caption, original.get("mentions", []))
        check_story_generation(self.store, row["sources"])
        if adapter is not self.account.adapter or self._post(row["id"]) != row:
            raise ValueError("核对提及期间账号或动态已变化")
        self.store.execute(
            "INSERT INTO dynamic_edits(request_id,post_id,account_id,character_id,platform_id,original,caption,outgoing,status,mentions)"
            " VALUES(?,?,?,?,?,?,?,?,?,?)",
            (request_id, row["id"], account, character["id"], identifier, _json(original),
             caption, self._outgoing_text(row, caption), "draft", _json(mentions)),
        )
        return self.dynamic_edit(request_id, account, character["id"])

    async def create_manual_dynamic_edit(
        self,
        post_id: int,
        caption: str,
        *,
        include_source_links: bool | None = None,
        include_comment_card: bool = False,
        request_id: str | None = None,
        replacement_image: dict | None = None,
    ):
        adapter = self.account.adapter
        account = str(await self.account.account_id())
        character = self._character()
        row = self._post(post_id)
        if row["status"] != "published" or not (row.get("receipt") or {}).get("dynamic_id"):
            raise ValueError("只有已发布成功的动态才能原地编辑")
        if row.get("account_id") and row["account_id"] != account:
            raise ValueError("该动态属于其他账号，请先切换账号")
        if (row["character_id"], row["character_version"]) != (character["id"], character["version"]):
            raise ValueError("角色或版本已切换，无法直接原地编辑")
        if not self._valid_sources(row):
            raise ValueError("原动态的公开来源已变化")
        if include_comment_card:
            card = row.get("comment_card") or row.get("source_comment_card") or self._comment_card(
                row["sources"], json.loads(row.get("generation_identity") or "null")
            )
            if not card:
                raise ValueError("这条动态没有关联的原评论卡片")
        identifier = str(row["receipt"]["dynamic_id"])
        req_id = request_id or str(uuid4())
        original = await read_dynamic_caption(adapter, identifier, account)
        if replacement_image is not None:
            if (caption != row["content"] or include_source_links is not None or include_comment_card
                    or len(original["pictures"]) != 1 or original["text"] != self._outgoing_text(row, row["content"])):
                raise ValueError("换图只修改单图动态的配图，正文和链接保持原样")
            self.replacement_image(row, replacement_image)
            if adapter is not self.account.adapter or self._post(post_id) != row or self._character() != character:
                raise ValueError("原动态、账号或角色已变化")
            self.store.execute(
                "INSERT INTO dynamic_edits(request_id,post_id,account_id,character_id,platform_id,original,"
                "caption,outgoing,status,mentions,replacement_image) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (req_id, row["id"], account, character["id"], identifier, _json(original), row["content"],
                 original["text"], "draft", _json(original.get("mentions", [])), _json(replacement_image)),
            )
            return self.dynamic_edit(req_id, account, character["id"])
        link_ids = None
        if include_source_links is True:
            existing_links = (row.get("presentation") or {}).get("link_source_ids")
            link_ids = list(existing_links) if existing_links else default_link_source_ids(row["sources"])
        elif include_source_links is False:
            link_ids = []
        cleaned = self._edit_caption(row, caption, link_source_ids=link_ids)
        if leak := detect_reasoning_leak(cleaned):
            raise ValueError(leak)
        outgoing = self._outgoing_text(row, cleaned, link_source_ids=link_ids)
        mentions = retained_mentions(cleaned, original.get("mentions", []))
        self.store.execute(
            "INSERT INTO dynamic_edits(request_id,post_id,account_id,character_id,platform_id,original,caption,outgoing,status,mentions,link_source_ids,include_comment_card)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                req_id, row["id"], account, character["id"], identifier, _json(original),
                cleaned, outgoing, "draft", _json(mentions),
                _json(link_ids) if link_ids is not None else None,
                int(include_comment_card),
            ),
        )
        return self.dynamic_edit(req_id, account, character["id"])

    def redraft_post(self, post_id: int, *, text: str | None = None, include_source_links: bool = True):
        row = self._post(post_id)
        char = self._character()
        if (row["character_id"], row["character_version"]) != (char["id"], char["version"]):
            raise ValueError("角色或版本已切换，请重新评估起草")
        active_account = self._source_account()
        target_account = row.get("account_id") or active_account or ""
        if active_account and row.get("account_id") and active_account != row["account_id"]:
            raise ValueError("请先切换到原动态所属账号")
        if row["sources"] and not self._valid_sources(row):
            raise ValueError("原动态的公开来源已变化，请重新评估起草")
        content = validate_text(text if text is not None else row["content"])
        if leak := detect_reasoning_leak(content):
            raise ValueError(leak)
        link_ids = default_link_source_ids(row["sources"]) if include_source_links else []
        prior = row.get("presentation") or {}
        has_comment_card = any(
            (s.get("type") or s.get("kind")) in {"published_reply", "public_incident", "public_comment"}
            for s in row["sources"]
        )
        data = {
            "action": "post",
            "reason": f"基于动态 #{post_id} 重新编辑草稿",
            "content": content,
            "source_ids": list(row["source_ids"]),
            "next_evaluation_seconds": self.policy()["evaluate_interval_seconds"],
            "evaluation_account_id": target_account,
            "illustration": "comment_card" if has_comment_card else "none",
            "presentation": {
                "link_source_ids": link_ids,
                **({"scene_version": prior["scene_version"]} if prior.get("scene_version") else {}),
                **retained_selection(content, prior),
                "mention_origin": prior.get("mention_origin"),
                "pending_mentions": [],
                "points": [{"summary": content[:60], "source_ids": list(row["source_ids"])}] if row["source_ids"] else [],
            },
        }
        identity = runtime_identity(self.runtime, char, target_account or None)
        saved = self._save_decision(
            char,
            True,
            data,
            row["sources"],
            generation_identity=identity,
            schedule=False,
            account_id=target_account,
            decide_image=False,
        )
        return self._post(saved["post_id"])

    async def _presentation(self, data, sources):
        result = {
            "link_source_ids": data["link_source_ids"],
            **await draft_mention_selection(self, data, sources),
            "points": data["points"],
        }
        if intent := editorial_summary(data.get("editorial_decision")):
            result["editorial_intent"] = intent
        return result

    async def _refresh_post_identity(self, post_id, automatic, epoch):
        refresh = getattr(self.runtime, "refresh_identity", None)
        if refresh is None:
            return
        row = self._post(post_id)
        if row["status"] != ("pending_review" if automatic else "approved") or row.get("attempted_at"):
            return
        policy = self.policy()
        if automatic and (
            not (policy["enabled"] and policy["auto_publish"])
            or row["manual"] or row.get("owner_reviewed")
            or self._automatic_post_id != post_id
        ):
            raise ValueError("未授权自动发布此动态")
        if not policy["credentials_configured"]:
            raise ValueError("发布动态需要先配置账号登录凭证")
        character = self.store.character(row["character_id"], row["character_version"])
        account = row.get("account_id") or getattr(self.account, "display_account_id", lambda: "")() or None
        self.operations.assert_allowed(
            automatic=automatic,
            channel="dynamics",
            account_id=account,
            character=character,
            epoch=epoch,
        )
        if not self._valid_sources(row):
            raise ValueError("人物版本或公开来源已变化，需重新评估")
        if row["sources"] and row["sources"][0].get("type") == "operations_closeout":
            return  # The frozen report does not depend on a generated identity prompt.
        identity = await refresh(character, account)
        previous = json.loads(row.get("generation_identity") or "null")
        if previous and previous.get("identity_version") == identity["identity_version"]:
            return
        if not automatic:
            self.store.execute(
                "UPDATE dynamic_posts SET status='pending_review', generation_identity=?,error=?,updated_at=? "
                "WHERE id=? AND status='approved' AND updated_at=?",
                (_json(identity), "账号身份已变化，请重新审核原稿", time.time(), post_id, row["updated_at"]),
            )
            raise ValueError("账号身份已变化，请重新审核原稿")
        original = {key: row.get(key) for key in ("status", "content", "sources", "meme_id", "account_id", "presentation")}

        def guard():
            fresh = self._post(post_id)
            check_story_generation(self.store, fresh["sources"])
            if any(fresh.get(key) != value for key, value in original.items()) or not self._valid_sources(
                fresh
            ):
                raise ValueError("身份更新期间动态正文或来源已变化")
            if (
                runtime_identity(self.runtime, character, account)["identity_version"]
                != identity["identity_version"]
            ):
                raise ValueError("生成期间账号身份再次变化")
            self.operations.assert_allowed(
                automatic=automatic,
                channel="dynamics",
                account_id=account,
                character=character,
                epoch=epoch,
            )

        messages = identity_messages(
            dynamic_decision_messages(
                character,
                self._recent_public_posts(character),
                row["sources"],
                current_time=datetime.now().astimezone().isoformat(),
            ),
            identity,
        )
        maximum = self.settings.data["omni"].get("operations_max_tokens", 8192)

        async def invoke(packet):
            return await budgeted_json(
                self.runtime.operation_llm, packet, self.decision_schema(row["sources"]), max_tokens=maximum
            )

        async with self.runtime.offline_generation("background"):
            guard()
            data, audit = await generate_with_recovery(
                self.runtime,
                channel="generation.dynamics",
                identity=f"identity-refresh:{post_id}:{identity['identity_version']}",
                binding={
                    "task": "generation",
                    "post_id": post_id,
                    "character": {key: character[key] for key in ("id", "version")},
                    "source_sha256": content_hash(row["sources"]),
                    "self_identity": identity,
                },
                character=character,
                messages=messages,
                generate=invoke,
                validate=lambda value: self._parse(value, row["sources"]),
                max_tokens=maximum,
                guard=guard,
                diagnose=lambda value: (
                    unbound_source_review(value["content"], row["sources"], value["source_ids"])
                    or ("正文包含大量重复内容，保留原文待审"
                        if operation_output_diagnostics(value["content"])["needs_review"] else None)
                ) if value["action"] == "post" else None,
                context_data={"public_sources": row["sources"], "reason": "当前账号身份资料已更新"},
            )
            guard()
            if data["action"] != "post":
                self._status(post_id, "rejected", data["reason"])
                raise ValueError("身份更新后模型决定暂不发布：" + data["reason"])
            selected = [source for source in row["sources"] if source["id"] in data["source_ids"]]
            if data.get("invitations") and data["invitations"] != (row.get("presentation") or {}).get("invitations"):
                self._status(post_id, "pending_review", "身份更新后的正文需要重新确认邀请")
                raise ValueError("请重新确认动态的邀请对象")
            if row.get("presentation") is not None:
                try:
                    mentions = rebase_mentions(data["content"], row["mentions"])
                    presentation = row["presentation"] | {"mentions": mentions}
                    validate_dynamic_mentions(
                        self, row | {"content": data["content"], "sources": selected, "presentation": presentation},
                    )
                except ValueError:
                    self._status(post_id, "pending_review", "身份更新后的正文需要重新确认提及")
                    raise
                if data["points"]:
                    presentation["points"] = data["points"]
                if presentation.get("link_source_ids") is not None:
                    presentation["link_source_ids"] = [item for item in presentation["link_source_ids"]
                                                       if item in data["source_ids"]]
                # An approved target can only change through the draft editor.
                if data["mentions"] and data["mentions"] != [
                    {"label": "@" + item["name"], "account": item["uid"]} for item in mentions
                ]:
                    self._status(post_id, "pending_review", "身份更新后的正文需要重新确认提及")
                    raise ValueError("请重新确认动态的提及对象")
            else:
                presentation = None
            self.store.execute(
                "UPDATE dynamic_posts SET content=?,content_hash=?,reason=?,sources=?,source_ids=?,"
                "generation_identity=?,comment_card_snapshot=?,presentation=?,updated_at=?,error=NULL WHERE id=?",
                (
                    data["content"],
                    _content_hash(data["content"]),
                    data["reason"],
                    _json(selected),
                    _json(data["source_ids"]),
                    _json(identity),
                    _json(self._comment_card(selected, identity) if row["comment_card"] or row.get("source_comment_card") else None),
                    _json(presentation) if presentation is not None else None,
                    time.time(),
                    post_id,
                ),
            )
            self.store.execute(
                "UPDATE dynamic_decisions SET content=?,reason=?,sources=?,source_ids=? WHERE id=?",
                (
                    data["content"],
                    data["reason"],
                    _json(selected),
                    _json(data["source_ids"]),
                    row["decision_id"],
                ),
            )
            if audit:
                self.store.execute("UPDATE dynamic_decisions SET generation_continuation_id=? WHERE id=?",
                                   (audit["id"], row["decision_id"]))
                if audit["state"] == "awaiting_review":
                    review = unbound_source_review(data["content"], row["sources"], data["source_ids"])
                    self._status(post_id, "pending_review", review or "正文诊断尚待审核")

    def _apply_revision(self, post_id, prepared, text):
        prepared.guard()
        text = validate_text(text)
        row = self._post(post_id)
        presentation = row.get("presentation")
        if presentation is not None:
            presentation = presentation | retained_selection(text, presentation) | {"points": []}
        self.store.execute(
            "UPDATE dynamic_posts SET content=?,content_hash=?,presentation=?,status='pending_review',error=NULL,updated_at=? WHERE id=?",
            (text, _content_hash(text), _json(presentation) if presentation is not None else None, time.time(), post_id),
        )

    async def resume_continuation(self, post_id, continuation_id):
        if str(post_id).startswith("generation:"):
            identity = str(post_id).split(":", 1)[1]
            decision = self.store.one("SELECT * FROM dynamic_decisions WHERE id=?", (identity,))
            if not decision or decision.get("generation_continuation_id") != continuation_id:
                raise ValueError("生成恢复任务与运营决定不匹配")
            row = self.runtime.continuations.get(continuation_id)
            binding = row["binding"]
            if row["channel"] != "generation.dynamics" or not {"evaluation_id", "context", "packet"} <= binding.keys():
                raise ValueError("此旧动态评估缺少可核对的原始取材，请重新评估")
            result = await self.evaluate(
                manual=binding["manual"], topic=binding["topic"],
                _resume={"id": continuation_id, "binding": binding, "decision_id": int(identity)},
            )
            return {
                "status": result["status"],
                "decision": result,
                "continuation": result.get("continuation"),
            }
        return await FeedbackPublication(self.runtime, self.store, self.operations).resume(
            "dynamics",
            post_id,
            continuation_id,
            prepare=lambda: self._publication_context(post_id, False, None),
            apply_revision=lambda prepared, text: self._apply_revision(post_id, prepared, text),
            reconcile=lambda token, prepared: self._reconcile(post_id),
        )
