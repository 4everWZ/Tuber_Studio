"""Bind automatic browsing actions to the shared send admission."""

from contextlib import contextmanager

from ...core.identity import owner_uids
from .quotas import DailyReplyLimitReached, day_window


class CommentAdmission:
    """Admits automatic channel actions onto the shared OperationsSends queue."""

    def __init__(self, browsing):
        self.browsing = browsing

    def requires_slot(self, row, kind, *, owner_mention=False):
        return not row["preview"] and (
            (kind == "reply_public" and owner_mention) or self.browsing.publication._action_allowed(kind, row["config"])
        )

    def review_reply_limit_reached(self, row, bvid, *, owner_mention=False):
        return not self.requires_slot(row, "reply_public", owner_mention=owner_mention) and self.browsing.repo.video_reply_limit_reached(
            row, bvid, include_drafts=True
        )

    def _has_unqueued_auto_intent(self, row, kind, bvid, recipient):
        if kind not in {"top_level", "reply_public"} or not bvid:
            return False
        return bool(
            self.browsing.store.one(
                "SELECT 1 FROM browsing_intents i WHERE i.account_id=? AND i.character_id=? "
                "AND i.kind=? AND i.status='pending_review' AND i.auto_authorized=1 "
                "AND json_extract(i.target,'$.bvid')=? AND COALESCE(json_extract(i.target,'$.recipient'),'')=? "
                "AND NOT EXISTS(SELECT 1 FROM operation_send_queue q WHERE q.channel='browsing' AND q.source_id=i.id) "
                "LIMIT 1",
                (str(row["account_id"]), row["character_id"], kind, bvid, str(recipient or "")),
            )
        )

    @contextmanager
    def slot(self, row, kind, bvid=None, recipient="", *, direct=None, exempt_recipient_cooldown=None,
             owner_mention=False):
        if not self.requires_slot(row, kind, owner_mention=owner_mention):
            yield None
            return
        if exempt_recipient_cooldown is None and recipient:
            try:
                character = self.browsing.store.character(row["character_id"], row["character_version"])
                exempt_recipient_cooldown = str(recipient).strip() in owner_uids(character)
            except Exception:
                exempt_recipient_cooldown = False
        channel = {
            "comment_like": "comment_likes",
            "video_like": "video_likes",
            "video_fav": "video_favorites",
            "video_coin": "video_coins",
        }.get(kind, "comments")
        limits = self.browsing.comments.publication_limits() if channel == "comments" else {}
        video_reply = None
        draft_blocked = None
        if bvid and channel == "comments":
            policy = self.browsing.policy()
            limit = policy["max_replies_per_video"]
            timezone = policy["business_timezone"]
            if limit:
                active_count = self.browsing.repo.active_video_reply_count(row, bvid)
                if self._has_unqueued_auto_intent(row, kind, bvid, recipient):
                    active_count = max(0, active_count - 1)
                if active_count >= limit:
                    draft_blocked = DailyReplyLimitReached(
                        day_window(timezone),
                        message="达到该视频回复上限（含待审草稿），暂不继续拟稿",
                    )
            video_reply = row["character_id"], bvid, limit, timezone
        if direct is None:
            is_direct = bool(row.get("source_pipeline") == "inbox" or (row.get("config") or {}).get("interaction_only"))
        else:
            is_direct = bool(direct)
        with self.browsing.sends.preparation_slot(
            row["account_id"],
            channel,
            limits,
            retry_seconds=row["config"]["notification_interval_seconds"],
            recipient=str(recipient or ""),
            video_reply=video_reply,
            direct=is_direct,
            exempt_recipient_cooldown=bool(exempt_recipient_cooldown),
        ) as blocked:
            yield blocked or draft_blocked
