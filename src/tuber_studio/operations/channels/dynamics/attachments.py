"""Comment card rendering, source link extraction, and dynamic image queuing."""


from ....core.models import content_hash
from ....persona.assets.visual_director import canonical_visual_channel_id
from ..attachments import checked_image, image_scope, queue_image
from ..attachments.usage import dynamic_scope
from .comment_card import comment_card, render_comment_card
from .materials import public_source_links, source_links


class DynamicsAttachmentsMixin:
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
        public = [{key: source[key] for key in ("id", "type", "text", "source_url") if key in source}
                  for source in post["sources"]]
        return queue_image(self.runtime, "dynamics", post, public, post["content"],
                           comment_card=content_hash(candidate) if candidate else None, require_choice=True)
