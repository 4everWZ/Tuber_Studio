"""Human review and attachment choices for unsent private replies."""

import json
import time

from ....core.text import validate_operation_text
from ...kernel.draft_governance import protect_draft
from ..attachments import (
    TEXT_ONLY_IMAGE,
    checked_image,
    image_choice,
    image_scope,
    rebind_image,
    row_ref,
)
from ..attachments import decision as image_decision
from ..attachments.usage import message_scope
from .media import check_direct_image, draft_body


class DirectMessagesReviewMixin:
    def review(self, identity, action, text=None, **options):
        row = self.store.one("SELECT * FROM dm_drafts WHERE id=?", (identity,))
        if not row or row["status"] not in {"pending_review", "approved", "rejected", "copied"}:
            raise ValueError("当前私信草稿不能编辑或审核")
        reselect = action == "reselect_image"
        if action not in {"approve", "reject", "edit", "copy", "reselect_image"}:
            raise ValueError("未知私信审核操作")
        if action != "reject" and self._check_sharing(row) and (
            reselect or options.get("meme_id") or options.get("image_ref") not in (None, TEXT_ONLY_IMAGE)
        ):
            raise ValueError("获准使用私人记忆的私信只能发送文字")
        expected = options.pop("updated_at", None)
        if "expected_image" in options and options.pop("expected_image") != image_decision(self.runtime, "messages", row, row_ref(row)):
            raise ValueError("配图已变化，请核对当前私信")
        if expected is not None and expected != row["updated_at"]:
            raise ValueError("草稿版本已变化，请刷新")
        raw = row_ref(row)
        if reselect:
            if text is not None or options or row["status"] not in {"pending_review", "approved"}:
                raise ValueError("仅待发私信可以重新选图")
            if self.display_account_id() != row["account_id"]:
                raise ValueError("请切换到草稿所属账号")
            options["image_ref"] = rebind_image(self.runtime, "messages", row, row["text"], retry=True)
            action = "edit"
        if set(options) - {"meme_id", "image_ref"} or len(options) > 1 or options and action != "edit":
            raise ValueError("更换表情需要重新编辑并审核")
        ref = (options.get("image_ref") or TEXT_ONLY_IMAGE) if "image_ref" in options else raw
        if "meme_id" in options:
            ref = None if options["meme_id"] else TEXT_ONLY_IMAGE
        if raw and "job_id" in raw and text is not None and text.strip() != row["text"] and not options:
            if action == "approve":
                raise ValueError("正文已修改，请先保存并查看新稿的配图决定")
            if action == "edit":
                ref = rebind_image(self.runtime, "messages", row, validate_operation_text(text, label="私信内容"))
        if action == "approve":
            ref = image_decision(self.runtime, "messages", row, ref)
            if ref and "job_id" in ref:
                raise ValueError("配图待决定，请重新选图或使用纯文字")
            if ref is None and image_choice(self.runtime, "messages", row, raw, ref) == "text_only":
                ref = TEXT_ONLY_IMAGE
        if ref and ref != TEXT_ONLY_IMAGE and not reselect and ("image_ref" in options or action == "approve"):
            if not row["account_id"] or not row["platform_user_id"]:
                raise ValueError("图文私信需要绑定账号和收件人")
            payload = checked_image(self.memes, ref, row["character_id"], runtime=self.runtime, scope=image_scope("messages", row))
            check_direct_image(self, row, payload, with_text=True)
        meme_id = None if "image_ref" in options else options.get("meme_id", row.get("meme_id"))
        image = ref and ref != TEXT_ONLY_IMAGE
        kind = "text_image" if image else ("image" if meme_id else "text")
        if action == "copy" and (meme_id or image):
            raise ValueError("图片私信不能复制为文本，请使用发送图片")
        if meme_id and action != "reject":
            if not self.memes:
                raise ValueError("表情组件尚未启用")
            image = self.memes.read(meme_id, row["character_id"], audience=message_scope(row))
            check_direct_image(self, row, image, with_text=False)
        if action == "copy" and row["status"] not in {"approved", "copied"}:
            raise ValueError("请先审核私信，再复制")
        text = text if text is not None else row["text"]
        text = draft_body(text, image_only=kind == "image")
        status = {"approve": "approved", "reject": "rejected", "edit": "pending_review", "copy": "copied"}[
            action
        ]
        owner = f"dm-draft:{identity}"
        if meme_id and action != "reject":
            self.memes.pin(meme_id, row["character_id"], owner, audience=message_scope(row))
        try:
            with self.store.db:
                if self.store.db.execute(
                    "UPDATE dm_drafts SET text=?,status=?,message_kind=?,meme_id=?,image_ref=?,error=NULL,updated_at=? WHERE id=? AND status=? AND updated_at IS ?",
                    (text.strip(), status, kind, meme_id,
                     json.dumps(raw if action == "approve" and raw and "job_id" in raw else ref) if ref else None,
                     time.time(), identity, row["status"], row["updated_at"]),
                ).rowcount != 1:
                    raise ValueError("草稿版本已变化，请刷新")
                protect_draft(self.store.db, "messages", identity)
        except BaseException:
            if self.memes and meme_id != row.get("meme_id"):
                self.memes.release(owner, keep_asset_id=row.get("meme_id"))
            raise
        if self.memes:
            self.memes.release(owner, keep_asset_id=meme_id)
            if status == "rejected":
                self.memes.release(owner)
        if browsing := getattr(self.runtime, "browsing", None):
            browsing.sends.withdraw("messages", identity)
        return {
            "status": status,
            "text": text.strip(),
            "message_kind": kind,
            "meme_id": meme_id,
        }
