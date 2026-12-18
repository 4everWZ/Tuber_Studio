"""The gallery owns bytes and cooldown. Account grants narrow the plugin's image profile."""

import json

from ...core.social import SocialImage
from ...persona.assets.gallery_search import model_fields, shortlist
from .accounts import caps
from .models import SocialMediaOptions, SocialMeme
from .threads import require_scope


def preview(asset_id):
    return f"/api/v1/persona/memes/{asset_id}/preview"


def allowed_asset(profile, asset):
    return (
        asset["usage_scope"] in profile.allowed_meme_scopes
        and asset["mime_type"] in profile.allowed_mimes
        and (not asset.get("animated") or asset["mime_type"] == "image/gif")
        and 0 < asset["bytes"] <= profile.max_bytes
    )


class Media:
    def media_previews(self, rows):
        images = {
            json.loads(m["audit"]).get("meme_id") for m in rows if m["direction"] == "out" and m["audit"]
        }
        result = {}
        for image in images:
            if image:
                try:
                    self.runtime.pets.catalog.resolve(image, self.runtime.character)
                except (ValueError, OSError):
                    continue
                result[image] = preview(image)
        return result

    def image_profile(self, t, a):
        require_scope(t, a)
        grants = set(caps(a).capabilities).intersection(json.loads(a["caps"]))
        if not any(kind + t["scope"] in grants for kind in ("gif_", "image_")):
            raise ValueError("未授权此会话使用图片")
        profile = self.registry.read_visual_profile(
            a["channel"], account_id=a["account_id"], position=t["scope"]
        )
        if not profile or profile.channel_id != a["channel"] or profile.platform != a["platform"]:
            raise ValueError("未核实渠道图片能力")
        mimes = [
            mime
            for mime in profile.allowed_mimes
            if ("gif_" if mime == "image/gif" else "image_") + t["scope"] in grants
            and any(profile.allows_image(mime, with_text=value) for value in (True, False))
        ]
        if not mimes:
            raise ValueError("此会话未开放图片格式")
        return profile.model_copy(update={"allowed_mimes": mimes})

    def media_options(self, t, a, context="", *, drafts=()):
        try:
            profile = self.image_profile(t, a)
        except ValueError:
            return SocialMediaOptions()
        catalog = self.runtime.pets.catalog
        character = self.runtime.character
        eligible = [
            asset
            for asset in catalog.list(character)
            if not asset.get("missing") and allowed_asset(profile, asset)
        ]
        ranked = shortlist(
            eligible,
            "",
            context,
            character=character,
            store=self.store,
            channel=a["channel"],
            session_key=t["id"],
            account_id=t["account_id"],
            character_id=character["id"],
        )
        # A later incoming message may change the ranking while the operator reviews an old draft.
        if drafts:
            selected = set(drafts) - {asset["asset_id"] for asset in ranked}
            ranked.extend(asset for asset in eligible if asset["asset_id"] in selected)
        return SocialMediaOptions(
            standalone=profile.supports_image_only,
            bundled=profile.supports_image_with_text,
            mimes=profile.allowed_mimes,
            candidates=[
                SocialMeme(
                    meme_id=item["asset_id"],
                    label=item["title"],
                    url=preview(item["asset_id"]),
                    mime=item["mime_type"],
                    labels=model_fields(item),
                )
                for item in ranked
            ],
        )

    def image_for_send(self, t, a, body):
        if not body.meme_id:
            return None
        profile = self.image_profile(t, a)
        data = self.runtime.pets.catalog.read(body.meme_id, self.runtime.character)
        asset = data["asset"]
        if not allowed_asset(profile, asset) or not profile.allows_image(
            data["mime_type"], with_text=bool(body.text), size=len(data["content"])
        ):
            raise ValueError("当前渠道或会话不支持此图片或图文组合")
        return SocialImage(
            meme_id=body.meme_id, mime=data["mime_type"], sha256=asset["sha256"], content=data["content"]
        )

    def record_image(self, t, packet, character_id):
        if packet.image:
            self.runtime.pets.catalog.record_usage(
                packet.image.meme_id,
                account_id=t["account_id"],
                character_id=character_id,
                channel=t["channel"],
                session_key=t["id"],
                receipt_key="social:" + packet.id,
            )
