"""Pull-mode MemeSourcePlugin for remote JSON manifest packs with author & license preservation."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx

from .....core.meme_plugins import MemeCandidate, MemePullResult, TagMode
from .....core.plugins import PluginHealth, PluginMeta
from .github_tree import MAX_FEED_JSON_BYTES, _default_fetch_bytes, parse_public_https_url


class RemoteManifestSourcePlugin:
    """Pull-mode plugin for generic community JSON meme packs/manifests."""

    meta = PluginMeta(
        id="remote_manifest",
        domain="meme_source",
        name="远程图包清单",
        version="1.0.0",
        description="同步公开 HTTPS manifest.json 社区图包，保留作者与署名许可并支持 ETag/摘要增量跳过。",
        default_enabled=True,
        capabilities=["pull", "ssrf_safe", "etag", "digest_cursor"],
        origin="builtin",
    )
    mode = "pull"

    def __init__(self, *, fetch_bytes=None) -> None:
        self._fetch_bytes = fetch_bytes

    def health(self) -> PluginHealth:
        return PluginHealth(plugin_id=self.meta.id, domain="meme_source", enabled=True, status="ready")

    def normalize_push(self, payload: dict[str, Any]) -> list[MemeCandidate]:
        return []

    async def pull(self, source_cfg: dict[str, Any], *, cursor: str | None = None) -> MemePullResult:
        raw_url = str(source_cfg.get("url") or "").strip()
        parse_public_https_url(raw_url)
        fetch_bytes = source_cfg.get("fetch_bytes") or self._fetch_bytes or _default_fetch_bytes
        sub_name = str(source_cfg.get("name") or "remote_feed")
        default_tag_mode: TagMode = (
            source_cfg["tag_mode"]
            if source_cfg.get("tag_mode") in ("vlm_overwrite", "vlm_enrich", "trust_manifest")
            else "vlm_overwrite"
        )

        headers: dict[str, str] = {"Accept": "application/json"}
        if source_cfg.get("last_etag"):
            headers["If-None-Match"] = str(source_cfg["last_etag"])

        res = await fetch_bytes(raw_url, headers=headers, max_bytes=MAX_FEED_JSON_BYTES)
        meta_out = source_cfg.get("_meta")
        if isinstance(meta_out, dict):
            meta_out["etag"] = res.get("etag") or ""
            meta_out["not_modified"] = res["status_code"] == 304
        if res["status_code"] == 304:
            return MemePullResult(items=[], next_cursor=cursor, has_more=False)

        manifest_digest = hashlib.sha256(res["content"]).hexdigest()
        if cursor and cursor == manifest_digest:
            if isinstance(meta_out, dict):
                meta_out["not_modified"] = True
            return MemePullResult(items=[], next_cursor=manifest_digest, has_more=False)

        try:
            payload = json.loads(res["content"].decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise ValueError("远程订阅源返回的 JSON 无效") from None

        if isinstance(payload, list):
            entries, credits = payload, {}
        elif isinstance(payload, dict) and isinstance(payload.get("entries"), list):
            entries, credits = payload["entries"], payload.get("sources") or {}
        else:
            raise ValueError("manifest.json 格式须为条目数组或包含 entries 的对象")

        base_url = httpx.URL(res["url"])
        candidates: list[MemeCandidate] = []
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            raw_img = entry.get("url") or entry.get("download_url") or entry.get("path")
            if not isinstance(raw_img, str) or not raw_img.strip():
                continue
            resolved_url = str(base_url.join(raw_img.strip()))
            declared_sha = str(entry.get("sha256") or "")
            credit = credits.get(entry.get("credit"), {}) if isinstance(credits, dict) else {}
            author = str(
                (credit.get("author") if isinstance(credit, dict) else "")
                or entry.get("author")
                or sub_name
                or "remote_feed"
            )[:300]
            lic = (
                credit.get("license")
                if isinstance(credit, dict) and isinstance(credit.get("license"), dict)
                else entry.get("license")
            )
            if not isinstance(lic, dict) or not lic.get("name"):
                lic = {
                    "name": source_cfg.get("license_name") or f"{sub_name} (远程订阅)",
                    "url": source_cfg.get("license_url") or raw_url,
                    "note": source_cfg.get("license_note") or "",
                }
            src_url = str(entry.get("source") or resolved_url)
            if not src_url.startswith(("http://", "https://")):
                src_url = resolved_url
            entry_tag_mode = (
                entry.get("tag_mode")
                if entry.get("tag_mode") in ("vlm_overwrite", "vlm_enrich", "trust_manifest")
                else default_tag_mode
            )
            filename = str(entry.get("path") or Path(urlsplit(resolved_url).path).name)
            candidates.append(
                MemeCandidate(
                    source_plugin_id=self.meta.id,
                    source_url=resolved_url,
                    external_ref=declared_sha or resolved_url,
                    title=str(entry.get("title") or "")[:120],
                    raw_tags=[
                        str(t)[:40]
                        for t in (entry.get("tags") or ())
                        if isinstance(t, str) and t.strip()
                    ][:12],
                    description=str(entry.get("description") or "")[:400],
                    author=author,
                    author_id=str(entry.get("author_id") or "")[:120],
                    license_name=str(lic["name"])[:300],
                    license_url=str(lic.get("url") or "")[:2048],
                    usage_scope=(
                        "interaction_only" if entry.get("usage_scope") == "interaction_only" else "all_channels"
                    ),
                    tag_mode=entry_tag_mode,
                    extra={
                        "filename": filename,
                        "source_kind": "remote_feed",
                        "provenance_url": src_url[:2048],
                        "revision": str(
                            (credit.get("revision") if isinstance(credit, dict) else "")
                            or entry.get("revision")
                            or ""
                        )[:200],
                        "source_note": str(entry.get("note") or "")[:3000],
                        "license_note": str(lic.get("note") or "")[:5000],
                        "declared_sha256": declared_sha,
                        "manifest_entry": entry,
                        "etag": res.get("etag") or "",
                    },
                )
            )
        return MemePullResult(items=candidates, next_cursor=manifest_digest, has_more=False)
