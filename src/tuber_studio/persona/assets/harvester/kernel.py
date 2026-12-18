"""Core meme harvester orchestrator: dedup, inbox CRUD, queue, plugin dispatch, and artifact promotion."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import time
from pathlib import Path
from typing import Any, Literal
from uuid import uuid4

from pydantic import Field

from ....core.meme_plugins import MemeCandidate, MemePullResult, MemeSourcePlugin, MemeStyle, TagMode
from ....core.models import StrictModel
from ....core.plugins import PluginRegistry
from ....core.validation import linked
from ....infra.media.creative_space import budget
from ....infra.platforms.bilibili.comment_materials import comment_image_url
from ..meme_dhash import compute_dhash, dhash_matches
from ..memes import INTERACTION_LABEL_FIELDS, MAX_BYTES, MemeCatalog, MemeLabels, MemeLicense, MemeSource
from .sources import register_builtin_meme_source_plugins
from .vlm_screener import (
    VISION_PASS_CONFIDENCE,
    _clean_title,
    _filename_title,
    _normalize_meme_style,
    classify_meme_with_vlm,
    ensure_harvester_tables,
    format_inbox_row,
    format_source_row,
    has_trusted_manifest_metadata,
    labels_from_manifest_entry,
    promote_generated_artifact,
    safe_fetch_bytes,
    validate_subscription_create,
    validate_subscription_patch,
)

DISCARD_TTL_SECONDS, MAX_QUEUE_ROWS, SYNC_TICK_SECONDS = 7 * 86400, 128, 15 * 60
INBOX_BLOB_RE = re.compile(r"^[a-f0-9]{64}\.(gif|png|jpg|webp)$", re.IGNORECASE)
PENDING_BLOB_RE = re.compile(r"^\.pending-[a-z0-9_-]{1,64}$", re.IGNORECASE)
IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".webp"}
HARVESTER_CONFIG_KEY = "meme_harvester_config"
DEFAULT_HARVESTER_CONFIG = {"comment_harvest_enabled": True, "default_sync_interval_hours": 12}

_SOURCE_KIND_MAP = {
    "local_pack": "local_pack", "github_tree": "remote_feed", "remote_manifest": "remote_feed",
    "remote_feed": "remote_feed", "bilibili_creator": "bilibili_creator",
    "bilibili_comments": "bilibili_comment", "bilibili_comment": "bilibili_comment", "generated": "generated",
}
_VALID_SOURCE_KINDS = frozenset({
    "existing_user_assets", "user_upload", "licensed_pack", "generated",
    "remote_feed", "bilibili_comment", "bilibili_creator", "local_pack", "external_channel_ingest",
})


class HarvesterConfigUpdate(StrictModel):
    comment_harvest_enabled: bool | None = None
    default_sync_interval_hours: int | None = Field(default=None, ge=1, le=168)
    meme_inbox_limit_mib: int | None = Field(default=None, ge=0, le=8192)
    meme_inbox_max_items: int | None = Field(default=None, ge=0, le=10000)


class MemeHarvester:
    """Plugin-dispatched multi-channel meme harvester, pragmatic VLM screener, and inbox manager."""

    def __init__(
        self, settings, store, *, catalog: MemeCatalog, cache=None, runtime=None, visual_provider=None,
        browsing=None, http_client_factory=None, source_registry: PluginRegistry[MemeSourcePlugin] | None = None,
    ):
        self.settings, self.store, self.catalog = settings, store, catalog
        self.cache, self.runtime = cache, runtime
        self._visual_provider, self._browsing, self._http_client_factory = visual_provider, browsing, http_client_factory
        self._source_registry = self._resolve_source_registry(source_registry)
        self.inbox_dir = settings.runtime / "meme_inbox"
        self._safe_inbox_dir()
        self._inbox_lock, self._sync_lock = asyncio.Lock(), asyncio.Lock()
        self._worker: asyncio.Task | None = None
        self._wakeup, self._closed = asyncio.Event(), False
        self._init_tables()

    def _resolve_source_registry(
        self, explicit: PluginRegistry[MemeSourcePlugin] | None
    ) -> PluginRegistry[MemeSourcePlugin]:
        if explicit is not None:
            return explicit
        hub = getattr(self.runtime, "plugins", None) if self.runtime is not None else None
        if hub is not None and callable(getattr(hub, "get_registry", None)):
            reg = hub.get_registry("meme_source")
            if isinstance(reg, PluginRegistry):
                return reg
        reg = PluginRegistry("meme_source", store=self.store)
        register_builtin_meme_source_plugins(reg, browsing_provider=lambda: self.browsing)
        return reg

    @property
    def source_registry(self) -> PluginRegistry[MemeSourcePlugin]:
        return self._source_registry

    def _init_tables(self) -> None:
        ensure_harvester_tables(self.store)

    def _safe_inbox_dir(self) -> None:
        if linked(self.inbox_dir):
            raise ValueError("表情收件箱目录不能使用链接")
        self.inbox_dir.mkdir(exist_ok=True)
        if not self.inbox_dir.resolve().is_relative_to(self.settings.runtime.resolve()):
            raise ValueError("表情收件箱目录路径越界")

    @property
    def visual_provider(self):
        if self._visual_provider is not None:
            return self._visual_provider
        if self.runtime is not None:
            vp = getattr(self.runtime, "visual_provider", None)
            if vp is not None:
                return vp
            browsing = self.browsing
            if browsing is not None:
                return getattr(browsing, "visual_provider", None)
        return None

    @property
    def browsing(self):
        if self._browsing is not None:
            return self._browsing
        return getattr(self.runtime, "browsing", None) if self.runtime is not None else None

    def get_config(self) -> dict:
        stored = self.store.get(HARVESTER_CONFIG_KEY)
        cfg = dict(DEFAULT_HARVESTER_CONFIG)
        if isinstance(stored, dict):
            cfg["comment_harvest_enabled"] = bool(stored.get("comment_harvest_enabled", True))
            hours = stored.get("default_sync_interval_hours")
            if type(hours) is int and 1 <= hours <= 168:
                cfg["default_sync_interval_hours"] = hours
        return cfg

    def full_config(self) -> dict:
        cfg = self.get_config()
        if self.cache is not None:
            policy = self.cache.policy()
            cfg["meme_inbox_limit_mib"] = policy.get("meme_inbox_limit_mib", 512)
            cfg["meme_inbox_max_items"] = policy.get("meme_inbox_max_items", 200)
        return cfg

    async def update_config(self, patch: dict) -> dict:
        data = HarvesterConfigUpdate.model_validate(patch)
        cfg = self.get_config()
        if data.comment_harvest_enabled is not None:
            cfg["comment_harvest_enabled"] = data.comment_harvest_enabled
        if data.default_sync_interval_hours is not None:
            cfg["default_sync_interval_hours"] = data.default_sync_interval_hours
        self.store.set(HARVESTER_CONFIG_KEY, cfg)
        cache_patch = {}
        if data.meme_inbox_limit_mib is not None:
            cache_patch["meme_inbox_limit_mib"] = data.meme_inbox_limit_mib
        if data.meme_inbox_max_items is not None:
            cache_patch["meme_inbox_max_items"] = data.meme_inbox_max_items
        if cache_patch and self.cache is not None:
            await self.cache.configure(cache_patch)
        return self.full_config()

    def _is_known_duplicate_or_discarded(self, sha256: str, dhash: str = "") -> str | None:
        if self.catalog.find_duplicate(sha256, dhash):
            return "duplicate_catalog"
        if self.catalog.is_rejected(sha256, dhash):
            return "rejected_blacklist"
        for row in self.store.all("SELECT sha256, dhash FROM meme_inbox WHERE status='pending'"):
            if row["sha256"] == sha256 or (dhash and row["dhash"] and dhash_matches(dhash, row["dhash"])):
                return "duplicate_inbox"
        now = time.time()
        self.store.execute("DELETE FROM meme_discard_cache WHERE expires_at<=?", (now,))
        for row in self.store.all("SELECT sha256, dhash FROM meme_discard_cache WHERE expires_at>?", (now,)):
            if row["sha256"] == sha256 or (dhash and row["dhash"] and dhash_matches(dhash, row["dhash"])):
                return "discard_cache"
        return None

    async def screen_stage1(self, content: bytes, *, mime_type: str | None = None) -> dict:
        """Stage 1 screening: magic bytes, native decode, bounds, dHash, and dual dedup."""
        try:
            info = await self.catalog.inspector.inspect(content, mime=mime_type)
        except ValueError as err:
            return {"accepted": False, "reason": "invalid_image", "detail": str(err)}
        w, h = info["width"], info["height"]
        if min(w, h) < 64 or max(w, h) < 96 or max(w / h, h / w) > 3.2:
            return {"accepted": False, "reason": "dimension_filtered",
                    "detail": f"图片尺寸或比例不符合表情要求 ({w}x{h})"}
        sha256 = hashlib.sha256(content).hexdigest()
        dhash = compute_dhash(content)
        dup_reason = self._is_known_duplicate_or_discarded(sha256, dhash)
        if dup_reason is not None:
            return {"accepted": False, "reason": dup_reason, "sha256": sha256, "dhash": dhash}
        ext = info.pop("extension")
        return {"accepted": True, "sha256": sha256, "dhash": dhash, "extension": ext,
                "image_info": info, "bytes": len(content)}

    def _write_blob_atomic(self, target: Path, content: bytes, *, check_sha256: str | None = None) -> None:
        if linked(target):
            raise ValueError("缓存图片路径不能使用链接")
        if check_sha256 and target.exists():
            if hashlib.sha256(target.read_bytes()).hexdigest() != check_sha256:
                raise ValueError("已有同名收件箱图片完整性异常")
            return
        tmp = self.inbox_dir / (".tmp-" + uuid4().hex)
        try:
            with budget(self.cache, len(content), purpose="meme_inbox"):
                with tmp.open("xb") as handle:
                    handle.write(content)
                tmp.replace(target)
        finally:
            tmp.unlink(missing_ok=True)

    def _write_inbox_blob(self, sha256: str, ext: str, content: bytes) -> str:
        self._safe_inbox_dir()
        blob_name = f"{sha256}.{ext}"
        if not INBOX_BLOB_RE.fullmatch(blob_name):
            raise ValueError("收件箱文件名无效")
        target = self.inbox_dir / blob_name
        self._write_blob_atomic(target, content, check_sha256=sha256)
        if self.cache is not None:
            self.cache.touch(target)
        return blob_name

    def _write_pending_blob(self, queue_id: str, content: bytes) -> str:
        self._safe_inbox_dir()
        name = f".pending-{queue_id}"
        if not PENDING_BLOB_RE.fullmatch(name):
            raise ValueError("待处理缓存文件名无效")
        if len(content) > MAX_BYTES:
            raise ValueError("待处理图片超过大小上限")
        self._write_blob_atomic(self.inbox_dir / name, content)
        return name

    def _remove_pending_blob(self, name: str) -> None:
        if name and PENDING_BLOB_RE.fullmatch(name):
            path = self.inbox_dir / name
            if not linked(path):
                path.unlink(missing_ok=True)

    def _insert_inbox_item(self, *, sha256: str, dhash: str, blob_name: str, size: int, image_info: dict,
                           title: str, emotions: list[str], tags: list[str], description: str,
                           caption_text: str = "", usage_triggers: list[str] | None = None,
                           interaction_labels: dict | None = None,
                           meme_style: MemeStyle = "chibi_reaction", usage_scope: str, confidence: float,
                           ai_tagged: int, source: dict, license: dict, subscription_id: str) -> dict:
        item_id, now = "inbox_" + uuid4().hex[:16], time.time()
        with self.store.db:
            self.store.db.execute(
                "INSERT INTO meme_inbox(item_id, sha256, dhash, blob_name, bytes, image_info, title, emotions, "
                "tags, description, caption_text, usage_triggers, meme_style, usage_scope, confidence, ai_tagged, "
                "source, license, subscription_id, status, created_at, interaction_labels) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (item_id, sha256, dhash, blob_name, size, json.dumps(image_info, ensure_ascii=False), title,
                 json.dumps(emotions, ensure_ascii=False), json.dumps(tags, ensure_ascii=False), description,
                 caption_text, json.dumps(list(usage_triggers or ()), ensure_ascii=False), meme_style, usage_scope,
                 float(confidence), int(ai_tagged), json.dumps(source, ensure_ascii=False),
                 json.dumps(license, ensure_ascii=False), subscription_id, "pending", now,
                 json.dumps(interaction_labels or {}, ensure_ascii=False)),
            )
        if self.cache is not None:
            try:
                self.cache.enforce("meme_inbox")
            except ValueError:
                pass
        row = self.store.one("SELECT * FROM meme_inbox WHERE item_id=?", (item_id,))
        return self._format_inbox_row(row) if row else {"item_id": item_id, "evicted": True}

    def _upsert_discard_cache(self, sha256: str, dhash: str, reason: str) -> None:
        with self.store.db:
            self.store.db.execute(
                "INSERT INTO meme_discard_cache(sha256, dhash, reason, expires_at) VALUES(?,?,?,?) "
                "ON CONFLICT(sha256) DO UPDATE SET dhash=excluded.dhash, reason=excluded.reason, expires_at=excluded.expires_at",
                (sha256, dhash, str(reason)[:200], time.time() + DISCARD_TTL_SECONDS),
            )

    def _queue_pending_vision(self, *, queue_id: str | None, channel: str, image_url: str, content: bytes,
                              source: dict, license: dict, subscription_id: str, auto_approve: bool,
                              context_hint: str, error: str) -> str:
        now, qid = time.time(), queue_id or ("hq_" + uuid4().hex[:16])
        blob_name = self._write_pending_blob(qid, content)
        existing = self.store.one("SELECT queue_id, attempts FROM meme_harvest_queue WHERE queue_id=?", (qid,))
        if existing:
            with self.store.db:
                self.store.db.execute(
                    "UPDATE meme_harvest_queue SET cached_blob=?, status='pending_vision', attempts=?, last_error=?, updated_at=? WHERE queue_id=?",
                    (blob_name, int(existing["attempts"]) + 1, str(error)[:400], now, qid),
                )
        else:
            self._insert_queue_row(
                queue_id=qid, channel=channel, image_url=image_url, cached_blob=blob_name, source=source, license=license,
                subscription_id=subscription_id, auto_approve=auto_approve, context_hint=context_hint, status="pending_vision",
                attempts=1, last_error=str(error)[:400],
            )
        return qid

    def _active_character_card(self, character_id: str | None = None) -> dict:
        if self.runtime is not None and isinstance(getattr(self.runtime, "character", None), dict):
            rt_char = self.runtime.character
            if not character_id or rt_char.get("id") == character_id:
                return rt_char
        if self.store is not None and callable(getattr(self.store, "character", None)):
            try:
                return self.store.character(character_id) if character_id else self.store.character()
            except Exception:
                pass
        return {}

    def _resolved_character_id(self, character_id: str | None = None) -> str:
        if character_id and str(character_id).strip():
            return str(character_id).strip()
        card = self._active_character_card()
        return str(card["id"]) if isinstance(card, dict) and card.get("id") else "whale"

    async def _route_screened_item(
        self, content: bytes, stage1: dict, *, target_char_id: str, auto_register: bool,
        title: str, emotions: list[str], labels: MemeLabels, source: dict, license: dict,
        usage_scope: Literal["all_channels", "interaction_only"], subscription_id: str,
        confidence: float, ai_tagged: int, outcome_tag: str = "inbox",
    ) -> dict:
        if auto_register:
            asset = await self.catalog.register(
                target_char_id, content, title=title, emotions=emotions, source=source, license=license,
                tags=labels.tags, description=labels.description, caption_text=labels.caption_text,
                usage_triggers=labels.usage_triggers, meme_style=labels.meme_style,
                interaction_labels=labels.model_dump(include=INTERACTION_LABEL_FIELDS),
                usage_scope=usage_scope, dhash=stage1["dhash"],
            )
            return {"outcome": "registered", "asset": asset}
        async with self._inbox_lock:
            blob_name = self._write_inbox_blob(stage1["sha256"], stage1["extension"], content)
            item = self._insert_inbox_item(
                sha256=stage1["sha256"], dhash=stage1["dhash"], blob_name=blob_name, size=stage1["bytes"],
                image_info=stage1["image_info"], title=title, emotions=emotions, tags=labels.tags,
                description=labels.description, caption_text=labels.caption_text, usage_triggers=labels.usage_triggers,
                interaction_labels=labels.model_dump(include=INTERACTION_LABEL_FIELDS),
                meme_style=labels.meme_style, usage_scope=usage_scope, confidence=confidence, ai_tagged=ai_tagged,
                source=source, license=license, subscription_id=subscription_id,
            )
        return {"outcome": outcome_tag, "item": item}

    async def screen_stage2(
        self, content: bytes, stage1: dict, *, channel: str, source: dict, license: dict,
        subscription_id: str = "", auto_approve: bool = False, context_hint: str = "",
        usage_scope: Literal["all_channels", "interaction_only"] = "all_channels",
        filename_hint: str = "", manifest_entry: dict | None = None, queue_id: str | None = None,
        image_url: str = "", character_id: str | None = None, tag_mode: TagMode = "vlm_overwrite",
        source_title: str = "", source_tags: list[str] | tuple[str, ...] = (), source_description: str = "",
    ) -> dict:
        """Stage 2 screening: trust_manifest / pragmatic VLM classification + inbox/catalog routing."""
        target_char_id = self._resolved_character_id(character_id)
        char_card = self._active_character_card(target_char_id)
        source_valid, license_valid = MemeSource.model_validate(source).model_dump(), MemeLicense.model_validate(license).model_dump()
        animated = bool((stage1.get("image_info") or {}).get("animated"))

        if tag_mode == "trust_manifest" and has_trusted_manifest_metadata(manifest_entry):
            assert manifest_entry is not None
            title, emotions, labels = labels_from_manifest_entry(manifest_entry, animated=animated)
            return await self._route_screened_item(
                content, stage1, target_char_id=target_char_id, auto_register=bool(auto_approve),
                title=title, emotions=emotions, labels=labels, source=source_valid, license=license_valid,
                usage_scope=usage_scope, subscription_id=subscription_id, confidence=1.0, ai_tagged=0,
            )

        vision_result, vision_error = await classify_meme_with_vlm(
            self.visual_provider, content, context_hint=context_hint, character=char_card or None,
            runtime=self.runtime, tag_mode=tag_mode, source_title=source_title,
            source_tags=source_tags, source_description=source_description, animated=animated,
        )
        if vision_result is None:
            if channel == "remote_feed" and auto_approve and has_trusted_manifest_metadata(manifest_entry):
                assert manifest_entry is not None
                title, emotions, labels = labels_from_manifest_entry(manifest_entry, animated=animated)
                return await self._route_screened_item(
                    content, stage1, target_char_id=target_char_id, auto_register=True,
                    title=title, emotions=emotions, labels=labels, source=source_valid, license=license_valid,
                    usage_scope=usage_scope, subscription_id=subscription_id, confidence=1.0, ai_tagged=0,
                )
            if channel in {"remote_feed", "local_pack"} and auto_approve:
                fallback_labels = MemeLabels(meme_style=_normalize_meme_style(None, animated=animated))
                res = await self._route_screened_item(
                    content, stage1, target_char_id=target_char_id, auto_register=False,
                    title=_filename_title(filename_hint or image_url), emotions=["idle"], labels=fallback_labels,
                    source=source_valid, license=license_valid, usage_scope=usage_scope,
                    subscription_id=subscription_id, confidence=0.0, ai_tagged=0, outcome_tag="inbox_fallback",
                )
                return res | {"error": vision_error}
            qid = self._queue_pending_vision(
                queue_id=queue_id, channel=channel, image_url=image_url, content=content,
                source=source_valid, license=license_valid, subscription_id=subscription_id,
                auto_approve=auto_approve, context_hint=context_hint, error=vision_error or "视觉分类失败",
            )
            return {"outcome": "pending_vision", "queue_id": qid, "error": vision_error}

        is_match, clean_ok, confidence = bool(vision_result["matches_character"]), bool(vision_result["clean_ok"]), float(vision_result["confidence"])
        if not (is_match and clean_ok and confidence >= VISION_PASS_CONFIDENCE):
            reason = f"vision_rejected:match={is_match},clean={clean_ok},conf={confidence:.2f}"
            self._upsert_discard_cache(stage1["sha256"], stage1["dhash"], reason)
            return {"outcome": "discarded", "reason": reason}

        title = _clean_title(vision_result["title"] if vision_result["title"] != "未命名表情" else _filename_title(filename_hint or image_url))
        resolved_scope: Literal["all_channels", "interaction_only"] = "interaction_only" if usage_scope == "interaction_only" else vision_result["usage_scope"]
        return await self._route_screened_item(
            content, stage1, target_char_id=target_char_id, auto_register=bool(channel in {"remote_feed", "local_pack"} and auto_approve),
            title=title, emotions=vision_result["emotions"], labels=vision_result["labels"],
            source=source_valid, license=license_valid, usage_scope=resolved_scope,
            subscription_id=subscription_id, confidence=confidence, ai_tagged=1,
        )

    async def process_candidate_bytes(
        self, content: bytes, *, channel: str, source: dict, license: dict, subscription_id: str = "",
        auto_approve: bool = False, context_hint: str = "",
        usage_scope: Literal["all_channels", "interaction_only"] = "all_channels",
        filename_hint: str = "", manifest_entry: dict | None = None, queue_id: str | None = None,
        image_url: str = "", character_id: str | None = None, tag_mode: TagMode = "vlm_overwrite",
        source_title: str = "", source_tags: list[str] | tuple[str, ...] = (), source_description: str = "",
    ) -> dict:
        stage1 = await self.screen_stage1(content)
        if not stage1["accepted"]:
            return {"outcome": "filtered", **stage1}
        return await self.screen_stage2(
            content, stage1, channel=channel, source=source, license=license,
            subscription_id=subscription_id, auto_approve=auto_approve, context_hint=context_hint,
            usage_scope=usage_scope, filename_hint=filename_hint, manifest_entry=manifest_entry,
            queue_id=queue_id, image_url=image_url, character_id=character_id, tag_mode=tag_mode,
            source_title=source_title, source_tags=source_tags, source_description=source_description,
        )

    async def ingest_candidate(
        self, candidate: MemeCandidate, content: bytes, *, character_id: str | None = None,
        auto_approve: bool = False, subscription_id: str = "",
    ) -> dict:
        """Unified Push/Pull entrypoint for MemeCandidate + raw bytes (ready for future QQ/WeChat channels)."""
        cand = MemeCandidate.model_validate(candidate)
        raw_kind = str(cand.extra.get("source_kind") or "")
        source_kind = (
            raw_kind if raw_kind in _VALID_SOURCE_KINDS
            else _SOURCE_KIND_MAP.get(cand.source_plugin_id, "external_channel_ingest")
        )
        provenance_url = str(cand.extra.get("provenance_url") or cand.source_url or "")
        if provenance_url and not provenance_url.startswith(("http://", "https://")):
            provenance_url = ""
        license_url = cand.license_url if cand.license_url.startswith(("http://", "https://")) else ""
        source = {
            "kind": source_kind, "author": (cand.author or cand.source_plugin_id)[:300],
            "author_id": cand.author_id[:120], "url": provenance_url[:2048],
            "revision": str(cand.extra.get("revision") or "")[:200],
            "note": str(cand.extra.get("source_note") or cand.external_ref or "")[:3000],
        }
        license_info = {
            "name": (cand.license_name or f"{cand.source_plugin_id} 来源素材")[:300],
            "url": license_url[:2048], "note": str(cand.extra.get("license_note") or "")[:5000],
        }
        channel = (
            "local_pack" if source_kind == "local_pack"
            else "remote_feed" if source_kind == "remote_feed"
            else source_kind
        )
        manifest_entry = cand.extra.get("manifest_entry") if isinstance(cand.extra.get("manifest_entry"), dict) else None
        filename = str(cand.extra.get("filename") or cand.extra.get("relative_path") or "")
        context_hint = str(cand.extra.get("context_hint") or cand.description or cand.title or filename)
        return await self.process_candidate_bytes(
            content, channel=channel, source=source, license=license_info, subscription_id=subscription_id,
            auto_approve=auto_approve, context_hint=context_hint, usage_scope=cand.usage_scope,
            filename_hint=filename, manifest_entry=manifest_entry, image_url=cand.source_url,
            character_id=character_id, tag_mode=cand.tag_mode, source_title=cand.title,
            source_tags=cand.raw_tags, source_description=cand.description,
        )

    async def promote_generated_artifact_to_gallery(
        self, *, artifact_id: str | None = None, content: bytes | None = None, title: str = "",
        emotions: list[str] | None = None, tags: list[str] | None = None, description: str = "",
        caption_text: str = "", usage_triggers: list[str] | None = None, meme_style: MemeStyle = "scene_art",
        usage_scope: Literal["all_channels", "interaction_only"] = "all_channels",
        character_id: str | None = None, auto_tag: bool = True, enabled: bool = True,
    ) -> dict:
        """Promote a generated operation_image_artifacts item or PNG bytes into gallery with dHash dedup."""
        return await promote_generated_artifact(
            self, artifact_id=artifact_id, content=content, title=title, emotions=emotions, tags=tags,
            description=description, caption_text=caption_text, usage_triggers=usage_triggers,
            meme_style=meme_style, usage_scope=usage_scope, character_id=character_id,
            auto_tag=auto_tag, enabled=enabled,
        )

    async def import_local_pack(
        self, *, path: str | Path | None = None, zip_bytes: bytes | None = None,
        files: list[tuple[str, bytes]] | None = None, character_id: str | None = None,
        tag_mode: TagMode = "vlm_overwrite", auto_approve: bool = False,
        author: str = "local_pack", license_name: str = "", license_url: str = "",
    ) -> dict:
        """Import a local directory, .zip archive, or uploaded files via the `local_pack` plugin."""
        plugin = self._source_registry.get("local_pack")
        if plugin is None or not self._source_registry.is_enabled("local_pack"):
            raise ValueError("local_pack 插件未启用或未注册")
        source_cfg: dict[str, Any] = {
            "tag_mode": tag_mode, "author": author, "license_name": license_name, "license_url": license_url,
        }
        if zip_bytes is not None:
            source_cfg["zip_bytes"] = zip_bytes
        elif files is not None:
            source_cfg["files"] = files
        elif path is not None:
            source_cfg["path"] = str(path)
        else:
            raise ValueError("请提供本地图包路径或上传文件")

        outcome = await self._source_registry.arun_isolated("local_pack", plugin.pull, source_cfg, timeout_seconds=120.0)
        if not outcome.ok:
            raise ValueError(outcome.error or "本地图包读取失败")
        pull_result: MemePullResult = outcome.result
        processed = accepted = skipped = 0
        results: list[dict[str, Any]] = []
        for cand in pull_result.items:
            processed += 1
            raw = cand.extra.get("content_bytes")
            if not isinstance(raw, (bytes, bytearray)):
                skipped += 1
                continue
            res = await self.ingest_candidate(cand, bytes(raw), character_id=character_id, auto_approve=auto_approve)
            if res["outcome"] in {"registered", "inbox", "inbox_fallback"}:
                accepted += 1
            else:
                skipped += 1
            results.append({"ref": cand.external_ref, "outcome": res["outcome"]})
        return {"processed": processed, "accepted": accepted, "skipped": skipped, "results": results}

    async def _safe_fetch_bytes(
        self, raw_url: str, *, headers: dict[str, str] | None = None, max_bytes: int = MAX_BYTES
    ) -> dict:
        return await safe_fetch_bytes(
            raw_url, headers=headers, max_bytes=max_bytes, http_client_factory=self._http_client_factory
        )

    async def _fetch_bilibili_image(self, img_url: str) -> bytes:
        clean = comment_image_url(img_url)
        if clean is None:
            raise ValueError("评论/二创图片来源不属于支持的 B 站 CDN")
        browsing = self.browsing
        adapter = getattr(browsing, "adapter", None) if browsing is not None else None
        if browsing is not None and adapter is not None and callable(getattr(adapter, "read_comment_image", None)):
            return await browsing._read(adapter.read_comment_image, clean)
        return (await self._safe_fetch_bytes(clean, headers={"Referer": "https://www.bilibili.com/"}, max_bytes=MAX_BYTES))["content"]

    def _resolve_plugin_id_for_sub(self, sub: dict) -> str:
        if sub["kind"] == "remote_feed":
            return "github_tree" if sub.get("target_kind") == "github_dir" else "remote_manifest"
        return sub["kind"]

    async def sync_remote_feed(self, sub: dict) -> dict:
        return await self._sync_via_plugin(sub)

    async def sync_bilibili_creator(self, sub: dict) -> dict:
        return await self._sync_via_plugin(sub)

    async def _sync_via_plugin(self, sub: dict) -> dict:
        sub_id = sub["source_id"]
        plugin_id = self._resolve_plugin_id_for_sub(sub)
        plugin = self._source_registry.get(plugin_id)
        if plugin is None or not self._source_registry.is_enabled(plugin_id):
            raise ValueError(f"采集插件 {plugin_id} 未注册或已禁用")
        meta_out: dict[str, Any] = {}
        source_cfg = {**sub, "fetch_bytes": self._safe_fetch_bytes, "browsing": self.browsing, "_meta": meta_out}
        outcome = await self._source_registry.arun_isolated(
            plugin_id, plugin.pull, source_cfg, cursor=sub.get("last_cursor") or None, timeout_seconds=120.0
        )
        if not outcome.ok:
            raise ValueError(outcome.error or f"插件 {plugin_id} 同步失败")

        pull_result: MemePullResult = outcome.result
        now = time.time()
        new_cursor = pull_result.next_cursor if pull_result.next_cursor is not None else (sub.get("last_cursor") or "")
        etag = meta_out.get("etag") or sub.get("last_etag", "")
        if not etag and pull_result.items:
            etag = str(pull_result.items[0].extra.get("etag") or sub.get("last_etag", ""))

        if meta_out.get("not_modified") or (
            sub["kind"] == "remote_feed" and not pull_result.items and sub.get("last_cursor") and new_cursor == sub.get("last_cursor")
        ):
            self._update_sync_state(sub_id, last_synced_at=now, last_status="not_modified", last_error="",
                                    last_etag=etag, last_cursor=new_cursor)
            return {"source_id": sub_id, "status": "not_modified", "processed": 0, "accepted": 0, "skipped": 0}

        processed = accepted = skipped = 0
        auto_approve = bool(sub.get("auto_approve")) if sub["kind"] == "remote_feed" else False
        for cand in pull_result.items:
            declared_sha = str(cand.extra.get("declared_sha256") or "")
            if declared_sha and self._is_known_duplicate_or_discarded(declared_sha):
                continue
            processed += 1
            try:
                raw = cand.extra.get("content_bytes")
                if isinstance(raw, (bytes, bytearray)):
                    content = bytes(raw)
                elif cand.source_plugin_id == "bilibili_creator":
                    content = await self._fetch_bilibili_image(cand.source_url)
                else:
                    content = (await self._safe_fetch_bytes(cand.source_url, max_bytes=MAX_BYTES))["content"]
                res = await self.ingest_candidate(cand, content, auto_approve=auto_approve, subscription_id=sub_id)
                if res["outcome"] in {"registered", "inbox", "inbox_fallback"}:
                    accepted += 1
                else:
                    skipped += 1
            except Exception:
                skipped += 1

        last_status = "ok" if (pull_result.items or not sub.get("last_cursor")) else "not_modified"
        self._update_sync_state(sub_id, last_synced_at=time.time(), last_status=last_status, last_error="",
                                last_etag=etag, last_cursor=new_cursor)
        return {"source_id": sub_id, "status": "ok", "processed": processed, "accepted": accepted, "skipped": skipped}

    def enqueue_comment_attachments(
        self, items: list[dict], *, bvid: str | None = None, dynamic_id: str | None = None,
        image_bytes_by_url: dict[str, bytes] | None = None,
    ) -> int:
        """Push-mode comment attachment harvesting via `bilibili_comments` plugin."""
        if not self.get_config()["comment_harvest_enabled"] or not isinstance(items, list) or not items:
            return 0
        plugin = self._source_registry.get("bilibili_comments")
        if plugin is None or not self._source_registry.is_enabled("bilibili_comments"):
            return 0
        payload = {"items": items, "bvid": bvid, "dynamic_id": dynamic_id, "character": self._active_character_card() or None}
        outcome = self._source_registry.run_isolated("bilibili_comments", plugin.normalize_push, payload, timeout_seconds=None)
        if not outcome.ok or not outcome.result:
            return 0

        queued, bytes_map = 0, image_bytes_by_url or {}
        for cand in outcome.result:
            img_url = cand.source_url
            raw_att = str(cand.extra.get("raw_attachment_url") or "")
            raw_bytes = bytes_map.get(img_url) or (bytes_map.get(raw_att) if raw_att else None)
            if raw_bytes is not None:
                if len(raw_bytes) > MAX_BYTES or self._is_known_duplicate_or_discarded(hashlib.sha256(raw_bytes).hexdigest()):
                    continue
            existing = self.store.one(
                "SELECT queue_id, cached_blob FROM meme_harvest_queue WHERE image_url=? AND status IN ('queued','pending_vision')",
                (img_url,),
            )
            if existing:
                if raw_bytes is not None and not existing["cached_blob"]:
                    try:
                        blob = self._write_pending_blob(existing["queue_id"], raw_bytes)
                        with self.store.db:
                            self.store.db.execute(
                                "UPDATE meme_harvest_queue SET cached_blob=?, updated_at=? WHERE queue_id=?",
                                (blob, time.time(), existing["queue_id"]),
                            )
                    except ValueError:
                        pass
                continue
            qid, cached_blob = "hq_" + uuid4().hex[:16], ""
            if raw_bytes is not None:
                try:
                    cached_blob = self._write_pending_blob(qid, raw_bytes)
                except ValueError:
                    continue
            self._insert_queue_row(
                queue_id=qid, channel="bilibili_comment", image_url=img_url, cached_blob=cached_blob,
                source={"kind": "bilibili_comment", "author": cand.author, "author_id": cand.author_id,
                        "url": str(cand.extra.get("provenance_url") or cand.external_ref),
                        "note": str(cand.extra.get("source_note") or "")},
                license={"name": cand.license_name, "url": cand.license_url},
                subscription_id="", auto_approve=False,
                context_hint=str(cand.extra.get("context_hint") or cand.description), status="queued",
            )
            queued += 1
        return queued

    def _insert_queue_row(self, *, queue_id: str, channel: str, image_url: str, cached_blob: str,
                          source: dict, license: dict, subscription_id: str, auto_approve: bool,
                          context_hint: str, status: str, attempts: int = 0, last_error: str = "") -> None:
        now = time.time()
        with self.store.db:
            self.store.db.execute(
                "INSERT INTO meme_harvest_queue(queue_id, channel, image_url, cached_blob, source, license, "
                "subscription_id, auto_approve, context_hint, status, attempts, last_error, created_at, updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (queue_id, channel, image_url, cached_blob, json.dumps(source, ensure_ascii=False),
                 json.dumps(license, ensure_ascii=False), subscription_id, int(bool(auto_approve)),
                 context_hint[:400], status, attempts, last_error[:400], now, now),
            )
            count = self.store.one("SELECT COUNT(*) AS n FROM meme_harvest_queue")["n"]
            if count > MAX_QUEUE_ROWS:
                for row in self.store.all(
                    "SELECT queue_id, cached_blob FROM meme_harvest_queue ORDER BY created_at ASC, rowid ASC LIMIT ?",
                    (count - MAX_QUEUE_ROWS,),
                ):
                    self._remove_pending_blob(row["cached_blob"])
                    self.store.db.execute("DELETE FROM meme_harvest_queue WHERE queue_id=?", (row["queue_id"],))

    async def drain_queue(self, *, limit: int = 20) -> dict:
        """Process queued and pending_vision items from meme_harvest_queue."""
        rows = self.store.all(
            "SELECT * FROM meme_harvest_queue WHERE status IN ('queued','pending_vision') ORDER BY created_at ASC, rowid ASC LIMIT ?",
            (limit,),
        )
        processed = accepted = discarded = deferred = 0
        for row in rows:
            qid, cached_blob, content = row["queue_id"], row["cached_blob"], None
            processed += 1
            if cached_blob and PENDING_BLOB_RE.fullmatch(cached_blob):
                blob_path = self.inbox_dir / cached_blob
                if blob_path.is_file() and not linked(blob_path):
                    content = blob_path.read_bytes()
            if content is None:
                try:
                    content = (
                        await self._fetch_bilibili_image(row["image_url"])
                        if row["channel"] in {"bilibili_comment", "bilibili_creator"}
                        else (await self._safe_fetch_bytes(row["image_url"], max_bytes=MAX_BYTES))["content"]
                    )
                except Exception as err:
                    attempts = int(row["attempts"]) + 1
                    if attempts >= 5:
                        self._remove_pending_blob(cached_blob)
                        with self.store.db:
                            self.store.db.execute("DELETE FROM meme_harvest_queue WHERE queue_id=?", (qid,))
                        discarded += 1
                    else:
                        with self.store.db:
                            self.store.db.execute(
                                "UPDATE meme_harvest_queue SET attempts=?, last_error=?, updated_at=? WHERE queue_id=?",
                                (attempts, str(err)[:400], time.time(), qid),
                            )
                        deferred += 1
                    continue

            usage_scope: Literal["all_channels", "interaction_only"] = (
                "interaction_only" if row["channel"] == "bilibili_comment" else "all_channels"
            )
            outcome = await self.process_candidate_bytes(
                content, channel=row["channel"], source=json.loads(row["source"]),
                license=json.loads(row["license"]), subscription_id=row["subscription_id"],
                auto_approve=bool(row["auto_approve"]), context_hint=row["context_hint"],
                usage_scope=usage_scope, queue_id=qid, image_url=row["image_url"],
            )
            if outcome["outcome"] == "pending_vision":
                deferred += 1
                continue
            self._remove_pending_blob(cached_blob)
            with self.store.db:
                self.store.db.execute("DELETE FROM meme_harvest_queue WHERE queue_id=?", (qid,))
            if outcome["outcome"] in {"registered", "inbox", "inbox_fallback"}:
                accepted += 1
            else:
                discarded += 1
        return {"processed": processed, "accepted": accepted, "discarded": discarded, "deferred": deferred}

    def _update_sync_state(self, source_id: str, *, last_synced_at: float, last_status: str, last_error: str,
                           last_etag: str | None = None, last_cursor: str | None = None) -> None:
        sets = ["last_synced_at=?", "last_status=?", "last_error=?", "updated_at=?"]
        vals: list = [last_synced_at, last_status, last_error[:500], time.time()]
        if last_etag is not None:
            sets.append("last_etag=?")
            vals.append(last_etag)
        if last_cursor is not None:
            sets.append("last_cursor=?")
            vals.append(last_cursor)
        vals.append(source_id)
        with self.store.db:
            self.store.db.execute(f"UPDATE meme_subscriptions SET {','.join(sets)} WHERE source_id=?", tuple(vals))

    @staticmethod
    def _format_source_row(row: dict) -> dict:
        return format_source_row(row)

    def list_sources(self) -> dict:
        rows = self.store.all("SELECT * FROM meme_subscriptions ORDER BY created_at DESC, source_id ASC")
        return {"items": [format_source_row(row) for row in rows], "config": self.full_config()}

    def add_source(self, data: dict) -> dict:
        fields = validate_subscription_create(data, self.get_config()["default_sync_interval_hours"])
        source_id, now = "sub_" + uuid4().hex[:16], time.time()
        with self.store.db:
            self.store.db.execute(
                "INSERT INTO meme_subscriptions(source_id, kind, target_kind, name, url, enabled, auto_approve, "
                "sync_interval_hours, license_name, license_url, license_note, created_at, updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (source_id, fields["kind"], fields["target_kind"], fields["name"], fields["url"],
                 fields["enabled"], fields["auto_approve"], fields["sync_interval_hours"],
                 fields["license_name"], fields["license_url"], fields["license_note"], now, now),
            )
        return format_source_row(self.store.one("SELECT * FROM meme_subscriptions WHERE source_id=?", (source_id,)))

    def update_source(self, source_id: str, patch: dict) -> dict:
        row = self.store.one("SELECT * FROM meme_subscriptions WHERE source_id=?", (source_id,))
        if row is None:
            raise LookupError("未找到该订阅源")
        updates = validate_subscription_patch(row, patch, time.time())
        cols = ", ".join(f"{k}=?" for k in updates)
        with self.store.db:
            self.store.db.execute(f"UPDATE meme_subscriptions SET {cols} WHERE source_id=?", (*updates.values(), source_id))
        return format_source_row(self.store.one("SELECT * FROM meme_subscriptions WHERE source_id=?", (source_id,)))

    def delete_source(self, source_id: str) -> dict:
        if self.store.one("SELECT source_id FROM meme_subscriptions WHERE source_id=?", (source_id,)) is None:
            raise LookupError("未找到该订阅源")
        for q in self.store.all("SELECT queue_id, cached_blob FROM meme_harvest_queue WHERE subscription_id=?", (source_id,)):
            self._remove_pending_blob(q["cached_blob"])
        with self.store.db:
            self.store.db.execute("DELETE FROM meme_harvest_queue WHERE subscription_id=?", (source_id,))
            self.store.db.execute("DELETE FROM meme_subscriptions WHERE source_id=?", (source_id,))
        return {"source_id": source_id, "deleted": True}

    async def sync_source(self, source_id: str) -> dict:
        row = self.store.one("SELECT * FROM meme_subscriptions WHERE source_id=?", (source_id,))
        if row is None:
            raise LookupError("未找到该订阅源")
        sub = self._format_source_row(row)
        async with self._sync_lock:
            try:
                return await self._sync_via_plugin(sub)
            except Exception as err:
                self._update_sync_state(source_id, last_synced_at=time.time(), last_status="error", last_error=str(err))
                return {"source_id": source_id, "status": "error", "error": str(err)}

    async def sync_all(self, *, only_due: bool = False) -> dict:
        now = time.time()
        rows = self.store.all(
            "SELECT * FROM meme_subscriptions" + (" WHERE enabled=1" if only_due else "") + " ORDER BY created_at ASC"
        )
        results = []
        for row in rows:
            sub = self._format_source_row(row)
            if only_due and sub["last_synced_at"] is not None and now - sub["last_synced_at"] < sub["sync_interval_hours"] * 3600:
                continue
            results.append(await self.sync_source(sub["source_id"]))
        return {"sources": results, "queue": await self.drain_queue()}

    @staticmethod
    def _format_inbox_row(row: dict) -> dict:
        return format_inbox_row(row)

    def list_inbox(self, *, status: str = "pending") -> dict:
        rows = (
            self.store.all("SELECT * FROM meme_inbox ORDER BY created_at DESC, item_id ASC") if status == "all"
            else self.store.all("SELECT * FROM meme_inbox WHERE status=? ORDER BY created_at DESC, item_id ASC", (status,))
        )
        items = [self._format_inbox_row(row) for row in rows]
        pv_row = self.store.one("SELECT COUNT(*) AS n FROM meme_harvest_queue WHERE status='pending_vision'")
        return {
            "items": items, "total": len(items),
            "pending_count": sum(1 for item in items if item["status"] == "pending"),
            "pending_vision_count": int(pv_row["n"]) if pv_row else 0,
            "cache": self.cache.usage("meme_inbox") if self.cache is not None else None,
        }

    def _read_inbox_blob(self, row: dict) -> tuple[Path, bytes]:
        self._safe_inbox_dir()
        blob_name = row["blob_name"]
        if not INBOX_BLOB_RE.fullmatch(blob_name):
            raise ValueError("收件箱文件名无效")
        path = self.inbox_dir / blob_name
        if linked(path) or not path.resolve().is_relative_to(self.inbox_dir.resolve()):
            raise ValueError("收件箱文件路径无效或使用了链接")
        if not path.is_file():
            raise LookupError("收件箱图片文件不存在或已被缓存回收")
        content = path.read_bytes()
        if hashlib.sha256(content).hexdigest() != row["sha256"]:
            raise ValueError("收件箱图片文件完整性校验失败")
        return path, content

    def preview_inbox_item(self, item_id: str) -> dict:
        row = self.store.one("SELECT * FROM meme_inbox WHERE item_id=?", (item_id,))
        if row is None:
            raise LookupError("未找到该待审表情")
        path, content = self._read_inbox_blob(row)
        if self.cache is not None:
            self.cache.touch(path)
        item = self._format_inbox_row(row)
        return {"item": item, "content": content, "mime_type": item["mime_type"]}

    def _unlink_inbox_blob(self, blob_name: str) -> None:
        if not blob_name or not INBOX_BLOB_RE.fullmatch(blob_name):
            return
        path = self.inbox_dir / blob_name
        if not linked(path):
            path.unlink(missing_ok=True)
        if self.cache is not None:
            try:
                self.store.execute("DELETE FROM media_cache_access WHERE path=?", (str(path.relative_to(self.settings.runtime)),))
            except ValueError:
                pass

    async def approve_inbox_item(
        self, item_id: str, *, title: str | None = None, emotions: list[str] | None = None,
        tags: list[str] | None = None, description: str | None = None, caption_text: str | None = None,
        usage_triggers: list[str] | None = None, meme_style: MemeStyle | None = None,
        interaction_labels: dict | None = None,
        usage_scope: Literal["all_channels", "interaction_only"] | None = None, character_id: str | None = None,
    ) -> dict:
        target_char_id = self._resolved_character_id(character_id)
        async with self._inbox_lock:
            row = self.store.one("SELECT * FROM meme_inbox WHERE item_id=? AND status='pending'", (item_id,))
            if row is None:
                raise LookupError("未找到待审表情或该条目已处理")
            _, content = self._read_inbox_blob(row)
            item = self._format_inbox_row(row)
            changes = {key: value for key, value in dict(title=title, emotions=emotions, tags=tags, description=description,
                       caption_text=caption_text, usage_triggers=usage_triggers, meme_style=meme_style,
                       **(interaction_labels or {})).items() if value is not None and value != item.get(key)}
            asset = await self.catalog.register(
                target_char_id, content,
                title=_clean_title(title if title is not None else item["title"]),
                emotions=emotions if emotions is not None else item["emotions"],
                source=item["source"], license=item["license"],
                tags=tags if tags is not None else item["tags"],
                description=description if description is not None else item["description"],
                caption_text=caption_text if caption_text is not None else item["caption_text"],
                usage_triggers=usage_triggers if usage_triggers is not None else item["usage_triggers"],
                meme_style=meme_style if meme_style is not None else item["meme_style"],
                interaction_labels={key: changes.get(key, item[key]) for key in INTERACTION_LABEL_FIELDS},
                manual_fields=changes.keys(),
                usage_scope=usage_scope if usage_scope is not None else item["usage_scope"], dhash=item["dhash"],
            )
            return self._consume_inbox_row(item_id, row["blob_name"], {"item_id": item_id, "approved": True, "asset": asset})

    def reject_inbox_item(self, item_id: str) -> dict:
        row = self.store.one("SELECT * FROM meme_inbox WHERE item_id=? AND status='pending'", (item_id,))
        if row is None:
            raise LookupError("未找到待审表情或该条目已处理")
        source = json.loads(row["source"])
        self.catalog.record_rejected(
            row["sha256"], row["dhash"], source_kind=source.get("kind", ""), source_url=source.get("url", "")
        )
        return self._consume_inbox_row(
            item_id, row["blob_name"], {"item_id": item_id, "rejected": True, "sha256": row["sha256"]}
        )

    def _consume_inbox_row(self, item_id: str, blob_name: str, result: dict) -> dict:
        with self.store.db:
            self.store.db.execute("DELETE FROM meme_inbox WHERE item_id=?", (item_id,))
        if not self.store.one("SELECT 1 FROM meme_inbox WHERE blob_name=? AND status='pending'", (blob_name,)):
            self._unlink_inbox_blob(blob_name)
        return result

    async def batch_inbox_action(
        self, action: Literal["approve", "reject"], item_ids: list[str], *,
        usage_scope: Literal["all_channels", "interaction_only"] | None = None, character_id: str | None = None,
        edits: dict[str, dict] | None = None,
    ) -> dict:
        if action not in {"approve", "reject"}:
            raise ValueError("批量操作须为 approve 或 reject")
        succeeded, failed = [], []
        for item_id in list(dict.fromkeys(str(i) for i in item_ids if str(i).strip()))[:100]:
            try:
                if action == "approve":
                    patch = (edits or {}).get(item_id, {})
                    await self.approve_inbox_item(item_id, **({"usage_scope": usage_scope} | patch), character_id=character_id)
                else:
                    self.reject_inbox_item(item_id)
                succeeded.append(item_id)
            except (LookupError, ValueError) as err:
                failed.append({"item_id": item_id, "error": str(err)})
        return {"action": action, "succeeded": succeeded, "failed": failed}

    def on_cache_evicted(self, removed_paths: list[Path]) -> None:
        """Delete matching meme_inbox DB rows when MediaCache evicts files from runtime/meme_inbox/."""
        blob_names = [Path(p).name for p in removed_paths if INBOX_BLOB_RE.fullmatch(Path(p).name)]
        if not blob_names:
            return
        placeholders = ",".join("?" for _ in blob_names)
        with self.store.db:
            self.store.db.execute(f"DELETE FROM meme_inbox WHERE blob_name IN ({placeholders})", tuple(blob_names))

    def start(self) -> None:
        if self._worker is None or self._worker.done():
            self._closed = False
            self._worker = asyncio.create_task(self._loop())

    async def close(self) -> None:
        self._closed = True
        self._wakeup.set()
        if self._worker is not None:
            self._worker.cancel()
            await asyncio.gather(self._worker, return_exceptions=True)
            self._worker = None

    async def _loop(self) -> None:
        while not self._closed:
            self._wakeup.clear()
            try:
                await asyncio.wait_for(self._wakeup.wait(), timeout=SYNC_TICK_SECONDS)
            except TimeoutError:
                pass
            if self._closed:
                break
            try:
                await self.sync_all(only_due=True)
            except Exception:
                pass
