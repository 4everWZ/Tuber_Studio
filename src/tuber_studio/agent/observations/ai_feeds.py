"""Curated official AI release feed collector (Atom/RSS/JSON) with poll cooldown & noise filter."""

from __future__ import annotations

import asyncio
import inspect
import json
import re
import time
from collections.abc import Callable
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from xml.etree import ElementTree

import httpx

from ...core.config import ROOT
from ...core.models import content_hash
from ...core.observations import ObservationContext, ObservationItem
from ...core.plugins import PluginHealth, PluginMeta
from ...infra.web_client.fetch import MAX_DOWNLOAD, REDIRECTS, public_https_address, source_url
from ...persona.memory.observations import ObservationLedger, observation_policy

_DEFAULT_FEEDS_PATH = ROOT / "config" / "official_ai_feeds.json"
_FETCH_TIMEOUT = 5.0
_ATOM_NS = {"atom": "http://www.w3.org/2005/Atom"}
_ALLOWED_FEED_MIMES = {
    "application/atom+xml",
    "application/rss+xml",
    "application/xml",
    "text/xml",
    "application/json",
    "text/plain",
    "text/html",
}


class _StripHTML(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self._parts: list[str] = []

    def handle_data(self, data: str) -> None:
        if data.strip():
            self._parts.append(data.strip())

    def text(self) -> str:
        return " ".join(" ".join(self._parts).split())


def _clean_html_text(raw: str) -> str:
    parser = _StripHTML()
    parser.feed(str(raw or ""))
    parser.close()
    return parser.text()


def _parse_timestamp(raw: str | None, fallback: float) -> float:
    text = str(raw or "").strip()
    if not text:
        return fallback
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt.timestamp()
    except ValueError:
        pass
    try:
        dt = parsedate_to_datetime(text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt.timestamp()
    except (ValueError, OverflowError, TypeError):
        return fallback


async def _ssrf_safe_fetch_feed(url: str) -> str:
    current = source_url(url)
    async with (
        asyncio.timeout(_FETCH_TIMEOUT),
        httpx.AsyncClient(
            trust_env=False,
            follow_redirects=False,
            limits=httpx.Limits(max_keepalive_connections=0),
        ) as client,
    ):
        for _ in range(3):
            host, address = await public_https_address(current)
            target = current.copy_with(host=address)
            client.cookies.clear()
            async with client.stream(
                "GET",
                target,
                headers={
                    "Host": f"[{host}]" if ":" in host else host,
                    "Accept": "application/atom+xml, application/rss+xml, application/xml, application/json, text/xml",
                    "Accept-Encoding": "gzip, deflate, identity",
                    "User-Agent": "TuberStudio-FeedObserver/1.0",
                },
                extensions={"sni_hostname": host},
            ) as response:
                if response.status_code in REDIRECTS and (location := response.headers.get("location")):
                    current = source_url(current.join(location))
                    continue
                response.raise_for_status()
                media = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
                if media and media not in _ALLOWED_FEED_MIMES:
                    raise ValueError(f"Unsupported feed media type: {media}")
                raw = bytearray()
                async for chunk in response.aiter_bytes(chunk_size=8192):
                    remaining = MAX_DOWNLOAD - len(raw)
                    raw.extend(chunk[:remaining])
                    if len(chunk) > remaining:
                        break
                return raw.decode(response.encoding or "utf-8", errors="replace")
    raise ValueError("Feed redirect limit exceeded")


def parse_feed_entries(
    raw_payload: str | bytes | dict[str, Any] | list[Any], *, fallback_ts: float
) -> list[dict[str, Any]]:
    """Parse Atom, RSS, or JSON release feeds into normalized entry dicts."""
    if isinstance(raw_payload, (dict, list)):
        data = raw_payload
        entries_raw = (
            data
            if isinstance(data, list)
            else (data.get("entries") or data.get("items") or data.get("releases") or [])
        )
        return _normalize_json_entries(entries_raw, fallback_ts=fallback_ts)

    text = (
        raw_payload.decode("utf-8", errors="replace")
        if isinstance(raw_payload, bytes)
        else str(raw_payload or "")
    )
    stripped = text.lstrip()
    if not stripped:
        return []
    if stripped.startswith(("{", "[")):
        data = json.loads(stripped)
        entries_raw = (
            data
            if isinstance(data, list)
            else (data.get("entries") or data.get("items") or data.get("releases") or [])
        )
        return _normalize_json_entries(entries_raw, fallback_ts=fallback_ts)

    if re.search(r"<!\s*(?:DOCTYPE|ENTITY)\b", stripped, re.I):
        raise ValueError("Unsafe XML feed declarations are rejected")

    root = ElementTree.fromstring(stripped)
    entries: list[dict[str, Any]] = []
    # Atom feed (<feed xmlns="http://www.w3.org/2005/Atom"> or unnamespaced <feed>)
    atom_entries = root.findall("atom:entry", _ATOM_NS) or root.findall("entry")
    if atom_entries:
        for entry in atom_entries:
            title = (entry.findtext("atom:title", "", _ATOM_NS) or entry.findtext("title", "")).strip()
            entry_id = (entry.findtext("atom:id", "", _ATOM_NS) or entry.findtext("id", "")).strip()
            updated = (
                entry.findtext("atom:published", "", _ATOM_NS)
                or entry.findtext("atom:updated", "", _ATOM_NS)
                or entry.findtext("published", "")
                or entry.findtext("updated", "")
            )
            summary = (
                entry.findtext("atom:summary", "", _ATOM_NS)
                or entry.findtext("atom:content", "", _ATOM_NS)
                or entry.findtext("summary", "")
                or entry.findtext("content", "")
            )
            link_url = ""
            for link_el in entry.findall("atom:link", _ATOM_NS) or entry.findall("link"):
                href = (link_el.attrib.get("href") or "").strip()
                rel = (link_el.attrib.get("rel") or "alternate").strip()
                if href and rel == "alternate":
                    link_url = href
                    break
                if href and not link_url:
                    link_url = href
            entries.append(
                {
                    "id": entry_id or link_url or title,
                    "title": _clean_html_text(title),
                    "url": link_url,
                    "summary": _clean_html_text(summary),
                    "published_at": _parse_timestamp(updated, fallback_ts),
                }
            )
        return entries

    # RSS 2.0 (<rss><channel><item>...)
    for item in root.findall("./channel/item"):
        title = (item.findtext("title") or "").strip()
        guid = (item.findtext("guid") or "").strip()
        link = (item.findtext("link") or "").strip()
        desc = (item.findtext("description") or "").strip()
        pub_date = (item.findtext("pubDate") or "").strip()
        entries.append(
            {
                "id": guid or link or title,
                "title": _clean_html_text(title),
                "url": link,
                "summary": _clean_html_text(desc),
                "published_at": _parse_timestamp(pub_date, fallback_ts),
            }
        )
    return entries


def _normalize_json_entries(entries_raw: Any, *, fallback_ts: float) -> list[dict[str, Any]]:
    if not isinstance(entries_raw, list):
        return []
    out: list[dict[str, Any]] = []
    for entry in entries_raw:
        if not isinstance(entry, dict):
            continue
        if entry.get("prerelease") or entry.get("draft"):
            continue
        title = _clean_html_text(str(entry.get("title") or entry.get("name") or entry.get("tag_name") or ""))
        url = str(entry.get("url") or entry.get("html_url") or entry.get("link") or "").strip()
        entry_id = str(entry.get("id") or entry.get("tag_name") or url or title).strip()
        summary = _clean_html_text(
            str(entry.get("summary") or entry.get("body") or entry.get("description") or "")
        )
        published = entry.get("published_at") or entry.get("created_at") or entry.get("updated_at")
        out.append(
            {
                "id": entry_id,
                "title": title,
                "url": url,
                "summary": summary,
                "published_at": _parse_timestamp(str(published or ""), fallback_ts),
            }
        )
    return out


class AIFeedsPlugin:
    """Polls whitelisted official AI release feeds on cooldown and stores silent_store observations."""

    meta = PluginMeta(
        id="ai_feeds",
        domain="observation",
        name="AI 前沿官方发布源",
        description="按白名单与冷却周期读取主流 AI 官方发布 Atom/RSS/JSON，过滤补丁噪音后静默入库。",
        default_enabled=True,
        capabilities=["official_release", "atom_rss_json"],
        origin="builtin",
    )

    def __init__(
        self,
        *,
        ledger: ObservationLedger | None = None,
        store: Any = None,
        feeds_path: Path | None = None,
        fetch_fn: Callable[[str], Any] | None = None,
    ) -> None:
        self._store = store if store is not None else getattr(ledger, "store", None)
        self._ledger = (
            ledger
            if ledger is not None
            else (ObservationLedger(self._store) if self._store is not None else None)
        )
        self._feeds_path = feeds_path or _DEFAULT_FEEDS_PATH
        self._fetch_fn = fetch_fn
        self._last_error: str | None = None

    def _load_config(self) -> dict[str, Any]:
        if not self._feeds_path.is_file():
            return {"major_keywords": [], "exclude_patterns": [], "feeds": []}
        data = json.loads(self._feeds_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {"major_keywords": [], "exclude_patterns": [], "feeds": []}

    @staticmethod
    def _is_noise(title: str, url: str, exclude_patterns: list[re.Pattern[str]]) -> bool:
        haystack = f"{title} {url}"
        return any(pattern.search(haystack) for pattern in exclude_patterns)

    @staticmethod
    def _score_relevance(title: str, summary: str, base: float, major_keywords: list[str]) -> float:
        haystack = f"{title} {summary}".casefold()
        score = float(base)
        if any(kw.casefold() in haystack for kw in major_keywords):
            score += 0.12
        if re.search(r"\bv?\d+\.0(?:\.0)?\b", title, re.I):
            score += 0.08
        return round(max(0.0, min(1.0, score)), 4)

    async def collect(self, ctx: ObservationContext) -> list[ObservationItem]:
        policy = observation_policy(self._store)
        if not policy.enabled or not policy.ai_feeds_enabled:
            return []

        config = self._load_config()
        feeds = [f for f in (config.get("feeds") or ()) if isinstance(f, dict) and f.get("url")]
        if not feeds:
            return []

        scope_key = (
            f"{ctx.character_id}:{ctx.account_id}" if (ctx.character_id or ctx.account_id) else "global"
        )
        cooldown_seconds = float(policy.ai_feeds_poll_hours) * 3600.0
        force_poll = bool(ctx.config.get("force_poll"))
        if self._ledger is not None and not force_poll:
            cursor = self._ledger.get_cursor(self.meta.id, scope_key)
            last_poll = float(cursor.get("last_poll_at") or 0.0)
            if last_poll > 0 and (ctx.now_ts - last_poll) < cooldown_seconds:
                return []

        major_keywords = [str(k) for k in (config.get("major_keywords") or ()) if str(k).strip()]
        exclude_patterns = [
            re.compile(str(p), re.I) for p in (config.get("exclude_patterns") or ()) if str(p).strip()
        ]

        items: list[ObservationItem] = []
        feed_errors: list[str] = []
        for feed in feeds:
            feed_id = str(feed.get("id") or "official_feed").strip()
            vendor = str(feed.get("vendor") or feed.get("name") or feed_id).strip()
            feed_url = str(feed["url"]).strip()
            base_rel = float(feed.get("base_relevance", 0.65))
            tags = [str(t).strip() for t in (feed.get("tags") or ()) if str(t).strip()][:8]
            try:
                if self._fetch_fn is not None:
                    raw = self._fetch_fn(feed_url)
                    if inspect.isawaitable(raw):
                        raw = await raw
                else:
                    raw = await _ssrf_safe_fetch_feed(feed_url)
                entries = parse_feed_entries(raw, fallback_ts=ctx.now_ts)
            except Exception as exc:
                feed_errors.append(f"{feed_id}: {type(exc).__name__}")
                continue

            for entry in entries:
                title_raw = str(entry.get("title") or "").strip()
                entry_url = str(entry.get("url") or feed_url).strip()
                if not title_raw or self._is_noise(title_raw, entry_url, exclude_patterns):
                    continue
                summary = str(entry.get("summary") or "").strip()
                title = f"{vendor}: {title_raw}"[:120]
                excerpt = summary[:320] if summary else title_raw
                plain_fact = f"{vendor} 官方发布了「{title_raw}」：{excerpt}"[:600]
                entry_id = str(entry.get("id") or entry_url or title_raw).strip()
                dedup_key = f"official_release:{feed_id}:{content_hash(entry_id)[:24]}"
                relevance = self._score_relevance(title_raw, summary, base_rel, major_keywords)
                items.append(
                    ObservationItem(
                        id=f"ai_feed:{content_hash([scope_key, dedup_key])[:24]}",
                        source_plugin_id=self.meta.id,
                        kind="official_release",
                        scope="public",
                        fictional=False,
                        title=title,
                        plain_fact=plain_fact,
                        evidence={
                            "feed_id": feed_id,
                            "vendor": vendor,
                            "url": entry_url,
                            "entry_id": entry_id[:160],
                            "published_at": float(entry.get("published_at") or ctx.now_ts),
                        },
                        self_relevance=relevance,
                        novelty=0.82,
                        surface_policy="silent_store",
                        dedup_key=dedup_key,
                        occurred_at=float(entry.get("published_at") or ctx.now_ts),
                        observed_at=ctx.now_ts,
                        character_id=ctx.character_id,
                        account_id=ctx.account_id,
                        tags=tags,
                    )
                )

        if self._ledger is not None:
            self._ledger.set_cursor(
                self.meta.id,
                scope_key,
                {"last_poll_at": ctx.now_ts, "feed_count": len(feeds)},
                updated_at=ctx.now_ts,
            )
        self._last_error = "; ".join(feed_errors) if feed_errors else None
        return items

    def health(self) -> PluginHealth:
        return PluginHealth(
            plugin_id=self.meta.id,
            domain="observation",
            enabled=True,
            status="degraded" if self._last_error else "ready",
            reason="feed_fetch_partial_failure" if self._last_error else "",
            last_error=self._last_error,
            checked_at=time.time(),
        )
