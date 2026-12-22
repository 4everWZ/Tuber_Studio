"""Shared intent persistence, authorization, review, publishing, and read-only reconciliation."""

import asyncio
import json
import math
import time

from ...core.errors import PlatformRejected, UnknownPublication
from ...core.identity import runtime_identity
from ...core.models import content_hash
from ...core.store import dump
from ...core.text import comment_body_issue, validate_comment_body, validate_operation_text
from ...infra.inference.providers import public_error
from ...infra.platforms.bilibili.client import PublishUncertain
from ...persona.interaction import Interaction
from . import send_rejections
from . import sends as _sends
from .comment_topics import verify_topic_copy
from .context import read_round
from .control import canonical_intent
from .delegation import SingleUseGrant, install_delegations
from .draft_governance import protect_draft
from .feedback import FeedbackPublication, PublicationContext
from .intent_creation import _COMMENT_KINDS, IntentCreationMixin
from .owner_mentions import owner_mention_allowed
from .public_expression import reserve_expression
from .quotas import send_coin_with_quota
from .sends import current_send

_ENGAGEMENT_CHANNELS = {
    "video_like": "video_likes",
    "video_fav": "video_favorites",
    "video_coin": "video_coins",
    "comment_like": "comment_likes",
    "comment_dislike": "comment_dislikes",
    "dynamic_like": "dynamic_likes",
}
_ENGAGEMENT_KINDS = _ENGAGEMENT_CHANNELS.keys()


class IntentPublisher(IntentCreationMixin):
    """Shared publication store and read-only reconciler across Discovery and Inbox pipelines."""

    visibility_recheck_delay: float = 12.0

    def __init__(self, browsing, *, channels=None):
        self.browsing = browsing
        self.channels = channels if channels is not None else getattr(browsing, "publication_channels", None) or {}
        self._visibility_tasks: dict[str, asyncio.Task] = {}
        install_delegations(browsing.store.db)
        browsing.store.execute("""CREATE TABLE IF NOT EXISTS browsing_reply_coverage(
            account_id TEXT,character_id TEXT,source_key TEXT,intent_id TEXT NOT NULL REFERENCES browsing_intents(id) ON DELETE CASCADE,
            PRIMARY KEY(account_id,character_id,source_key))""")

    def _channel(self, name):
        fn = self.channels.get(name)
        if fn is None:
            raise RuntimeError(f"IntentPublisher missing channel collaborator: {name}")
        return fn

    def source_intent(self, row, key):
        scope = (row["account_id"], row["character_id"], key)
        store = self.browsing.store
        return store.one(
            "SELECT id,status FROM browsing_intents WHERE account_id=? AND character_id=? AND source_key=? "
            "UNION ALL SELECT i.id,i.status FROM browsing_reply_coverage c JOIN browsing_intents i ON i.id=c.intent_id "
            "WHERE c.account_id=? AND c.character_id=? AND c.source_key=? "
            "AND i.status IN ('pending_review','approved','publishing','publish_uncertain','published') LIMIT 1",
            (*scope, *scope),
        )

    @staticmethod
    def _comment_like_key(target):
        resource_type = target.get("resource_type") or ("video" if target.get("bvid") else "dynamic")
        return canonical_intent("bilibili", f"{resource_type}:{target['oid']}", target["parent"], "comment_like")

    @staticmethod
    def _comment_dislike_key(target):
        resource_type = target.get("resource_type") or ("video" if target.get("bvid") else "dynamic")
        return canonical_intent("bilibili", f"{resource_type}:{target['oid']}", target["parent"], "comment_dislike")

    def comment_like_intent(self, row, target):
        return self.browsing.repo.decode(
            self.browsing.store.one(
                "SELECT * FROM browsing_intents WHERE account_id=? AND source_key=? AND kind='comment_like' "
                "AND (status NOT IN ('pending_review','approved','rejected') OR character_id=?) "
                "ORDER BY created_at LIMIT 1",
                (row["account_id"], self._comment_like_key(target), row["character_id"]),
            )
        )

    def comment_dislike_intent(self, row, target):
        return self.browsing.repo.decode(
            self.browsing.store.one(
                "SELECT * FROM browsing_intents WHERE account_id=? AND source_key=? AND kind='comment_dislike' "
                "AND (status NOT IN ('pending_review','approved','rejected') OR character_id=?) "
                "ORDER BY created_at LIMIT 1",
                (row["account_id"], self._comment_dislike_key(target), row["character_id"]),
            )
        )

    @staticmethod
    def _dynamic_like_key(identifier):
        return canonical_intent("bilibili", "dynamic:" + identifier, "like", "dynamic_like")

    def dynamic_like_intent(self, row, identifier):
        return self.browsing.store.one(
            "SELECT id FROM browsing_intents WHERE account_id=? AND source_key=? AND status<>'archived' LIMIT 1",
            (row["account_id"], self._dynamic_like_key(identifier)),
        )

    def _reserve_daily_reply(self, token, row):
        bvid = row["target"].get("bvid")
        if row["kind"] not in {"top_level", "reply_public"} or not bvid:
            return
        policy = self.browsing.policy()
        self.browsing.runtime.browsing_quotas.reserve_reply(
            token,
            row["account_id"],
            row["character_id"],
            bvid,
            row["source_key"],
            policy["max_replies_per_video"],
            policy["business_timezone"],
        )

    def has_intent(self, comment, character):
        key = canonical_intent(comment["platform"], comment["video_id"], comment["comment_id"], character["id"])
        account = self.browsing.account or self.browsing.operations.policy()["account_id"]
        return bool(self.source_intent({"account_id": account, "character_id": character["id"]}, key))

    def has_manual_draft(self, row, resource, comment_id):
        return bool(
            self.browsing.store.one(
                "SELECT d.id FROM drafts d JOIN comments c ON c.id=d.comment_id "
                "WHERE c.platform='bilibili' AND c.video_id=? AND c.comment_id=? "
                "AND d.account_id=? AND d.character_id=?",
                (resource, str(comment_id), row["account_id"], row["character_id"]),
            )
        )

    def review(self, identity, action, text=None, **options):
        text_only_image = self._channel("TEXT_ONLY_IMAGE")
        checked_image = self._channel("checked_image")

        def check_attachment(ref):
            scoped = row | {"target": target}
            require_comment_attachment("browsing", scoped, ref)
            image = checked_image(
                self.browsing.comments.memes, ref, row["character_id"],
                runtime=self.browsing.runtime, scope=image_scope("browsing", scoped),
            )
            allowed, reason = self._channel("comment_attachment_allowed")(
                self.browsing.store, row["account_id"], image, runtime=self.browsing.runtime,
            )
            if not allowed:
                raise ValueError(reason)

        decision = self._channel("decision")
        image_choice = self._channel("image_choice")
        image_scope = self._channel("image_scope")
        rebind_image = self._channel("rebind_image")
        require_comment_attachment = self._channel("require_comment_attachment")
        rebase_mentions = self._channel("rebase_mentions")

        row = self.browsing.store.one("SELECT * FROM browsing_intents WHERE id=?", (identity,))
        if (
            not row
            or row["status"] not in {"pending_review", "approved"}
            or not isinstance(action, str)
            or action not in {"approve", "reject", "edit", "save", "reselect_image"}
        ):
            raise ValueError("当前候选不能审核")
        if text is not None and not isinstance(text, str):
            raise ValueError("正文须为字符串")
        supplied_text = text is not None
        text = row["text"] if text is None else text
        if row["kind"] in {"comment_like", "comment_dislike", "dynamic_like"}:
            text = ""
        elif action != "reject" or supplied_text:
            text = validate_operation_text(text)
        elif not isinstance(text, str):
            text = ""
        issue = None
        if row["kind"] in _COMMENT_KINDS:
            recipient_name = json.loads(row["target"]).get("recipient_name") or ""
            issue = comment_body_issue(text, recipient_name=recipient_name)
            if issue and action == "approve":
                raise ValueError(issue)
        target = json.loads(row["target"])
        selection = options.pop("mention_selection", None)
        if selection is not None:
            if action != "edit" or row["kind"] not in _COMMENT_KINDS:
                raise ValueError("保存提及后需重新审核")
            target.update(selection)
        elif text != row["text"] and target.get("mentions") and action != "reject":
            target["mentions"] = rebase_mentions(text, target["mentions"])
        if action == "approve" and target.get("pending_mentions"):
            raise ValueError("请先选择这条评论要 @ 的账号")
        expected = options.pop("updated_at", None)
        if "expected_image" in options and options.pop("expected_image") != decision(
            self.browsing.runtime, "browsing", row | {"target": target}, target.get("image_ref")
        ):
            raise ValueError("配图已变化，请核对当前候选")
        if expected is not None and expected != row["updated_at"]:
            raise ValueError("候选版本已变化，请刷新")
        scoped = row | {"target": target}
        raw = target.get("image_ref")
        if action == "reselect_image":
            if (
                options
                or text != row["text"]
                or row["account_id"] != self.browsing.bilibili_account.display_account_id()
            ):
                raise ValueError("请切换到草稿所属账号，并先保存正文")
            require_comment_attachment("browsing", scoped, raw)
            target["image_ref"] = rebind_image(self.browsing.runtime, "browsing", scoped, text, retry=True)
            action = "edit"
            row = row | {"status": "pending_review"}
        elif raw and "job_id" in raw and text != row["text"] and not options:
            if action == "approve":
                raise ValueError("正文已修改，请先保存并查看新稿的配图决定")
            if action in {"edit", "save"}:
                target["image_ref"] = rebind_image(self.browsing.runtime, "browsing", scoped, text)
        if action == "approve" and target.get("image_ref"):
            ref = decision(self.browsing.runtime, "browsing", row | {"target": target}, target["image_ref"])
            if ref:
                if "job_id" in ref:
                    raise ValueError("配图待决定，请重新选图或使用纯文字")
                check_attachment(ref)
                if not raw or "job_id" not in raw:
                    target["image_ref"] = ref
            else:
                if image_choice(self.browsing.runtime, "browsing", scoped, raw, ref) != "text_only":
                    target.pop("image_ref")
        if options:
            if action != "edit" or set(options) != {"image_ref"} or row["kind"] not in _COMMENT_KINDS:
                raise ValueError("配图变更须保存为待审的评论")
            if options["image_ref"] is None:
                if raw:
                    target["image_ref"] = text_only_image
                else:
                    target.pop("image_ref", None)
            else:
                check_attachment(options["image_ref"])
                target["image_ref"] = options["image_ref"]
        new_status = (
            ("pending_review" if issue or options or selection is not None or text != row["text"] else row["status"])
            if action in {"edit", "save"}
            else ("approved" if action == "approve" else "rejected")
        )
        with self.browsing.store.db:
            if self.browsing.store.db.execute(
                "UPDATE browsing_intents SET status=?,text=?,target=?,auto_authorized=0,error=?,updated_at=? WHERE id=? AND status=? AND updated_at IS ?",
                (new_status, text, dump(target), issue if row["kind"] in _COMMENT_KINDS else row["error"],
                 max(time.time(), math.nextafter(row["updated_at"], math.inf)), identity, row["status"], row["updated_at"]),
            ).rowcount != 1:
                raise ValueError("草稿版本已变化，请刷新")
            if row["kind"] in _COMMENT_KINDS:
                protect_draft(self.browsing.store.db, "browsing", identity)
        self.browsing.sends.withdraw("browsing", identity)
        return self.browsing.repo.decode(
            self.browsing.store.one("SELECT * FROM browsing_intents WHERE id=?", (identity,))
        )

    def _publication_binding(self, row, character, metadata):
        raise NotImplementedError

    def _has_legacy_binding(self, intent):
        return None

    @staticmethod
    def _action_allowed(kind, config):
        if kind == "private_handoff":
            return config.get("comment_handoff_enabled", False)
        keys = {
            "top_level": ("top_level_enabled", "top_level_auto_publish"),
            "reply_public": ("reply_enabled", "reply_auto_publish"),
            "comment_like": ("comment_like_enabled", "comment_like_auto_publish"),
            "comment_dislike": ("comment_dislike_enabled", "comment_dislike_auto_publish"),
            "dynamic_like": ("dynamic_like_enabled", "dynamic_like_auto_publish"),
            "video_like": ("video_like_enabled", "video_like_auto_publish"),
            "video_fav": ("video_fav_enabled", "video_fav_auto_publish"),
            "video_coin": ("video_coin_enabled", "video_coin_auto_publish"),
        }.get(kind)
        return bool(keys and all(config.get(key, False) for key in keys))

    def automatic_allowed(self, row, config):
        if "owner_mention_reply" in row["target"]:
            return owner_mention_allowed(row, config, self.browsing.runtime.character)
        return self._action_allowed(row["kind"], config)

    def _intent_materials(self, row):
        return [self.browsing.evidence.load(key, allow_expired=True) for key in row["material_keys"]]

    async def _publication_context(self, identity, automatic):
        comment_payload = self._channel("comment_payload")
        model_comment_materials = self._channel("model_comment_materials")
        revision_payload = self._channel("revision_payload")

        await self._refresh_intent_identity(identity, automatic)
        row = self.browsing.repo.decode(
            self.browsing.store.one("SELECT * FROM browsing_intents WHERE id=?", (identity,))
        )
        if not row:
            raise ValueError("候选不存在")
        account = await self.browsing._current_account(row["account_id"])
        character = self.browsing.store.character(row["character_id"], row["character_version"])
        materials = self._intent_materials(row)
        metadata = [item["metadata"] for item in materials]
        binding = self._publication_binding(row, character, metadata)
        signature = self.browsing.credential_signature()

        def guard():
            fresh = self.browsing.repo.decode(
                self.browsing.store.one("SELECT * FROM browsing_intents WHERE id=?", (identity,))
            )
            if self.browsing.closed:
                raise asyncio.CancelledError
            if (
                not fresh
                or any(
                    fresh.get(key) != row.get(key)
                    for key in (
                        "status",
                        "text",
                        "source_key",
                        "account_id",
                        "character_id",
                        "character_version",
                        "target",
                        "input_version",
                    )
                )
                or signature != self.browsing.credential_signature()
            ):
                raise ValueError("恢复期间候选、账号或原始互动已变化")
            current = self._intent_materials(fresh)
            if self._publication_binding(fresh, character, [item["metadata"] for item in current]) != binding:
                raise ValueError("恢复期间原始视频或互动已变化")
            policy = self.browsing.effective()
            if automatic and not (self.automatic_allowed(fresh, policy) and fresh["auto_authorized"]):
                raise ValueError("自动回应授权已停止")
            self.browsing.operations.assert_allowed(
                automatic=automatic,
                channel="comments",
                account_id=account,
                character=character,
                epoch=row["epoch"] if automatic else None,
                recipient=row["target"].get("recipient"),
            )

        segments = [segment for material in materials for segment in self.browsing._segments(material)]
        selected = set(row["evidence"])
        used = [segment for segment in segments if segment["id"] in selected]
        context = {
            "target_source": row["target"].get("source_text"),
            "metadata": metadata,
            "evidence": used,
            "coverage": [item["coverage"] for item in materials],
        }
        if comment_materials := row["target"].get("comment_materials"):
            context["comment_materials"] = model_comment_materials(comment_materials)
        parent = self.browsing.repo.round(read_round.get() or row["round_id"])
        active = parent and parent["status"] in {"queued", "running"}
        return PublicationContext(
            binding,
            row["text"],
            character,
            context,
            guard,
            parent_round_id=parent["id"] if active else None,
            deadline=parent["deadline"] if active else None,
            max_tokens=parent["config"]["decision_max_tokens"]
            if active
            else self.browsing.policy()["decision_max_tokens"],
            payload=comment_payload(row, self.browsing.runtime, "browsing"),
            encode_revision=lambda value: revision_payload(comment_payload(row, self.browsing.runtime, "browsing"), value),
            on_defer=lambda prepared, state: self._defer_revision(identity, prepared, state),
            manual_approved=row["status"] == "approved",
        )

    async def _refresh_intent_identity(self, identity, automatic):
        return None

    def _apply_revision(self, identity, prepared, text):
        rebase_mentions = self._channel("rebase_mentions")
        prepared.guard()
        text = validate_operation_text(text)
        target = json.loads(
            self.browsing.store.one("SELECT target FROM browsing_intents WHERE id=?", (identity,))["target"]
        )
        if target.get("mentions"):
            target["mentions"] = rebase_mentions(text, target["mentions"])
        self.browsing.store.execute(
            "UPDATE browsing_intents SET status=?,text=?,target=?,error=NULL,updated_at=? WHERE id=?",
            ("pending_review", text, dump(target), time.time(), identity),
        )

    def _defer_revision(self, identity, prepared, state):
        prepared.guard()
        status = "rejected" if state == "abandoned" else "pending_review"
        self.browsing.store.execute(
            "UPDATE browsing_intents SET status=?,updated_at=? WHERE id=?",
            (status, time.time(), identity),
        )

    async def resume_continuation(self, identity, continuation_id):
        if identity.startswith("generation:"):
            if self.browsing.active:
                raise ValueError("浏览轮正在执行，结束后可继续生成检查点")
            local_id = identity.removeprefix("generation:")
            event = local_id.startswith("event:")
            if event:
                source = self.browsing.store.one(
                    "SELECT * FROM browsing_events WHERE id=?", (local_id.removeprefix("event:"),)
                )
                saved = json.loads(source["error"] or "{}") if source else {}
            else:
                source = self.browsing.store.one(
                    "SELECT t.*,r.account_id FROM browsing_tasks t JOIN browsing_rounds r ON r.id=t.round_id WHERE t.id=?",
                    (local_id,),
                )
                saved = json.loads(source["payload"]) if source else {}
            continuation = self.browsing.runtime.continuations.get(continuation_id)
            await self.browsing._current_account()
            character = self.browsing.runtime.character
            if (
                not source
                or saved.get("generation_continuation_id") != continuation_id
                or str(source["account_id"]) != str(self.browsing.account)
                or continuation["binding"]["character"] != {"id": character["id"], "version": character["version"]}
                or not continuation["can_resume"]
            ):
                raise ValueError("生成检查点的账号、角色、原始任务或状态已变化")
            if event:
                policy = self.browsing.configured()
                if (
                    not (policy["reply_enabled"] or policy["comment_like_enabled"])
                    or source["kind"] == "mention"
                    and not policy["mention_reply_enabled"]
                ):
                    raise ValueError("通知回应尚未启用")
                if continuation["binding"].get("model") in (None, self.browsing.model_signature()):
                    self.browsing.runtime.continuations.resume(continuation_id, binding=continuation["binding"])
                self.browsing.store.execute(
                    "UPDATE browsing_events SET status='received' WHERE id=? AND status IN ('checkpoint','invalid')",
                    (source["id"],),
                )
                return await self.browsing.run(preview=True, notifications_only=True)
            self.browsing.runtime.continuations.resume(continuation_id, binding=continuation["binding"])
            return await self.browsing.reread(local_id)
        return await FeedbackPublication(
            self.browsing.runtime, self.browsing.store, self.browsing.operations
        ).resume(
            "browsing",
            identity,
            continuation_id,
            prepare=lambda: self._publication_context(identity, False),
            apply_revision=lambda prepared, text: self._apply_revision(identity, prepared, text),
            reconcile=lambda token, prepared: self._reconcile(identity),
        )

    async def _reconcile(self, identity):
        raise NotImplementedError

    async def publish(self, identity, *, automatic=False, grant: SingleUseGrant | None = None):
        comment_payload = self._channel("comment_payload")
        require_comment_attachment = self._channel("require_comment_attachment")
        row_ref = self._channel("row_ref")
        wait_decision = self._channel("wait_decision")

        row = self.browsing.repo.decode(
            self.browsing.store.one("SELECT * FROM browsing_intents WHERE id=?", (identity,))
        )
        if grant is not None:
            if automatic or not row or row["kind"] not in _COMMENT_KINDS:
                raise ValueError("单次委派只能用于指定评论")
            grant.verify(self.browsing, row)
        if row and row["status"] in {"pending_review", "approved"}:
            require_comment_attachment("browsing", row, row_ref(row))
        if automatic and row:
            await wait_decision(
                self.browsing.runtime,
                "browsing",
                row,
                lambda: self.browsing.operations.policy()["enabled"]
                and self.browsing.operations.policy()["epoch"] == row["epoch"],
            )
        manual_comment = row and row["kind"] in _COMMENT_KINDS and not automatic
        retried_ticket = None
        retried_binding = None
        retried_hash = None
        while True:
            try:
                if row and row["kind"] == "comment_like":
                    return await self._publish_once(identity, automatic=automatic)
                if retried_ticket is not None:
                    return await self._publish_once(
                        identity,
                        automatic=automatic,
                        revision_ticket=retried_ticket,
                        binding=retried_binding,
                        body_hash=retried_hash,
                    )
                return await FeedbackPublication(
                    self.browsing.runtime, self.browsing.store, self.browsing.operations
                ).submit(
                    "browsing",
                    identity,
                    prepare=lambda: self._publication_context(identity, automatic),
                    send=lambda ticket, binding, body_hash: self._publish_once(
                        identity,
                        grant=grant,
                        automatic=automatic,
                        revision_ticket=ticket,
                        binding=binding,
                        body_hash=content_hash(comment_payload(row, self.browsing.runtime, "browsing"))
                        if manual_comment
                        else body_hash,
                    ),
                    apply_revision=lambda prepared, text: self._apply_revision(identity, prepared, text),
                    automatic=automatic,
                    epoch=row["epoch"] if row and automatic else None,
                    reconcile=lambda token, prepared: self._reconcile(identity),
                    revise_on_rejection=not manual_comment,
                )
            except PlatformRejected as error:
                if automatic and retried_ticket is None and getattr(error, "_retry_text_only", False):
                    row = self.browsing.repo.decode(
                        self.browsing.store.one("SELECT * FROM browsing_intents WHERE id=?", (identity,))
                    )
                    new_payload = comment_payload(row, self.browsing.runtime, "browsing")
                    retried_hash = content_hash(new_payload)
                    retried_binding = error._failed_binding
                    retried_ticket = self.browsing.operations.issue_revision_ticket(
                        error.write_token,
                        binding=retried_binding,
                        content_hash=retried_hash,
                        automatic=True,
                        epoch=row["epoch"],
                    )
                    continue
                raise
            except UnknownPublication:
                if not automatic:
                    raise
                return {"status": "publish_uncertain", "id": identity}

    async def _verify_reply_source(self, target, account):
        raise NotImplementedError

    async def _verify_dynamic_like(self, target):
        raise NotImplementedError

    async def _verify_top_level_target(self, row, materials, *, job=None):
        return None

    async def _verify_intent_source(self, row, account, materials, *, job=None):
        return None

    @staticmethod
    def _liked_target(thread, target):
        raise NotImplementedError

    @staticmethod
    def _like_observation(target):
        raise NotImplementedError

    async def _publish_once(
        self, identity, *, automatic=False, revision_ticket=None, binding=None, body_hash=None, grant=None
    ):
        comment_image = self._channel("comment_image")
        comment_payload = self._channel("comment_payload")
        decision = self._channel("decision")
        image_scope = self._channel("image_scope")
        record_upload = self._channel("record_upload")
        require_comment_attachment = self._channel("require_comment_attachment")
        row_ref = self._channel("row_ref")

        await self._refresh_intent_identity(identity, automatic)
        async with self.browsing.bilibili_account.credential_lock:
            row = self.browsing.repo.decode(
                self.browsing.store.one("SELECT * FROM browsing_intents WHERE id=?", (identity,))
            )
            required = "pending_review" if automatic or grant is not None else "approved"
            if not row or row["status"] != required:
                raise ValueError("候选未获授权或已提交")
            if grant is not None:
                grant.verify(self.browsing, row)
            if automatic and not row["auto_authorized"]:
                raise ValueError("该候选不能自动发送")
            is_like = row["kind"] == "comment_like"
            is_dislike = row["kind"] == "comment_dislike"
            is_dynamic_like = row["kind"] == "dynamic_like"
            channel = _ENGAGEMENT_CHANNELS.get(row["kind"], "comments")
            def check_like(*, for_write=False):
                if (is_like or is_dislike or is_dynamic_like) and row["text"].strip():
                    raise ValueError("单赞或单踩不得携带正文")
                if is_like and not self.browsing.effective().get("comment_like_enabled"):
                    raise ValueError("评论点赞授权已关闭")
                if is_dislike and not self.browsing.effective().get("comment_dislike_enabled"):
                    raise ValueError("评论点踩授权已关闭")
                if is_dynamic_like and not self.browsing.effective().get("dynamic_like_enabled"):
                    raise ValueError("动态点赞授权已关闭")
                if (is_like or is_dynamic_like) and not self._channel("like_permitted")(
                    self.browsing.runtime, row["account_id"], dynamic=is_dynamic_like,
                ):
                    raise ValueError("当前账号或位置未开放点赞")
                if is_dislike:
                    dislike_check = self.channels.get("dislike_permitted")
                    if not (dislike_check and dislike_check(
                        self.browsing.runtime, row["account_id"], adapter=self.browsing.adapter,
                    )):
                        raise ValueError("当前账号或平台未核实评论点踩能力与回执，已禁用点踩")
                if for_write and automatic and (is_like or is_dynamic_like):
                    from ...persona.interaction import public_appreciation

                    if not public_appreciation(row["target"].get("like_basis"), row["target"].get("source_text") or ""):
                        raise ValueError("点赞缺少独立、可定位的认可依据，保留候选待审核")
                if for_write and automatic and is_dislike:
                    from ...persona.interaction import public_disapproval

                    if not public_disapproval(row["target"].get("dislike_basis"), row["target"].get("source_text") or ""):
                        raise ValueError("点踩缺少独立、可定位的反对依据，保留候选待审核")

            check_like()
            if row["kind"] in _COMMENT_KINDS:
                validate_comment_body(row["text"], recipient_name=row["target"].get("recipient_name") or "")
            character = self.browsing.store.character(row["character_id"], row["character_version"])
            account = await self.browsing._current_account(row["account_id"])
            signature = self.browsing.credential_signature()
            if account != row["account_id"]:
                raise ValueError("候选来源账号已变化")
            try:
                keys = await self.browsing._refresh_material_keys(
                    row["material_keys"],
                    json.loads(row["input_version"]),
                    allow_expired=not automatic and row["kind"] in _COMMENT_KINDS,
                )
                if keys != row["material_keys"]:
                    row["material_keys"] = keys
                    self.browsing.store.execute(
                        "UPDATE browsing_intents SET material_keys=? WHERE id=?", (dump(keys), identity)
                    )
                materials = self._intent_materials(row)
                if short_circuit := await self._verify_intent_source(row, account, materials, job=current_send.get()):
                    return short_circuit
                check_like(for_write=True)
            except Exception as error:
                if send_rejections.is_unavailable_read_error(error):
                    send_rejections.mark_intent_source_unavailable(self.browsing.store, identity, public_error(error))
                raise
            actual_binding = self._publication_binding(row, character, [item["metadata"] for item in materials])
            require_comment_attachment("browsing", row, row_ref(row))
            payload = comment_payload(row, self.browsing.runtime, "browsing")
            if row["target"].get("pending_mentions"):
                raise ValueError("请先选择这条评论要 @ 的账号")
            if row["kind"] in _COMMENT_KINDS:
                await self._channel("verify_owner_share")(self.browsing, row, character, automatic=automatic)
            image = (
                comment_image(
                    self.browsing.comments.memes,
                    payload,
                    character,
                    runtime=self.browsing.runtime,
                    scope=image_scope("browsing", row),
                )
                if payload.get("asset_sha256")
                else None
            )
            if image:
                allowed, att_reason = self._channel("comment_attachment_allowed")(
                    self.browsing.store, account, image, runtime=self.browsing.runtime,
                )
                if not allowed:
                    if not automatic:
                        self.browsing.store.execute(
                            "UPDATE browsing_intents SET status='pending_review',auto_authorized=0,error=?,updated_at=? WHERE id=?",
                            (att_reason, time.time(), identity),
                        )
                        raise ValueError(att_reason)
                    row = send_rejections.degrade_intent_text_only(self.browsing.store, row, reason=att_reason)
                    payload = comment_payload(row, self.browsing.runtime, "browsing")
                    image, body_hash = None, None
            if (
                binding is not None
                and binding != actual_binding
                or body_hash is not None
                and body_hash != content_hash(payload)
            ):
                raise ValueError("发送前原始绑定或正文已变化")
            token = None

            def authorize():
                check_like(for_write=True)
                if row["kind"] in _COMMENT_KINDS:
                    self._channel("validate_owner_share")(self.browsing, row, character, automatic=automatic)
                if image:
                    if upload_id is None:
                        verify_topic_copy(self.browsing, row)
                    allowed, reason = self._channel("comment_attachment_allowed")(
                        self.browsing.store, account, image, runtime=self.browsing.runtime,
                    )
                    if not allowed:
                        raise ValueError(reason)
                self.browsing.runtime.validate_memory_delivery(row["target"].get("memory_audit"))
                if token is not None:
                    raise ValueError("同一意图不能二次进入提交边界")
                if signature != self.browsing.credential_signature() or self.browsing.closed:
                    raise ValueError("账号／服务已变化，取消提交")
                captured = row["target"].get("generation_identity")
                if (
                    automatic
                    and captured
                    and captured.get("identity_version")
                    != runtime_identity(self.browsing.runtime, character, account)["identity_version"]
                ):
                    raise ValueError("发送前身份资料已更新，保留草稿重新生成")
                fresh = self.browsing.repo.decode(
                    self.browsing.store.one("SELECT * FROM browsing_intents WHERE id=?", (identity,))
                )
                if not fresh or any(
                    fresh.get(key) != row.get(key)
                    for key in (
                        "status",
                        "text",
                        "source_key",
                        "target",
                        "account_id",
                        "character_id",
                        "character_version",
                        "input_version",
                    )
                ):
                    raise ValueError("准备期间候选或审核状态已变化，保留最新状态")
                if automatic:
                    self.browsing.sends.assert_ready("browsing", identity)
                if grant is not None:
                    grant.verify(self.browsing, fresh)
                self.browsing.sends.assert_approval("browsing", identity, fresh, payload)
                if automatic and not (fresh["auto_authorized"] and self.automatic_allowed(fresh, self.browsing.effective())):
                    raise ValueError("自动回应授权已停止")
                if is_like and not self.browsing.effective().get("comment_like_enabled"):
                    raise ValueError("评论点赞授权已关闭")
                if is_dislike and not self.browsing.effective().get("comment_dislike_enabled"):
                    raise ValueError("评论点踩授权已关闭")
                if is_dynamic_like and not self.browsing.effective().get("dynamic_like_enabled"):
                    raise ValueError("动态点赞授权已关闭")
                self.browsing.operations.assert_allowed(
                    automatic=automatic,
                    channel=channel,
                    account_id=account,
                    character=character,
                    epoch=row["epoch"] if automatic else None,
                    recipient=row["target"].get("recipient") if channel == "comments" else None,
                )
                for key in row["material_keys"]:
                    self.browsing.evidence.load(key, allow_expired=True)
                if image:
                    comment_image(
                        self.browsing.comments.memes,
                        payload,
                        character,
                        runtime=self.browsing.runtime,
                        scope=image_scope("browsing", row),
                    )
                return True

            upload_id = None

            def uploaded(picture):
                nonlocal upload_id
                if upload_id is not None or token is not None:
                    raise ValueError("评论配图仅可在提交前登记一次")
                upload_id = record_upload(self.browsing.store, "browsing", identity, ref, picture, payload=payload)

            def admit(ticket):
                if upload_id is not None:
                    self._channel("bind_comment_upload")(self.browsing.store.db, identity, upload_id, ticket)
                verify_topic_copy(self.browsing, row)
                if row["kind"] in _COMMENT_KINDS:
                    resource = self._channel("resource_key")(row["target"]) or row["target"].get("bvid")
                    reserve_expression(
                        self.browsing.store, ticket, account=account, character=character["id"],
                        resource=resource, text=row["text"],
                        decision=row["target"].get("interaction_id"), automatic=automatic,
                    )
                self._reserve_daily_reply(ticket, row)
                if grant is not None:
                    grant.consume(self.browsing, row, ticket)
                if not self.browsing.store.db.execute(
                    "UPDATE browsing_intents SET status='publishing',updated_at=? WHERE id=? AND status=?",
                    (time.time(), identity, required),
                ).rowcount:
                    raise ValueError("提交前候选状态已变化")

            def before_send():
                nonlocal token
                authorize()
                token = self.browsing.operations.reserve(
                    account,
                    character,
                    row["source_key"],
                    channel,
                    recipient=row["target"].get("recipient", "") if channel == "comments" else "",
                    automatic=automatic,
                    limits=self.browsing.comments.publication_limits() if channel == "comments" else None,
                    epoch=row["epoch"] if automatic else None,
                    binding=actual_binding,
                    content_hash=content_hash(payload),
                    revision_ticket=revision_ticket,
                    admission_hook=admit,
                )

            receipt = None
            try:
                options = {}
                if image:
                    ref = decision(self.browsing.runtime, "browsing", row, row_ref(row))
                    options.update(
                        image=image,
                        prepare_authorized=authorize,
                        on_uploaded=uploaded,
                    )
                if is_like:
                    receipt = await self.browsing.adapter.like_comment(row["target"], before_send=before_send)
                elif is_dislike:
                    receipt = await self.browsing.adapter.dislike_comment(row["target"], before_send=before_send)
                elif is_dynamic_like:
                    receipt = await self.browsing.adapter.like_dynamic(row["target"], before_send=before_send)
                elif row["kind"] == "video_like":
                    receipt = await self.browsing.adapter.like_video(row["target"], like=True, before_send=before_send)
                elif row["kind"] == "video_fav":
                    receipt = await self.browsing.adapter.favorite_video(row["target"], before_send=before_send)
                elif row["kind"] == "video_coin":
                    eff = self.browsing.effective()
                    receipt = await send_coin_with_quota(
                        self.browsing.quotas, self.browsing.adapter, row["target"],
                        token_provider=lambda: token, account_id=row["account_id"], bvid=row["target"]["bvid"],
                        multiply=int(row["target"].get("multiply") or 1), select_like=bool(row["target"].get("select_like")),
                        limit=int(eff.get("daily_coin_limit", 5)), timezone=str(eff.get("business_timezone") or "Asia/Taipei"),
                        before_send=before_send,
                    )
                elif row["target"].get("delegation_id"):
                    receipt = await self._channel("submit_delegated_comment")(
                        self.browsing, row, payload, before_send=before_send
                    )
                elif row["kind"] == "top_level":
                    receipt = await self.browsing.adapter.publish_top_level(row["target"], row["text"], before_send=before_send, **options)
                else:
                    receipt = await self.browsing.adapter.publish_resource_reply(row["target"], row["text"], before_send=before_send)
                if image and isinstance(receipt, dict):
                    receipt.update(image_ref=ref)
                if not token or not isinstance(receipt, dict) or (
                    row["kind"] not in ("video_like", "video_fav", "video_coin", "dynamic_like")
                    and (not str(receipt.get("rpid", "")).isdigit() or int(receipt["rpid"]) <= 0)
                ):
                    raise PublishUncertain("没有有效一次提交回执")
                if is_dynamic_like and not await self._verify_dynamic_like(row["target"]):
                    raise PublishUncertain("动态点赞已受理，等状态读回")
                if payload.get("mentions") or row["target"].get("delegation_id"):
                    pending = "评论已受理，提及待核对" if payload.get("mentions") else "委派评论已受理，待核对"
                    self.browsing.operations.finish(token, "uncertain", receipt=receipt)
                    self.browsing.store.execute(
                        "UPDATE browsing_intents SET status='publish_uncertain',receipt=?,error=?,updated_at=? WHERE id=?",
                        (dump(receipt), pending, time.time(), identity),
                    )
                    FeedbackPublication(
                        self.browsing.runtime, self.browsing.store, self.browsing.operations
                    ).record_unknown("browsing", identity, token, actual_binding, payload, pending)
                    if await self._reconcile(identity) is not None:
                        return self.browsing.repo.decode(
                            self.browsing.store.one("SELECT * FROM browsing_intents WHERE id=?", (identity,))
                        )
                    raise UnknownPublication(pending, token)
            except UnknownPublication:
                raise
            except BaseException as error:
                if token:
                    uncertain = isinstance(error, (PublishUncertain, asyncio.CancelledError)) or not isinstance(
                        error, ValueError
                    )
                    self.browsing.operations.finish(
                        token, "uncertain" if uncertain else "rejected", receipt=receipt, error=public_error(error)
                    )
                    if row["kind"] == "video_coin":
                        self.browsing.quotas.settle_coin(token, "uncertain" if uncertain else "rejected")
                    if uncertain:
                        FeedbackPublication(
                            self.browsing.runtime, self.browsing.store, self.browsing.operations
                        ).record_unknown(
                            "browsing", identity, token, actual_binding, payload, public_error(error)
                        )
                    if uncertain:
                        self.browsing.store.execute(
                            "UPDATE browsing_intents SET status='publish_uncertain',error=?,updated_at=? WHERE id=?",
                            (public_error(error), time.time(), identity),
                        )
                    elif isinstance(error, PlatformRejected):
                        if send_rejections.settle_browsing_rejection(
                            self.browsing, row, error, automatic=automatic, is_like=is_like, had_image=bool(image)
                        ) == "retry_text_only":
                            error._retry_text_only = True
                            error._failed_binding = actual_binding
                        error.write_token = token
                        error.body_hash = content_hash(payload)
                        error.sent_payload = payload
                    else:
                        self.browsing.store.execute(
                            "UPDATE browsing_intents SET status='rejected_by_platform',error=?,updated_at=? WHERE id=?",
                            (public_error(error), time.time(), identity),
                        )
                    if uncertain and not isinstance(error, asyncio.CancelledError):
                        raise UnknownPublication(public_error(error), token) from None
                raise
            try:
                self.browsing.store.execute(
                    "UPDATE browsing_intents SET status='published',receipt=?,updated_at=? WHERE id=?",
                    (dump(receipt), time.time(), identity),
                )
                self.browsing.operations.finish(token, "published", receipt=receipt)
                if row["kind"] == "video_coin":
                    self.browsing.quotas.settle_coin(token, "published")
            except Exception:
                self.browsing.operations.finish(token, "uncertain", receipt=receipt, error="平台成功后本地保存失败")
                FeedbackPublication(
                    self.browsing.runtime, self.browsing.store, self.browsing.operations
                ).record_unknown(
                    "browsing", identity, token, actual_binding, payload, "平台成功后本地保存失败"
                )
                self.browsing.store.execute(
                    "UPDATE browsing_intents SET status='publish_uncertain',error='本地回执待补录' WHERE id=?",
                    (identity,),
                )
                raise UnknownPublication("平台提交结果待核对", token) from None
            if turn_id := row["target"].get("interaction_id"):
                Interaction(self.browsing.store).confirm(turn_id, public_body=row["text"])
            if image:
                self._channel("record_comment_image")(self.browsing.comments, row, payload, receipt)
            if row["kind"] in _ENGAGEMENT_KINDS:
                self.browsing.store.execute("UPDATE browsing_intents SET visibility='visible',visibility_checked_at=? WHERE id=?", (time.time(), identity))
                return self.browsing.repo.decode(self.browsing.store.one("SELECT * FROM browsing_intents WHERE id=?", (identity,)))
            has_verifier = callable(getattr(self.browsing.adapter, "verify_publication", None))
            detail = dump({"stage": "scheduled", "delay_seconds": float(self.visibility_recheck_delay), "scheduled_at": time.time()}) if has_verifier else None
            self.browsing.store.execute(
                "UPDATE browsing_intents SET visibility=?,visibility_checked_at=NULL,visibility_detail=? WHERE id=?",
                ("pending_recheck" if has_verifier else "not_checked", detail, identity),
            )
        # Released credential_lock before any delayed or network visibility verification.
        if has_verifier:
            if self.visibility_recheck_delay <= 0:
                return await self.verify_intent_visibility(identity)
            self.schedule_visibility_recheck(identity, delay=self.visibility_recheck_delay)
        return self.browsing.repo.decode(self.browsing.store.one("SELECT * FROM browsing_intents WHERE id=?", (identity,)))

    def schedule_visibility_recheck(self, identity: str, *, delay: float | None = None):
        return _sends.schedule_intent_visibility_recheck(self, identity, delay=delay)

    async def verify_intent_visibility(self, identity: str):
        return await _sends.verify_intent_visibility_now(self, identity, comment_kinds=_COMMENT_KINDS)

    async def recheck_pending_visibility(self, *, limit: int = 10):
        return await _sends.recheck_pending_intent_visibility(self, limit=limit)

    def _record_account_reply(self, row, handled):
        raise NotImplementedError


BrowsingIntentStore = IntentPublisher
BrowsingPublication = IntentPublisher
