"""Comment card rendering, source link extraction, and dynamic image queuing."""
import json
import time

from ....core.models import content_hash
from ....persona.assets.visual_director import canonical_visual_channel_id
from ....persona.home.ledger import HomeConflict
from ....persona.home.models import HomeTarget
from ...kernel.draft_governance import protect_draft
from ..attachments import checked_image, image_scope, queue_image
from ..attachments.usage import dynamic_scope
from .comment_card import comment_card, render_comment_card
from .materials import public_source_links, source_links


class DynamicsAttachmentsMixin:
    def _scene_supported(self, account, size):
        channel = canonical_visual_channel_id("dynamic")
        profile = self.runtime.plugins.get_registry("channel").read_visual_profile(
            channel, account_id=account, position="dynamic",
        )
        return bool(profile and profile.channel_id == channel
                    and profile.allows_image("image/png", with_text=True, size=size))

    def _scene_current(self, row):
        presentation = row.get("presentation") or {}
        if isinstance(presentation, str):
            presentation = json.loads(presentation) or {}
        if version := presentation.get("scene_version"):
            try:
                self.runtime.home.require_version(row["character_id"], "dynamic", version)
                if size := presentation.get("scene_bytes"):
                    return self._scene_supported(row["account_id"], size)
            except (ValueError, AttributeError):
                return False
        return True

    def _can_add_scene(self, row):
        return (row["status"] == "pending_review" and not row.get("attempted_at")
                and not row.get("illustration") and not row.get("meme_id") and not row.get("comment_card")
                and row["account_id"] == self._source_account() and self._valid_sources(row))

    def scene_targets(self):
        return [
            HomeTarget(id=str(row["id"]), title=row["content"][:64], revision=row["review_key"])
            for row in self.list_posts(status="pending_review") if self._can_add_scene(row)
        ]

    def add_scene(self, target, version, png):
        row = self._post(int(target.id))
        if not self._can_add_scene(row) or row["review_key"] != target.revision:
            raise HomeConflict("动态草稿或原始来源已变更，请重新选择")
        if not self._scene_supported(row["account_id"], len(png)):
            raise ValueError("当前账号不允许这张动态配图")
        presentation = (row.get("presentation") or {}) | {
            "image_choice": "manual", "scene_version": version, "scene_bytes": len(png),
        }
        with self.store._lock, self.store.db as db:
            db.execute("BEGIN IMMEDIATE")
            ref = self.runtime.home.cache_dynamic(image_scope("dynamics", row), version, png)
            if db.execute(
                "UPDATE dynamic_posts SET image_ref=?,presentation=?,updated_at=?,owner_reviewed=1 "
                "WHERE id=? AND updated_at=? AND status='pending_review' AND attempted_at IS NULL",
                (json.dumps(ref), json.dumps(presentation), time.time(), row["id"], row["updated_at"]),
            ).rowcount != 1:
                raise HomeConflict("草稿已有变化，请重新取景")
            protect_draft(db, "dynamics", row["id"])
        if browsing := getattr(self.runtime, "browsing", None):
            browsing.sends.withdraw("dynamics", row["id"])

    def _dynamic_asset(self, row, asset_id):
        asset = self.memes.require_usage(asset_id, **dynamic_scope(row))
        if asset["usage_scope"] != "all_channels":
            raise ValueError("该表情仅限互动渠道（评论/私信），不能用于公开动态")
        if hub := getattr(self.runtime, "plugins", None):
            registry = hub.get_registry("channel")
            channel = canonical_visual_channel_id("dynamic")
            profile = registry and registry.read_visual_profile(
                channel, account_id=str(row["account_id"] or ""), position="dynamic",
            )
            if (not profile or profile.channel_id != channel or asset["usage_scope"] not in profile.allowed_meme_scopes
                    or not profile.allows_image(asset["mime_type"], with_text=True, size=asset["bytes"])):
                raise ValueError("当前账号或动态渠道不支持这张配图")
        return asset

    def replacement_image(self, row, ref):
        if (not isinstance(ref, dict) or set(ref) != {"asset_id", "sha256"}
                or not isinstance(ref["asset_id"], str) or not isinstance(ref["sha256"], str)):
            raise ValueError("请选择一张已登记的公开配图及内容指纹")
        if row.get("duplicate_of") or row.get("comment_card"):
            raise ValueError("仅支持替换原动态的单张普通配图")
        asset = self._dynamic_asset(row, ref["asset_id"])
        if asset["sha256"] != ref["sha256"] or asset.get("animated"):
            raise ValueError("配图内容已变化或不是静态图片")
        return checked_image(self.memes, ref, row["character_id"],
                             runtime=self.runtime, scope=image_scope("dynamics", row))

    def _comment_card(self, sources, actor):
        browsing = getattr(self.runtime, "browsing", None)
        timezone = browsing.policy().get("business_timezone", "Asia/Taipei") if browsing else "Asia/Taipei"
        return comment_card(sources, store=self.store, actor=actor, timezone=timezone)

    def comment_card_image(self, post_id, page=0):
        post = self._post(post_id)
        card = post["comment_card"] or post.get("source_comment_card")
        if not card:
            raise ValueError("这条动态没有原评论图")
        return render_comment_card(card, page)

    @staticmethod
    def _selected_links(row, *, link_source_ids=None):
        selected = (
            link_source_ids
            if link_source_ids is not None
            else (row.get("presentation") or {}).get("link_source_ids")
        )
        if selected is not None:
            by_id = {source["id"]: source for source in row["sources"]}
            return list(dict.fromkeys(link for identity in selected if identity in by_id
                                      for link in source_links(by_id[identity])))
        if card := row.get("source_comment_card") or row.get("comment_card"):
            links = card["comments"] if card.get("legacy") else card["links"]
            return list(dict.fromkeys(item["url"] for item in links))
        return []

    @classmethod
    def _comment_links(cls, row, *, link_source_ids=None, caption=None):
        urls = cls._selected_links(row, link_source_ids=link_source_ids)
        return public_source_links(urls, caption=(row.get("content") or "") if caption is None else caption)

    def _publication_images(self, row):
        images = []
        if card := row["comment_card"]:
            images.extend(
                {"mime_type": "image/png", "content": render_comment_card(card, page)}
                for page in range(card.get("page_count", 1))
            )
        if row.get("illustration"):
            images.append(
                checked_image(
                    self.memes,
                    row["illustration"],
                    row["character_id"],
                    runtime=self.runtime,
                    scope=image_scope("dynamics", row),
                )
            )
        elif row.get("meme_id"):
            if not self.memes:
                raise ValueError("配图服务未连接，草稿已保存")
            images.append(self.memes.read(row["meme_id"], row["character_id"], audience=dynamic_scope(row)))
        return images

    def _queue_image(self, post, candidate):
        # Only selected experiences may inform an illustration. Never forward
        # general editorial context, operator instructions or private memory.
        fields = ("id", "type", "text", "source_url", "fictional", "observed_at")
        public = [{key: source[key] for key in fields if key in source}
                  for source in post["sources"]]
        return queue_image(self.runtime, "dynamics", post, public, post["content"],
                           comment_card=content_hash(candidate) if candidate else None, require_choice=True)
