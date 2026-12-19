"""Pull-mode MemeSourcePlugin for GitHub repositories via /git/trees recursive API (with /contents fallback)."""

from __future__ import annotations

import json
import re
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import quote

import httpx

from .....core.meme_plugins import MemeCandidate, MemePullResult, TagMode
from .....core.plugins import PluginHealth, PluginMeta
from ...memes import MAX_BYTES
from ..vlm_screener import (
    GITHUB_TREE_RE,
    MAX_FEED_JSON_BYTES,
    parse_public_https_url,
    safe_fetch_bytes,
)

IMAGE_EXTS = frozenset({".png", ".jpg", ".jpeg", ".gif", ".webp"})
GITHUB_REPO_RE = re.compile(r"^/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)/?$")
GITHUB_API_CONTENTS_RE = re.compile(r"^/repos/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)/contents(?:/(.*))?$")
GITHUB_API_TREE_RE = re.compile(r"^/repos/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)/git/trees/([^/]+)$")


def _parse_github_target(url: str) -> tuple[str, str, str, str, bool]:
    """Return (owner, repo, ref, subpath, is_explicit_contents_api)."""
    parsed = parse_public_https_url(url)
    host = (parsed.host or "").lower()
    if host == "api.github.com":
        if match := GITHUB_API_TREE_RE.fullmatch(parsed.path):
            owner, repo, ref = match.groups()
            return owner, repo.removesuffix(".git"), ref, "", False
        if match := GITHUB_API_CONTENTS_RE.fullmatch(parsed.path):
            owner, repo, subpath = match.groups()
            ref = parsed.params.get("ref") or "main"
            return owner, repo.removesuffix(".git"), ref, (subpath or "").strip("/"), True
        raise ValueError("GitHub API 链接须为 /repos/{owner}/{repo}/git/trees/{ref} 或 /contents")
    if host != "github.com":
        raise ValueError("GitHub 目录链接须为 github.com/{owner}/{repo}/tree/{ref}/{path}")
    if match := GITHUB_TREE_RE.fullmatch(parsed.path):
        owner, repo, ref, subpath = match.groups()
        return owner, repo.removesuffix(".git"), ref, (subpath or "").strip("/"), False
    if match := GITHUB_REPO_RE.fullmatch(parsed.path):
        owner, repo = match.groups()
        return owner, repo.removesuffix(".git"), "main", "", False
    raise ValueError("GitHub 目录链接须为 github.com/{owner}/{repo}/tree/{ref}/{path}")


async def _default_fetch_bytes(
    raw_url: str, *, headers: dict[str, str] | None = None, max_bytes: int = MAX_FEED_JSON_BYTES
) -> dict[str, Any]:
    return await safe_fetch_bytes(raw_url, headers=headers, max_bytes=max_bytes)


class GitHubTreeSourcePlugin:
    """Pull-mode plugin syncing nested GitHub directories via /git/trees recursive API."""

    meta = PluginMeta(
        id="github_tree",
        domain="meme_source",
        name="GitHub 仓库目录",
        version="1.0.0",
        description="通过 GitHub /git/trees 递归接口与增量 SHA 游标同步仓库多级目录图片。",
        default_enabled=True,
        capabilities=["subscription:github_dir", "pull", "ssrf_safe", "recursive_tree", "incremental_sha_cursor", "etag"],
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
        owner, repo, ref, subpath, explicit_contents = _parse_github_target(raw_url)
        fetch_bytes = source_cfg.get("fetch_bytes") or self._fetch_bytes or _default_fetch_bytes
        sub_name = str(source_cfg.get("name") or f"{owner}/{repo}")
        tag_mode: TagMode = (
            source_cfg["tag_mode"]
            if source_cfg.get("tag_mode") in ("vlm_overwrite", "vlm_enrich", "trust_manifest")
            else "vlm_overwrite"
        )
        license_name = str(source_cfg.get("license_name") or "")[:300]
        license_url = str(source_cfg.get("license_url") or raw_url)[:2048]
        license_note = str(source_cfg.get("license_note") or "")[:3000]

        headers: dict[str, str] = {"Accept": "application/vnd.github+json"}
        if source_cfg.get("last_etag"):
            headers["If-None-Match"] = str(source_cfg["last_etag"])

        tree_api_url = (
            f"https://api.github.com/repos/{owner}/{repo}/git/trees/{quote(ref, safe='')}?recursive=1"
        )
        contents_api_url = f"https://api.github.com/repos/{owner}/{repo}/contents"
        if subpath:
            contents_api_url += f"/{subpath}"
        contents_api_url += f"?ref={ref}"

        res: dict[str, Any] | None = None
        used_contents_fallback = explicit_contents
        if not explicit_contents:
            try:
                res = await fetch_bytes(tree_api_url, headers=headers, max_bytes=MAX_FEED_JSON_BYTES)
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code != 404:
                    raise
                used_contents_fallback = True
        if used_contents_fallback:
            res = await fetch_bytes(contents_api_url, headers=headers, max_bytes=MAX_FEED_JSON_BYTES)

        assert res is not None
        meta_out = source_cfg.get("_meta")
        if isinstance(meta_out, dict):
            meta_out["etag"] = res.get("etag") or ""
            meta_out["not_modified"] = res["status_code"] == 304
        if res["status_code"] == 304:
            return MemePullResult(
                items=[],
                next_cursor=cursor,
                has_more=False,
            )

        try:
            payload = json.loads(res["content"].decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise ValueError("远程订阅源返回的 JSON 无效") from None

        prev_tree_sha = ""
        prev_blobs: dict[str, str] = {}
        if cursor:
            try:
                parsed_cur = json.loads(cursor)
                if isinstance(parsed_cur, dict):
                    if "blobs" in parsed_cur and isinstance(parsed_cur["blobs"], dict):
                        prev_tree_sha = str(parsed_cur.get("tree_sha") or "")
                        prev_blobs = {str(k): str(v) for k, v in parsed_cur["blobs"].items()}
                    else:
                        prev_blobs = {str(k): str(v) for k, v in parsed_cur.items()}
            except ValueError:
                prev_blobs = {}

        candidates: list[MemeCandidate] = []
        current_blobs: dict[str, str] = {}
        tree_sha = ""

        if isinstance(payload, dict) and isinstance(payload.get("tree"), list):
            tree_sha = str(payload.get("sha") or "")
            if tree_sha and prev_tree_sha == tree_sha:
                if isinstance(meta_out, dict):
                    meta_out["not_modified"] = True
                return MemePullResult(items=[], next_cursor=cursor, has_more=False)
            prefix = f"{subpath}/" if subpath else ""
            for entry in payload["tree"]:
                if not isinstance(entry, dict) or entry.get("type") != "blob":
                    continue
                blob_path = str(entry.get("path") or "").lstrip("/")
                if prefix and not blob_path.startswith(prefix):
                    continue
                if PurePosixPath(blob_path).suffix.lower() not in IMAGE_EXTS:
                    continue
                size = entry.get("size")
                if type(size) is int and size > MAX_BYTES:
                    continue
                blob_sha = str(entry.get("sha") or "")
                current_blobs[blob_path] = blob_sha
                if blob_sha and prev_blobs.get(blob_path) == blob_sha:
                    continue
                encoded_path = "/".join(quote(seg, safe="") for seg in blob_path.split("/"))
                download_url = f"https://raw.githubusercontent.com/{owner}/{repo}/{quote(ref, safe='')}/{encoded_path}"
                html_url = f"https://github.com/{owner}/{repo}/blob/{quote(ref, safe='')}/{encoded_path}"
                filename = Path(blob_path).name
                candidates.append(
                    MemeCandidate(
                        source_plugin_id=self.meta.id,
                        source_url=download_url,
                        external_ref=blob_sha[:40] or blob_path,
                        title="",
                        author=sub_name[:300],
                        license_name=license_name,
                        license_url=license_url,
                        usage_scope="all_channels",
                        tag_mode=tag_mode,
                        extra={
                            "filename": filename,
                            "relative_path": blob_path,
                            "source_kind": "remote_feed",
                            "provenance_url": html_url[:2048],
                            "revision": blob_sha[:40],
                            "source_note": f"GitHub 目录同步：{blob_path}",
                            "license_note": license_note,
                            "etag": res.get("etag") or "",
                        },
                    )
                )
            new_cursor = json.dumps({"tree_sha": tree_sha, "blobs": current_blobs}, sort_keys=True)
            return MemePullResult(items=candidates, next_cursor=new_cursor, has_more=False)

        if not isinstance(payload, list):
            raise ValueError("GitHub 目录 API 应返回树对象或文件列表")

        for entry in payload:
            if not isinstance(entry, dict) or entry.get("type") != "file":
                continue
            name = str(entry.get("name") or "")
            if Path(name).suffix.lower() not in IMAGE_EXTS:
                continue
            size = entry.get("size")
            if type(size) is int and size > MAX_BYTES:
                continue
            download_url = entry.get("download_url")
            if not isinstance(download_url, str) or not download_url:
                continue
            blob_sha = str(entry.get("sha") or "")
            current_blobs[name] = blob_sha
            if blob_sha and prev_blobs.get(name) == blob_sha:
                continue
            candidates.append(
                MemeCandidate(
                    source_plugin_id=self.meta.id,
                    source_url=download_url,
                    external_ref=blob_sha[:40] or name,
                    title="",
                    author=sub_name[:300],
                    license_name=license_name,
                    license_url=license_url,
                    usage_scope="all_channels",
                    tag_mode=tag_mode,
                    extra={
                        "filename": name,
                        "source_kind": "remote_feed",
                        "provenance_url": str(entry.get("html_url") or raw_url)[:2048],
                        "revision": blob_sha[:40],
                        "source_note": f"GitHub 目录同步：{name}",
                        "license_note": license_note,
                        "etag": res.get("etag") or "",
                    },
                )
            )
        new_cursor = json.dumps(current_blobs, sort_keys=True)
        if not candidates and current_blobs == prev_blobs and prev_blobs and isinstance(meta_out, dict):
            meta_out["not_modified"] = True
        return MemePullResult(items=candidates, next_cursor=new_cursor, has_more=False)
