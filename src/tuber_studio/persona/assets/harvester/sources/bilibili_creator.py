"""Pull-mode MemeSourcePlugin for Bilibili creator space dynamics, articles, and readlists."""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from html.parser import HTMLParser
from typing import Any

from .....core.meme_plugins import MemeCandidate, MemePullResult
from .....core.plugins import PluginHealth, PluginMeta
from .....infra.platforms.bilibili.account import space_uid
from .....infra.platforms.bilibili.comment_materials import comment_image_url

CV_RE = re.compile(r"^(?:https?://(?:www\.|m\.)?bilibili\.com/read/)?cv([1-9][0-9]{0,19})/?$", re.I)
RL_RE = re.compile(
    r"^(?:https?://(?:www\.|m\.)?bilibili\.com/read/readlist/)?(?:rl)?([1-9][0-9]{0,19})/?$", re.I
)


class _ArticleImageParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.urls: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() != "img":
            return
        for key, value in attrs:
            if key.lower() in {"src", "data-src"} and isinstance(value, str) and value.strip():
                self.urls.append(value.strip())


def _extract_article_images(data: dict[str, Any]) -> list[str]:
    urls: list[str] = []
    for key in ("banner_url",):
        if isinstance(data.get(key), str):
            urls.append(data[key])
    for key in ("image_urls", "origin_image_urls"):
        vals = data.get(key)
        if isinstance(vals, list):
            urls.extend(v for v in vals if isinstance(v, str))
    content = data.get("content")
    if isinstance(content, str) and content:
        if data.get("type") == 3:
            try:
                ops = json.loads(content).get("ops", [])
                for op in ops if isinstance(ops, list) else ():
                    ins = op.get("insert") if isinstance(op, dict) else None
                    if isinstance(ins, dict) and isinstance(ins.get("image"), str):
                        urls.append(ins["image"])
            except (ValueError, TypeError, AttributeError):
                pass
        else:
            parser = _ArticleImageParser()
            try:
                parser.feed(content)
                parser.close()
                urls.extend(parser.urls)
            except Exception:
                pass
    normalized: list[str] = []
    for raw in urls:
        clean = comment_image_url(raw)
        if clean and clean not in normalized:
            normalized.append(clean)
    return normalized


def _extract_dynamic_images(item: dict[str, Any]) -> list[str]:
    urls: list[str] = []
    modules = item.get("modules") or {}
    dyn = modules.get("module_dynamic") or {}
    major = dyn.get("major") or {}
    draw_items = (major.get("draw") or {}).get("items") or []
    for pic in draw_items if isinstance(draw_items, list) else ():
        if isinstance(pic, dict) and isinstance(pic.get("src"), str):
            urls.append(pic["src"])
    opus_pics = (major.get("opus") or {}).get("pics") or []
    for pic in opus_pics if isinstance(opus_pics, list) else ():
        if isinstance(pic, dict) and isinstance(pic.get("url"), str):
            urls.append(pic["url"])
    normalized: list[str] = []
    for raw in urls:
        clean = comment_image_url(raw)
        if clean and clean not in normalized:
            normalized.append(clean)
    return normalized


class BilibiliCreatorSourcePlugin:
    """Pull-mode plugin harvesting creator illustrations from Bilibili spaces, articles, and readlists."""

    meta = PluginMeta(
        id="bilibili_creator",
        domain="meme_source",
        name="B站创作者空间",
        version="1.0.0",
        description="从 B 站 UP 主动态、专栏及文集增量采集同人二创配图（进入待审箱人工核准）。",
        default_enabled=True,
        capabilities=["pull", "bilibili_space", "bilibili_article", "bilibili_readlist"],
        origin="builtin",
    )
    mode = "pull"

    def __init__(self, *, browsing_provider: Callable[[], Any] | None = None) -> None:
        self._browsing_provider = browsing_provider

    def health(self) -> PluginHealth:
        return PluginHealth(plugin_id=self.meta.id, domain="meme_source", enabled=True, status="ready")

    def normalize_push(self, payload: dict[str, Any]) -> list[MemeCandidate]:
        return []

    def _resolve_browsing(self, source_cfg: dict[str, Any]) -> Any:
        browsing = source_cfg.get("browsing")
        if browsing is not None:
            return browsing
        if self._browsing_provider is not None:
            return self._browsing_provider()
        return None

    async def pull(self, source_cfg: dict[str, Any], *, cursor: str | None = None) -> MemePullResult:
        browsing = self._resolve_browsing(source_cfg)
        if browsing is None or getattr(browsing, "adapter", None) is None:
            raise ValueError("B站读取服务未就绪")
        adapter = browsing.adapter
        target_kind = str(source_cfg.get("target_kind") or "space_dynamic")
        raw_url = str(source_cfg.get("url") or "").strip()
        sub_name = str(source_cfg.get("name") or "")
        cur = cursor or ""
        new_cursor = cur
        candidates: list[MemeCandidate] = []

        async def _bili_get(path: str, params: dict[str, Any], *, wbi: bool = False) -> Any:
            signed = params
            if wbi and callable(getattr(adapter, "wbi_params", None)):
                signed = await browsing._read(adapter.wbi_params, params)
            return await browsing._read(adapter._get, path, signed)

        def _append_candidate(
            *,
            img_url: str,
            author: str,
            author_id: str,
            src_url: str,
            source_note: str,
            default_license_name: str,
            context_hint: str,
        ) -> None:
            candidates.append(
                MemeCandidate(
                    source_plugin_id=self.meta.id,
                    source_url=img_url,
                    external_ref=src_url,
                    author=author[:300],
                    author_id=author_id[:120],
                    description=context_hint[:200],
                    license_name=str(source_cfg.get("license_name") or default_license_name)[:300],
                    license_url=str(source_cfg.get("license_url") or src_url)[:2048],
                    usage_scope="all_channels",
                    tag_mode="vlm_overwrite",
                    extra={
                        "source_kind": "bilibili_creator",
                        "provenance_url": src_url[:2048],
                        "source_note": source_note[:3000],
                        "license_note": str(source_cfg.get("license_note") or "")[:3000],
                        "context_hint": context_hint[:200],
                    },
                )
            )

        if target_kind == "space_dynamic":
            uid = space_uid(raw_url)
            data = await _bili_get(
                "/x/polymer/web-dynamic/v1/feed/space",
                {"host_mid": uid, "timezone_offset": -480},
                wbi=True,
            )
            items = data.get("items") or []
            if items and isinstance(items[0], dict) and items[0].get("id_str"):
                new_cursor = str(items[0]["id_str"])
            for item in items:
                if not isinstance(item, dict):
                    continue
                dyn_id = str(item.get("id_str") or "")
                if not dyn_id:
                    continue
                if cur and dyn_id == cur:
                    break
                modules = item.get("modules") or {}
                author_mod = modules.get("module_author") or {}
                author = str(author_mod.get("name") or sub_name or f"UID {uid}")
                author_id = str(author_mod.get("mid") or uid)
                desc_text = str(((modules.get("module_dynamic") or {}).get("desc") or {}).get("text") or "")
                src_url = f"https://t.bilibili.com/{dyn_id}"
                for img_url in _extract_dynamic_images(item):
                    _append_candidate(
                        img_url=img_url,
                        author=author,
                        author_id=author_id,
                        src_url=src_url,
                        source_note=f"B站动态 {dyn_id}",
                        default_license_name="B站创作者公开动态（待号主确认授权）",
                        context_hint=desc_text[:200] or sub_name,
                    )
        elif target_kind == "article":
            cv_match = CV_RE.fullmatch(raw_url)
            if cv_match:
                cv_id = cv_match.group(1)
                if cur != f"cv:{cv_id}":
                    article = await _bili_get("/x/article/view", {"id": cv_id})
                    author_info = article.get("author") or {}
                    author = str(author_info.get("name") or sub_name or "B站专栏作者")
                    author_id = str(author_info.get("mid") or "")
                    src_url = f"https://www.bilibili.com/read/cv{cv_id}"
                    title = str(article.get("title") or sub_name)
                    for img_url in _extract_article_images(article):
                        _append_candidate(
                            img_url=img_url,
                            author=author,
                            author_id=author_id,
                            src_url=src_url,
                            source_note=f"B站专栏 cv{cv_id} · {title[:80]}",
                            default_license_name="B站创作者公开专栏（待号主确认授权）",
                            context_hint=title[:200],
                        )
                    new_cursor = f"cv:{cv_id}"
            else:
                uid = space_uid(raw_url)
                data = await _bili_get(
                    "/x/space/article", {"mid": uid, "pn": 1, "ps": 10, "sort": "publish_time"}, wbi=True
                )
                articles = data.get("articles") or []
                if articles and isinstance(articles[0], dict) and articles[0].get("id"):
                    new_cursor = str(articles[0]["id"])
                for art in articles:
                    if not isinstance(art, dict) or not art.get("id"):
                        continue
                    art_id = str(art["id"])
                    if cur and art_id == cur:
                        break
                    detail = await _bili_get("/x/article/view", {"id": art_id})
                    author_info = detail.get("author") or art.get("author") or {}
                    author = str(author_info.get("name") or sub_name or f"UID {uid}")
                    author_id = str(author_info.get("mid") or uid)
                    src_url = f"https://www.bilibili.com/read/cv{art_id}"
                    title = str(detail.get("title") or art.get("title") or sub_name)
                    imgs = _extract_article_images(detail) or [
                        u for u in (comment_image_url(x) for x in (art.get("image_urls") or ())) if u
                    ]
                    for img_url in imgs:
                        _append_candidate(
                            img_url=img_url,
                            author=author,
                            author_id=author_id,
                            src_url=src_url,
                            source_note=f"B站专栏 cv{art_id} · {title[:80]}",
                            default_license_name="B站创作者公开专栏（待号主确认授权）",
                            context_hint=title[:200],
                        )
        elif target_kind == "readlist":
            rl_match = RL_RE.fullmatch(raw_url)
            if not rl_match:
                raise ValueError("文集链接须为 rl{id} 或 bilibili.com/read/readlist/rl{id}")
            rl_id = rl_match.group(1)
            data = await _bili_get("/x/article/list/web/articles", {"id": rl_id})
            articles = data.get("articles") or []
            if articles and isinstance(articles[0], dict) and articles[0].get("id"):
                new_cursor = str(articles[0]["id"])
            for art in articles:
                if not isinstance(art, dict) or not art.get("id"):
                    continue
                art_id = str(art["id"])
                if cur and art_id == cur:
                    break
                detail = await _bili_get("/x/article/view", {"id": art_id})
                author_info = detail.get("author") or art.get("author") or {}
                author = str(author_info.get("name") or sub_name or "B站文集作者")
                author_id = str(author_info.get("mid") or "")
                src_url = f"https://www.bilibili.com/read/cv{art_id}"
                title = str(detail.get("title") or art.get("title") or sub_name)
                for img_url in _extract_article_images(detail):
                    _append_candidate(
                        img_url=img_url,
                        author=author,
                        author_id=author_id,
                        src_url=src_url,
                        source_note=f"B站文集 rl{rl_id} · cv{art_id}",
                        default_license_name="B站创作者公开文集（待号主确认授权）",
                        context_hint=title[:200],
                    )
        else:
            raise ValueError(f"不支持的 B 站二创同步类型：{target_kind}")

        return MemePullResult(items=candidates, next_cursor=new_cursor or cursor, has_more=False)
