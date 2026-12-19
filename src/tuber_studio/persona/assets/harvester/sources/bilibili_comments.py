"""Push-mode MemeSourcePlugin for passive Bilibili comment attachment harvesting."""

from __future__ import annotations

import re
from typing import Any

from .....core.meme_plugins import MemeCandidate, MemePullResult
from .....core.plugins import PluginHealth, PluginMeta
from .....infra.platforms.bilibili.comment_materials import (
    comment_image_url,
    without_article_links,
)
from .bilibili_images import read_image

_AD_QR_RE = re.compile(
    r"(?:加[微vV]|微信[号：:\s]?[a-zA-Z0-9_-]{3,}|[vV][xX][:：\s]?[a-zA-Z0-9_-]{3,}|"
    r"二维码|扫码|扫一扫|兼职|代刷|代充|刷单|返利|领红包|优惠券|私[聊信]领|免费领|"
    r"进群|扣扣群|QQ群|\bQR\b|https?://)",
    re.I,
)
_GENERIC_MEME_CUE_RE = re.compile(
    r"(?:表情包|表情|梗图|斗图|配图|收图|存图|偷图|好图|可爱|萌|贴贴|图)",
    re.I,
)


def _character_cue_keywords(character: dict | None = None) -> tuple[str, ...]:
    if not isinstance(character, dict):
        return ()
    words: list[str] = []
    for raw in (
        character.get("id"),
        character.get("name"),
        character.get("display_name"),
        *(character.get("aliases") or ()),
    ):
        val = str(raw or "").strip()
        if len(val) >= 2 and val.casefold() not in {w.casefold() for w in words}:
            words.append(val)
    return tuple(words)


def passes_comment_coarse_filter(
    text: str | None,
    attachments: list | tuple | None,
    *,
    character: dict | None = None,
) -> bool:
    """Fast rule filter for passive comment attachment harvesting (no network or LLM)."""
    items = attachments or ()
    has_image = any(
        (isinstance(item, dict) and item.get("kind") == "image")
        or (isinstance(item, str) and bool(comment_image_url(item)))
        for item in items
    )
    if not has_image:
        return False
    raw = str(text or "").strip()
    dict_items = [item for item in items if isinstance(item, dict)]
    cleaned = without_article_links(raw, dict_items) if dict_items else raw
    if _AD_QR_RE.search(cleaned):
        return False
    if len(raw) > 400 and not _GENERIC_MEME_CUE_RE.search(raw):
        lowered = raw.casefold()
        if not any(kw.casefold() in lowered for kw in _character_cue_keywords(character)):
            return False
    return True


class BilibiliCommentsSourcePlugin:
    """Push-mode plugin normalizing passive Bilibili comment attachment batches into MemeCandidates."""

    meta = PluginMeta(
        id="bilibili_comments",
        domain="meme_source",
        name="B站评论附图拾取",
        version="1.0.0",
        description="被动拾取 B 站评论区已读取附图，强制标注为仅限互动使用。",
        default_enabled=True,
        capabilities=["comment_attachments", "push", "coarse_filter", "interaction_only"],
        origin="builtin",
    )
    mode = "push"

    read_image = staticmethod(read_image)

    def health(self) -> PluginHealth:
        return PluginHealth(plugin_id=self.meta.id, domain="meme_source", enabled=True, status="ready")

    async def pull(self, source_cfg: dict[str, Any], *, cursor: str | None = None) -> MemePullResult:
        return MemePullResult(items=[], next_cursor=cursor, has_more=False)

    def normalize_push(self, payload: dict[str, Any]) -> list[MemeCandidate]:
        items = payload.get("items") or []
        if not isinstance(items, list) or not items:
            return []
        bvid = payload.get("bvid")
        dynamic_id = payload.get("dynamic_id")
        character = payload.get("character") if isinstance(payload.get("character"), dict) else None

        candidates: list[MemeCandidate] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            attachments = item.get("attachments") or []
            if not isinstance(attachments, list) or not attachments:
                continue
            text = str(item.get("content") or item.get("text") or "")
            if not passes_comment_coarse_filter(text, attachments, character=character):
                continue
            comment_id = str(item.get("comment_id") or "")
            author = str(
                item.get("display_name") or item.get("author_name") or item.get("username") or ""
            ).strip()
            author_id = str(
                item.get("platform_user_id") or item.get("author_uid") or item.get("user_id") or ""
            ).strip()
            if bvid:
                src_url = f"https://www.bilibili.com/video/{bvid}" + (
                    f"#reply{comment_id}" if comment_id else ""
                )
            elif dynamic_id:
                src_url = f"https://t.bilibili.com/{dynamic_id}"
            else:
                src_url = "https://www.bilibili.com"

            resolved_author = (author or (f"UID {author_id}" if author_id else "B站评论用户"))[:300]
            note = f"B站评论 {comment_id}" + (f" ({bvid})" if bvid else "")
            context_hint = f"{bvid or ''} {text[:120]}".strip()

            for att in attachments:
                if not isinstance(att, dict) or att.get("kind") != "image":
                    continue
                img_url = comment_image_url(att.get("url"))
                if not img_url:
                    continue
                candidates.append(
                    MemeCandidate(
                        source_plugin_id=self.meta.id,
                        source_url=img_url,
                        external_ref=src_url,
                        author=resolved_author,
                        author_id=author_id[:120],
                        description=context_hint[:400],
                        license_name="",
                        license_url=src_url[:2048],
                        usage_scope="interaction_only",
                        tag_mode="vlm_overwrite",
                        extra={
                            "source_kind": "bilibili_comment",
                            "provenance_url": src_url[:2048],
                            "source_note": note[:3000],
                            "raw_attachment_url": str(att.get("url") or ""),
                            "context_hint": context_hint,
                        },
                    )
                )
        return candidates
