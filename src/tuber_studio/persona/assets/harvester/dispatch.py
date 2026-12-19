"""Bind each acquisition to the registered source and its original evidence."""

from __future__ import annotations

import hashlib
from typing import Literal, get_args

from ....core.meme_plugins import MemeCandidate, MemeImageReader, MemePrivateScope, MemePullResult
from ....core.models import StrictModel
from ..memes import MAX_BYTES, MemeSource


class SourceEvidence(StrictModel):
    origin: Literal["pack", "subscription", "capture"] = "capture"
    plugin_id: str = ""
    private: MemePrivateScope | None = None
    license_name: str = ""
    auth_revision: int = 0
    passive: bool = False


def candidate_data(candidate: MemeCandidate) -> dict:
    extra = candidate.extra
    kind = extra.get("source_kind")
    if kind not in get_args(MemeSource.model_fields["kind"].annotation):
        kind = "external_channel_ingest"
    provenance = str(extra.get("provenance_url") or candidate.source_url)
    filename = str(extra.get("filename") or extra.get("relative_path") or "")
    return {
        "channel": kind,
        "source": {
            "kind": kind, "author": (candidate.author or candidate.source_plugin_id)[:300],
            "author_id": candidate.author_id[:120],
            "url": provenance[:2048] if provenance.startswith(("http://", "https://")) else "",
            "revision": str(extra.get("revision") or "")[:200],
            "note": str(extra.get("source_note") or candidate.external_ref)[:3000],
        },
        "license": {
            "name": candidate.license_name.strip()[:300] or "来源未声明许可",
            "url": candidate.license_url[:2048] if candidate.license_url.startswith(("http://", "https://")) else "",
            "note": str(extra.get("license_note") or "")[:5000],
        },
        "context_hint": str(extra.get("context_hint") or candidate.description or candidate.title or filename)[:600],
        "usage_scope": "interaction_only" if candidate.private else candidate.usage_scope,
        "filename_hint": filename, "image_url": candidate.source_url, "tag_mode": candidate.tag_mode,
        "source_title": candidate.title, "source_tags": candidate.raw_tags,
        "source_description": candidate.description,
    }


def check_integrity(candidate: MemeCandidate, content: bytes) -> None:
    if not isinstance(content, bytes) or not 0 < len(content) <= MAX_BYTES:
        raise ValueError("插件未提供有效范围内的图像字节")
    declared = str(candidate.extra.get("declared_sha256") or "").strip().lower()
    if declared and declared != hashlib.sha256(content).hexdigest():
        raise ValueError("图片与清单中声明的 SHA256 不一致")


def source_plugin(registry, capability):
    for meta in registry.list_meta():
        if capability in meta.capabilities and registry.is_enabled(meta.id):
            return registry.get(meta.id)
    raise ValueError(f"素材来源未启用或未注册（{capability}）")


async def pull_candidates(registry, plugin, cfg, *, cursor=None):
    async def pull():
        result = MemePullResult.model_validate(await plugin.pull(cfg, cursor=cursor))
        if any(c.source_plugin_id != plugin.meta.id for c in result.items):
            raise ValueError("候选来源与实际插件不一致")
        return result

    outcome = await registry.arun_isolated(plugin.meta.id, pull, timeout_seconds=120.0)
    if not outcome.ok:
        raise ValueError(outcome.error or "素材来源读取失败")
    return outcome.result


def push_candidates(registry, payload):
    for plugin in registry.enabled_plugins():
        if "comment_attachments" not in plugin.meta.capabilities:
            continue

        def normalize(source=plugin):
            items = MemePullResult(items=source.normalize_push(payload)).items
            if any(c.source_plugin_id != source.meta.id for c in items):
                raise ValueError("候选来源与实际插件不一致")
            return items

        outcome = registry.run_isolated(plugin.meta.id, normalize, timeout_seconds=None)
        if outcome.ok:
            yield from outcome.result


async def read_image(harvester, plugin_id: str, url: str) -> bytes:
    registry = harvester.source_registry
    plugin = registry.get(plugin_id)
    if plugin is None or not registry.is_enabled(plugin_id):
        raise ValueError("素材源已停用或未注册")

    async def read():
        if isinstance(plugin, MemeImageReader):
            content = await plugin.read_image(url, browsing=harvester.browsing, fetch_bytes=harvester._safe_fetch_bytes)
        else:
            content = (await harvester._safe_fetch_bytes(url, max_bytes=MAX_BYTES))["content"]
        if not isinstance(content, bytes) or not 0 < len(content) <= MAX_BYTES:
            raise ValueError("读取图片失败或文件超出大小上限")
        return content

    outcome = await registry.arun_isolated(plugin_id, read, timeout_seconds=120.0)
    if not outcome.ok:
        raise ValueError(outcome.error or "读取图片失败")
    return outcome.result


def counts(results):
    registered = sum(r["outcome"] == "registered" for r in results)
    inbox = sum(r["outcome"] == "inbox" for r in results)
    retry = sum(r["outcome"] == "pending_vision" for r in results)
    return {
        "processed": len(results), "accepted": registered + inbox, "skipped": len(results) - registered - inbox - retry,
        "auto_approved": registered, "added_inbox": inbox, "pending_vision": retry,
    }
