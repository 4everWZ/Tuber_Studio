"""Built-in visual channel plugins and Bilibili channel plugin implementations (L1)."""

from __future__ import annotations

from collections.abc import Callable, Mapping

from ....core.channel_plugins import (
    BUILTIN_VISUAL_CHANNEL_PROFILES,
    VIDEO_COMMENT_CHANNEL,
    ChannelCapabilities,
    ChannelIdentity,
    ChannelPlugin,
    ChannelPluginRegistry,
    ChannelResult,
    ChannelSource,
    VisualChannelProfile,
)
from ....core.identity import owner_uids
from ....core.plugins import PluginHealth, PluginMeta
from ....core.text import validate_comment_body
from .account import account_comment_capabilities
from .campaigns import BilibiliCampaigns
from .client import _BV
from .mentions import UID, validate_bound_comment

_CHANNEL_DISPLAY_NAMES: dict[str, tuple[str, str]] = {
    "owner_chat": ("号主对话", "工作室本地/网页与号主直接对话的图文展示渠道。"),
    "bilibili_dynamic": ("B 站动态", "B 站公开动态发布渠道（支持最多 9 图、评论卡与证据配图）。"),
    "bilibili_comment": ("B 站评论", "视频一级主评可随正文附图，楼内回复与动态评论仅支持文字。"),
    "bilibili_dm": ("B 站私信", "B 站私信互动渠道（支持独立追发配图或表情）。"),
    "daily_digest": ("日常日报", "每日运营摘要与汇总播报展示渠道。"),
    "code_video": ("代码/技术视频", "面向视频成片产出的横屏视觉通道。"),
}


def _profile_capabilities(profile: VisualChannelProfile) -> list[str]:
    caps = [
        f"platform:{profile.platform}",
        f"latency:{profile.latency_budget}",
        f"delivery:{profile.delivery_style}",
        f"aspect:{profile.default_aspect_ratio}",
    ]
    if profile.deferred_generation_allowed:
        caps.append("deferred_generation")
    if profile.supports_comment_card:
        caps.append("comment_card")
    if profile.supports_evidence_plus_reaction:
        caps.append("evidence_plus_reaction")
    if profile.supports_generated_illustration:
        caps.append("generated_illustration")
    for feature in ("image_only", "image_with_text", "native_emoji", "like"):
        if getattr(profile, "supports_" + feature) and (not feature.startswith("image") or profile.max_attachments):
            caps.append(feature)
    return caps


class BuiltinChannelPlugin:
    """Generic L1 ChannelPlugin wrapping a declared VisualChannelProfile."""

    def __init__(
        self,
        profile: VisualChannelProfile,
        *,
        name: str | None = None,
        description: str | None = None,
        version: str = "1.0.0",
        default_enabled: bool = True,
    ) -> None:
        self._profile = profile.model_copy(deep=True)
        default_name, default_desc = _CHANNEL_DISPLAY_NAMES.get(
            self._profile.channel_id,
            (self._profile.channel_id, f"Visual channel plugin for {self._profile.platform}."),
        )
        self.meta = PluginMeta(
            id=self._profile.channel_id,
            domain="channel",
            name=name or default_name,
            version=version,
            description=description if description is not None else default_desc,
            default_enabled=default_enabled,
            requires=[],
            capabilities=_profile_capabilities(self._profile),
            origin="builtin",
        )

    def visual_profile(self) -> VisualChannelProfile:
        """Return a defensive copy of the channel's declared visual profile."""
        return self._profile.model_copy(deep=True)

    def health(self) -> PluginHealth:
        """Return nominal ready health snapshot for this channel plugin."""
        return PluginHealth(
            plugin_id=self.meta.id,
            domain="channel",
            enabled=True,
            status="ready",
            reason="",
        )


class BilibiliChannelPlugin(BuiltinChannelPlugin):
    """Bilibili-platform visual channel plugin conforming to L0 ChannelPlugin."""

    def __init__(
        self,
        profile: VisualChannelProfile,
        *,
        name: str | None = None,
        description: str | None = None,
        version: str = "1.0.0",
        default_enabled: bool = True,
    ) -> None:
        if profile.platform != "bilibili":
            raise ValueError(f"BilibiliChannelPlugin requires platform='bilibili', got {profile.platform!r}")
        super().__init__(
            profile,
            name=name,
            description=description,
            version=version,
            default_enabled=default_enabled,
        )


class BilibiliDynamicChannel(BilibiliCampaigns, BilibiliChannelPlugin):
    """Dynamic channel with optional verified campaign routes."""

    def __init__(self, profile):
        super().__init__(profile)
        self.meta.capabilities.extend(ChannelCapabilities(structured_mentions=True).tags())


class BilibiliDMChannel(BilibiliChannelPlugin):
    def __init__(self, profile):
        super().__init__(profile)
        self.meta.capabilities.append("owner_private_identity")

    def bound_owner_uids(self, character):
        return tuple(uid for uid in owner_uids(character) if UID.fullmatch(uid))

    def visual_profile_for(self, *, account_id, position):
        profile = self.visual_profile()
        if not account_id or position != "direct":
            profile.max_attachments = 0
        return profile


class BilibiliCommentChannel(BilibiliChannelPlugin):
    """Verified video comments only. Platform acknowledgement is provisional until read back."""

    def __init__(self, profile, *, adapter_provider, read_provider=None, store=None):
        super().__init__(profile)
        self._store = store
        self._adapter_provider = adapter_provider
        self._read_provider = read_provider
        self.capabilities = ChannelCapabilities(
            actions=("top_level", "reply_public"), inbound_mentions=True, structured_mentions=True,
            threaded_replies=True, readback=True,
            public_identity=read_provider is not None, public_source=read_provider is not None,
        )
        self.meta.capabilities.extend(self.capabilities.tags())
        self.meta.capabilities.append("public_share_target")

    def public_share_target(self, character):
        uids = owner_uids(character)
        if not uids or not UID.fullmatch(uids[0]):
            return None
        name = (character.get("bilibili_owner") or {}).get("name")
        if not isinstance(name, str) or not name.strip():
            return None
        return ChannelIdentity(uid=uids[0], name=name.strip())

    def visual_profile_for(self, *, account_id, position):
        profile = self.visual_profile()
        caps = account_comment_capabilities(self._store, account_id)
        profile.supports_like = bool(profile.supports_like and account_id and position in {"reply", "dynamic_reply"})
        profile.supports_dislike = False
        if not account_id or position != "video_top_level" or not caps["comment_image_allowed"]:
            profile.max_attachments = 0
        if not caps["comment_gif_allowed"]:
            profile.allowed_mimes = [item for item in profile.allowed_mimes if item != "image/gif"]
        return profile

    async def _read(self, adapter, method, *args):
        read = self._read_provider() if self._read_provider else None
        if read is None or adapter is not self._adapter_provider():
            raise ValueError("公开读取通道未就绪")
        value = await read(method, *args)
        if adapter is not self._adapter_provider():
            raise ValueError("读取期间适配器已变化")
        return value

    async def public_identity(self, uid):
        if not UID.fullmatch(uid):
            raise ValueError("指定账号无效")
        adapter = self._adapter_provider()
        person = await self._read(adapter, adapter.public_profile, uid)
        return ChannelIdentity(uid=str(person["uid"]), name=person["name"])

    async def public_source(self, resource_id, *, item_id=None, root_id=None):
        if (not _BV.fullmatch(resource_id) or item_id is not None and not UID.fullmatch(item_id)
                or root_id is not None and (item_id is None or not UID.fullmatch(root_id))):
            raise ValueError("指定视频或楼层无效")
        adapter = self._adapter_provider()
        video = await self._read(adapter, adapter.video_metadata, resource_id)
        aid = str(video["aid"])
        if video.get("bvid") != resource_id or not UID.fullmatch(aid):
            raise ValueError("指定视频身份不一致")
        fields = {"resource_id": resource_id, "platform_id": aid, "title": video["title"]}
        if item_id is not None:
            target = {
                "resource_type": "video", "type": 1, "oid": aid, "bvid": resource_id,
                "root": root_id or item_id, "parent": item_id,
            }
            thread = await self._read(adapter, adapter.read_video_thread, target)
            source = thread["source"]
            if (str(source["comment_id"]) != item_id or not UID.fullmatch(str(source["author_uid"]))
                    or any(str(target[k]) != str(v) for k, v in (thread.get("target") or {}).items() if k in target)):
                raise ValueError("原始楼层或作者不一致")
            fields.update(item_id=item_id, root_id=target["root"], author_uid=str(source["author_uid"]),
                          author_name=source.get("author_name") or "", text=source["text"])
        return ChannelSource(**fields)

    @staticmethod
    def _validate(target, text, *, readback=False):
        root, parent = (str(target.get(key, "0")) for key in ("root", "parent"))
        if (
            target.get("platform", "bilibili") != "bilibili"
            or target.get("resource_type", "video") != "video"
            or type(target.get("type", 1)) is not int or target.get("type", 1) != 1
            or not UID.fullmatch(str(target.get("oid", "")))
            or not (root == parent == "0" or UID.fullmatch(root) and UID.fullmatch(parent))
            or ("action" in target and target["action"] != ("top_level" if root == "0" else "reply_public"))
            or (not readback and not _BV.fullmatch(str(target.get("bvid", ""))))
            or (not readback and ("uploaded_picture" in target or "submitted_until" in target))
            or target.get("pending_mentions")
        ):
            raise ValueError("未核实视频、楼层或提及")
        validate_comment_body(text)
        validate_bound_comment(text, target.get("mentions", []))
        return "publish_top_level" if root == "0" else "publish_resource_reply"

    def _check(self, adapter, target, text):
        try:
            method = self._validate(target, text)
        except ValueError:
            return ChannelResult(status="rejected", reason="invalid_comment_binding")
        if not callable(getattr(adapter, method, None)) or not callable(getattr(adapter, "reconcile_publication", None)):
            return ChannelResult(status="unsupported", reason="comment_adapter_unavailable")
        if target.get("mentions"):
            resolve = getattr(adapter, "resolve_comment_transport", None)
            if not callable(resolve) or resolve(has_image=False) != "http_api":
                return ChannelResult(status="unsupported", reason="mentions_unavailable")
        return ChannelResult(status="ready")

    async def preflight(self, target, text):
        return self._check(self._adapter_provider(), target, text)

    async def submit(self, target, text, *, before_send):
        adapter = self._adapter_provider()
        checked = self._check(adapter, target, text)
        if checked.status != "ready":
            return checked
        method = self._validate(target, text)

        def authorize():
            if self._adapter_provider() is not adapter:
                raise ValueError("发送账号适配器已变更")
            before_send()

        receipt = await getattr(adapter, method)(target, text, before_send=authorize)
        if not isinstance(receipt, dict) or not UID.fullmatch(str(receipt.get("rpid", ""))):
            return ChannelResult(status="uncertain", reason="missing_receipt")
        return ChannelResult(status="accepted", receipt=receipt)

    async def reconcile(self, target, *, author_uid, text, started_at, receipt=None):
        adapter = self._adapter_provider()
        if not callable(getattr(adapter, "reconcile_publication", None)):
            return ChannelResult(status="unsupported", reason="readback_unavailable")
        try:
            self._validate(target, text, readback=True)
        except ValueError:
            return ChannelResult(status="uncertain", reason="invalid_comment_binding")
        check = await adapter.reconcile_publication(
            target | {"verify_mention_names": True},
            author_uid=author_uid, text=text, started_at=started_at, receipt=receipt,
        )
        observed = check.get("receipt") or {}
        expected = {item["uid"] for item in target.get("mentions", [])}
        picture = "uploaded_picture" in target
        if picture and check.get("status") in {"ambiguous", "not_found", "check_failed", "unsupported"}:
            return ChannelResult(status="uncertain", reason=check.get("reason") or check["status"], verification=check)
        if (
            check.get("status") not in {"visible", "not_visible"} or not UID.fullmatch(str(observed.get("rpid", "")))
            or (receipt and receipt.get("rpid") and str(receipt["rpid"]) != str(observed["rpid"]))
            or any(str(observed[k]) != str(target.get(k, 0)) for k in ("oid", "root", "parent") if k in observed)
            or observed.get("type", 1) != 1
            or set(observed.get("mention_uids", [])) != expected
            or (expected and observed.get("mention_status") != "verified")
            or picture and (check.get("status") != "visible" or observed.get("attachment_verified") is not True
                            or not {"oid", "root", "parent", "type"} <= observed.keys())
        ):
            return ChannelResult(status="uncertain", reason="comment_unverified")
        if picture:
            if not callable(getattr(adapter, "verify_publication", None)) or self._adapter_provider() is not adapter:
                return ChannelResult(status="uncertain", reason="visibility_unavailable")
            visibility = await adapter.verify_publication(target, observed)
            check = check | {"visibility": visibility}
            if (self._adapter_provider() is not adapter or visibility.get("status") != "public_visible"
                    or visibility.get("auth_visible") is not True or visibility.get("anon_visible") is not True):
                return ChannelResult(status="uncertain", reason="comment_not_visible",
                                     verification={"status": "check_failed", "coverage": check.get("coverage"),
                                                   "visibility": visibility})
        return ChannelResult(status="verified", receipt=observed, verification=check)


def build_builtin_channel_plugin(
    profile: VisualChannelProfile, *, adapter_provider: Callable | None = None, read_provider: Callable | None = None,
    store=None,
) -> ChannelPlugin:
    """Instantiate the appropriate ChannelPlugin implementation for a built-in profile."""
    if profile.channel_id == "bilibili_dynamic":
        return BilibiliDynamicChannel(profile)
    if profile.channel_id == "bilibili_dm":
        return BilibiliDMChannel(profile)
    if profile.channel_id == VIDEO_COMMENT_CHANNEL:
        return BilibiliCommentChannel(
            profile, adapter_provider=adapter_provider or (lambda: None), read_provider=read_provider, store=store,
        )
    if profile.platform == "bilibili":
        return BilibiliChannelPlugin(profile)
    return BuiltinChannelPlugin(profile)


def register_builtin_channel_plugins(
    registry: ChannelPluginRegistry,
    *,
    profiles: Mapping[str, VisualChannelProfile] | None = None,
    adapter_provider: Callable | None = None,
    read_provider: Callable | None = None,
    notice_provider: Callable | None = None,
    replace: bool = False,
) -> list[PluginMeta]:
    """Register all built-in visual channel plugins (Bilibili + studio/video) into registry."""
    source = profiles if profiles is not None else BUILTIN_VISUAL_CHANNEL_PROFILES
    registered: list[PluginMeta] = []
    for profile in source.values():
        plugin = build_builtin_channel_plugin(
            profile, adapter_provider=adapter_provider, read_provider=read_provider, store=registry.store,
        )
        if isinstance(plugin, BilibiliDynamicChannel) and notice_provider:
            plugin.configure_campaigns(adapter_provider or (lambda: None), notice_provider)
        registered.append(registry.register(plugin, replace=replace))
    return registered
