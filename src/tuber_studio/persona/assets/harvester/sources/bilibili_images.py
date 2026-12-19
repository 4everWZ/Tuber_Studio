"""Transport shared by the creator and comment source adapters."""

from .....infra.platforms.bilibili.comment_materials import comment_image_url
from ...memes import MAX_BYTES


async def read_image(url, *, browsing, fetch_bytes) -> bytes:
    clean = comment_image_url(url)
    if clean is None:
        raise ValueError("评论或二创图片来源不属于支持的 B 站 CDN")
    adapter = getattr(browsing, "adapter", None)
    if callable(getattr(adapter, "read_comment_image", None)):
        return await browsing._read(adapter.read_comment_image, clean)
    return (await fetch_bytes(clean, headers={"Referer": "https://www.bilibili.com/"}, max_bytes=MAX_BYTES))["content"]
