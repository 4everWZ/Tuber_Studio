"""One checked image contract for review, selection and both send boundaries."""

from ....core.channel_plugins import BUILTIN_VISUAL_CHANNEL_PROFILES
from ....core.text import validate_operation_text


def draft_body(text, *, image_only):
    if image_only and isinstance(text, str) and not text.strip():
        return ""
    return validate_operation_text(text, label="私信内容")


def direct_profile(service, row):
    account = row.get("account_id") or ("injected-test-account" if service.injected else "")
    if not account:
        return None
    current = service.display_account_id()
    if current and current != account:
        return None
    hub = getattr(service.runtime, "plugins", None)
    if hub is None:
        return BUILTIN_VISUAL_CHANNEL_PROFILES["bilibili_dm"]
    registry = hub.get_registry("channel")
    if registry:
        return registry.read_visual_profile("bilibili_dm", account_id=account, position="direct")


def check_direct_image(service, row, image, *, with_text):
    profile = direct_profile(service, row)
    mime = image["mime_type"]
    if not row.get("platform_user_id") or not profile or not profile.allows_image(
        mime, with_text=with_text, size=len(image["content"]),
    ):
        raise ValueError("请核对当前私信账号、图片格式和图片发送权限")
    if image["asset"].get("usage_scope", "all_channels") not in profile.allowed_meme_scopes:
        raise ValueError("该图片不适用于私信")
