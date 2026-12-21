"""Core meme harvester orchestrator: dedup, inbox CRUD, queue, plugin dispatch, and artifact promotion."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal
from uuid import uuid4

from pydantic import Field

from ....core.meme_plugins import MemeCandidate, MemeSourcePlugin, MemeStyle, TagMode
from ....core.models import StrictModel
from ....core.plugins import PluginRegistry
from ....core.validation import linked
from ....infra.media.creative_space import budget
from ..meme_dhash import compute_dhash, dhash_matches
from ..meme_policy import admission
from ..memes import INTERACTION_LABEL_FIELDS, MAX_BYTES, MemeCatalog, MemeLicense, MemeSource
from .dispatch import (
    SourceEvidence,
    candidate_data,
    check_integrity,
    counts,
    pull_candidates,
    read_image,
    source_plugin,
)
from .queue import HarvestQueue
from .sources import register_builtin_meme_source_plugins
from .vlm_screener import (
    _clean_title,
    _filename_title,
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

DISCARD_TTL_SECONDS, SYNC_TICK_SECONDS = 7 * 86400, 15 * 60
INBOX_BLOB_RE = re.compile(r"^[a-f0-9]{64}\.(gif|png|jpg|webp)$", re.IGNORECASE)
IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".webp"}
HARVESTER_CONFIG_KEY = "meme_harvester_config"
DEFAULT_HARVESTER_CONFIG = {"comment_harvest_enabled": True, "default_sync_interval_hours": 12}


class HarvesterConfigUpdate(StrictModel):
    comment_harvest_enabled: bool | None = None
    default_sync_interval_hours: int | None = Field(default=None, ge=1, le=168)
    meme_inbox_limit_mib: int | None = Field(default=None, ge=0, le=8192)
    meme_inbox_max_items: int | None = Field(default=None, ge=0, le=10000)


class MemeHarvester(HarvestQueue):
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
        self._queue_lock = asyncio.Lock()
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
        self._recover_legacy_fallbacks()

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

    def _is_known_duplicate_or_discarded(self, sha256: str, dhash: str = "", *, queue_id=None) -> str | None:
        if self.catalog.find_duplicate(sha256, dhash):
            return "duplicate_catalog"
        if self.catalog.is_rejected(sha256, dhash):
            return "rejected_blacklist"
        for row in self.store.all("SELECT sha256, dhash FROM meme_inbox WHERE status='pending'"):
            if row["sha256"] == sha256 or (dhash and row["dhash"] and dhash_matches(dhash, row["dhash"])):
                return "duplicate_inbox"
        for row in self.store.all(
            "SELECT sha256,dhash FROM meme_harvest_queue WHERE sha256<>'' AND queue_id<>?", (queue_id or "",)
        ):
            if row["sha256"] == sha256 or (dhash and row["dhash"] and dhash_matches(dhash, row["dhash"])):
                return "duplicate_queue"
        now = time.time()
        self.store.execute("DELETE FROM meme_discard_cache WHERE expires_at<=?", (now,))
        for row in self.store.all("SELECT sha256, dhash FROM meme_discard_cache WHERE expires_at>?", (now,)):
            if row["sha256"] == sha256 or (dhash and row["dhash"] and dhash_matches(dhash, row["dhash"])):
                return "discard_cache"
        return None

    async def screen_stage1(self, content: bytes, *, mime_type: str | None = None, queue_id=None) -> dict:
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
        dup_reason = self._is_known_duplicate_or_discarded(sha256, dhash, queue_id=queue_id)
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

    def _insert_inbox_item(self, *, sha256: str, dhash: str, blob_name: str, size: int, image_info: dict,
                           title: str, emotions: list[str], tags: list[str], description: str,
                           caption_text: str = "", usage_triggers: list[str] | None = None,
                           interaction_labels: dict | None = None,
                           meme_style: MemeStyle = "chibi_reaction", usage_scope: str, confidence: float,
                           ai_tagged: int, source: dict, license: dict, subscription_id: str, review_reason: str, evidence: SourceEvidence) -> dict:
        item_id, now = "inbox_" + uuid4().hex[:16], time.time()
        with self.store.db:
            self.store.db.execute(
                "INSERT INTO meme_inbox(item_id, sha256, dhash, blob_name, bytes, image_info, title, emotions, "
                "tags, description, caption_text, usage_triggers, meme_style, usage_scope, confidence, ai_tagged, "
                "source, license, subscription_id, status, created_at, interaction_labels, review_reason, evidence) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (item_id, sha256, dhash, blob_name, size, json.dumps(image_info, ensure_ascii=False), title,
                 json.dumps(emotions, ensure_ascii=False), json.dumps(tags, ensure_ascii=False), description,
                 caption_text, json.dumps(list(usage_triggers or ()), ensure_ascii=False), meme_style, usage_scope,
                 float(confidence), int(ai_tagged), json.dumps(source, ensure_ascii=False),
                 json.dumps(license, ensure_ascii=False), subscription_id, "pending", now,
                 json.dumps(interaction_labels or {}, ensure_ascii=False), review_reason, evidence.model_dump_json()),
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
        if not card.get("id"):
            raise ValueError("当前角色不可用，无法核验素材归属")
        return str(card["id"])

    def source_authorized(self, source_id: str) -> bool:
        sub = self.store.one("SELECT * FROM meme_subscriptions WHERE source_id=?", (source_id,))
        if not sub or not sub["enabled"]:
            return False
        try:
            source_plugin(self.source_registry, "subscription:" + sub["target_kind"])
        except ValueError:
            return False
        return True

    def _verify_source(self, evidence: SourceEvidence, subscription_id: str):
        if evidence.plugin_id and not self.source_registry.is_enabled(evidence.plugin_id):
            raise ValueError("素材源插件已停用")
        if evidence.passive and not self.get_config()["comment_harvest_enabled"]:
            raise ValueError("已暂停评论采集")
        if subscription_id:
            sub = self.store.one("SELECT * FROM meme_subscriptions WHERE source_id=?", (subscription_id,))
            if not self.source_authorized(subscription_id) or sub["auth_revision"] != evidence.auth_revision:
                raise ValueError("订阅许可已变更或撤回，请重新核对来源")

    async def screen_stage2(
        self, content: bytes, stage1: dict, *, channel: str, source: dict, license: dict,
        subscription_id: str = "", auto_approve: bool = False, context_hint: str = "",
        usage_scope: Literal["all_channels", "interaction_only"] = "all_channels",
        filename_hint: str = "", manifest_entry: dict | None = None, queue_id: str | None = None,
        image_url: str = "", character_id: str | None = None, tag_mode: TagMode = "vlm_overwrite",
        source_title: str = "", source_tags: list[str] | tuple[str, ...] = (), source_description: str = "",
        evidence: SourceEvidence | None = None, verify_owner: Callable[[], None] | None = None,
    ) -> dict:
        source = MemeSource.model_validate(source).model_dump()
        license = MemeLicense.model_validate(license).model_dump()
        evidence = evidence or SourceEvidence(license_name=license["name"])
        target = self._resolved_character_id(character_id)
        if evidence.private:
            if target != evidence.private.character_id:
                raise ValueError("不能跨角色处理私图")
            usage_scope = "interaction_only"

        def verify():
            if verify_owner:
                verify_owner()
            self._verify_source(evidence, subscription_id)
            if queue_id and not self.store.one("SELECT 1 FROM meme_harvest_queue WHERE queue_id=?", (queue_id,)):
                raise ValueError("采集任务已取消")

        verify()
        animated = stage1["image_info"]["animated"]
        if tag_mode == "trust_manifest" and has_trusted_manifest_metadata(manifest_entry):
            title, emotions, labels = labels_from_manifest_entry(manifest_entry, animated=animated)
            confidence, ai_tagged = 1.0, 0
        else:
            self._check_background()
            result, error = await classify_meme_with_vlm(
                self.visual_provider, content, context_hint=context_hint, runtime=self.runtime, tag_mode=tag_mode,
                source_title=source_title, source_tags=source_tags, source_description=source_description, animated=animated,
            )
            verify()
            if result is None:
                duplicate = self._is_known_duplicate_or_discarded(stage1["sha256"], stage1["dhash"], queue_id=queue_id)
                if duplicate:
                    return {"outcome": "filtered", "reason": duplicate}
                reason = error or "视觉分类失败"
                qid = self._queue_image(
                    queue_id=queue_id, content=content, channel=channel, source=source, license=license,
                    evidence=evidence, image_url=image_url, auto_approve=auto_approve, context_hint=context_hint,
                    subscription_id=subscription_id, error=reason, dhash=stage1["dhash"], filename_hint=filename_hint,
                    tag_mode=tag_mode, source_title=source_title, source_tags=source_tags, source_description=source_description,
                    character_id=target, usage_scope=usage_scope,
                )
                return {"outcome": "pending_vision", "queue_id": qid, "error": reason}
            if not result["clean_ok"]:
                reason = "视觉审核未通过"
                self._upsert_discard_cache(stage1["sha256"], stage1["dhash"], reason)
                return {"outcome": "discarded", "reason": reason}
            title = _clean_title(result["title"] if result["title"] != "未命名表情" else _filename_title(filename_hint or image_url))
            emotions, labels = result["emotions"], result["labels"]
            confidence, ai_tagged = result["confidence"], 1
            if result["usage_scope"] == "interaction_only":
                usage_scope = "interaction_only"

        grant, reason = admission(
            origin=evidence.origin, authorized=auto_approve, source_id=subscription_id, usage_scope=usage_scope,
            private=evidence.private.model_dump() if evidence.private else None, license_name=evidence.license_name,
        )
        metadata = dict(
            title=title, emotions=emotions, source=source, license=license, tags=labels.tags,
            description=labels.description, caption_text=labels.caption_text, usage_triggers=labels.usage_triggers,
            meme_style=labels.meme_style, interaction_labels=labels.model_dump(include=INTERACTION_LABEL_FIELDS),
            usage_scope=usage_scope, dhash=stage1["dhash"],
        )

        async with self._inbox_lock:
            verify()
            duplicate = self._is_known_duplicate_or_discarded(stage1["sha256"], stage1["dhash"], queue_id=queue_id)
            if duplicate:
                return {"outcome": "filtered", "reason": duplicate}
            if grant:
                asset = await self.catalog.register(target, content, **metadata, grant=grant, verify=verify)
                return {"outcome": "registered", "asset": asset}
            blob_name = self._write_inbox_blob(stage1["sha256"], stage1["extension"], content)
            item = self._insert_inbox_item(
                sha256=stage1["sha256"], blob_name=blob_name, size=stage1["bytes"], image_info=stage1["image_info"],
                confidence=confidence, ai_tagged=ai_tagged, subscription_id=subscription_id, review_reason=reason,
                evidence=evidence, **metadata,
            )
        return {"outcome": "inbox", "item": item}

    async def process_candidate_bytes(self, content: bytes, **options) -> dict:
        stage1 = await self.screen_stage1(content, queue_id=options.get("queue_id"))
        if not stage1["accepted"]:
            return {"outcome": "filtered", **stage1}
        return await self.screen_stage2(content, stage1, **options)

    async def ingest_candidate(
        self, candidate: MemeCandidate, content: bytes, *, character_id: str | None = None,
        auto_approve: bool = False, subscription_id: str = "", origin: Literal["pack", "subscription", "capture"] = "capture",
        auth_revision: int = 0, verify_owner: Callable[[], None] | None = None,
    ) -> dict:
        """Unified Push/Pull entrypoint. Authorization comes from the invoking service."""
        cand = MemeCandidate.model_validate(candidate)
        check_integrity(cand, content)
        evidence = SourceEvidence(
            origin=origin,
            plugin_id=cand.source_plugin_id if origin != "capture" or self.source_registry.get(cand.source_plugin_id) else "",
            private=cand.private, license_name=cand.license_name, auth_revision=auth_revision,
        )
        return await self.process_candidate_bytes(
            content, **candidate_data(cand), evidence=evidence, character_id=character_id, auto_approve=auto_approve,
            subscription_id=subscription_id, manifest_entry=cand.extra.get("manifest_entry"), verify_owner=verify_owner,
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
        tag_mode: TagMode = "vlm_overwrite", auto_approve: bool = True,
        author: str = "", license_name: str = "", license_url: str = "",
        verify_owner: Callable[[], None] | None = None,
    ) -> dict:
        """Read a local pack through an enabled pack importer."""
        if verify_owner:
            verify_owner()
        plugin = source_plugin(self.source_registry, "pack_import")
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

        pulled = await pull_candidates(self.source_registry, plugin, source_cfg)
        results = []
        for cand in pulled.items:
            if verify_owner:
                verify_owner()
            try:
                res = await self.ingest_candidate(
                    cand, cand.extra.get("content_bytes"), character_id=character_id, auto_approve=auto_approve,
                    origin="pack", verify_owner=verify_owner,
                )
                reason = res.get("reason") or res.get("error") or res.get("item", {}).get("review_reason", "")
                results.append({"ref": cand.external_ref, "outcome": res["outcome"], "reason": reason})
            except (ValueError, LookupError) as err:
                results.append({"ref": cand.external_ref, "outcome": "failed", "reason": str(err)[:300]})
        return counts(results) | {"results": results}

    async def _safe_fetch_bytes(
        self, raw_url: str, *, headers: dict[str, str] | None = None, max_bytes: int = MAX_BYTES
    ) -> dict:
        return await safe_fetch_bytes(
            raw_url, headers=headers, max_bytes=max_bytes, http_client_factory=self._http_client_factory
        )

    def _background_allowed(self) -> bool:
        if asyncio.current_task() is not self._worker:
            return True
        operations = getattr(self.runtime, "operations", None)
        return operations is None or (operations.accepting_work and operations.autonomous_window_open())

    def _check_background(self):
        if not self._background_allowed():
            raise ValueError("已结束本轮自主采集，保存进度")

    async def _sync_via_plugin(self, sub: dict) -> dict:
        sub_id = sub["source_id"]
        plugin = source_plugin(self.source_registry, "subscription:" + sub["target_kind"])
        meta = {}
        cfg = {**sub, "fetch_bytes": self._safe_fetch_bytes, "browsing": self.browsing, "_meta": meta}
        pulled = await pull_candidates(self.source_registry, plugin, cfg, cursor=sub.get("last_cursor") or None)
        cursor = pulled.next_cursor if pulled.next_cursor is not None else sub.get("last_cursor", "")
        etag = meta.get("etag") or sub["last_etag"]
        evidence = SourceEvidence(plugin_id=plugin.meta.id, auth_revision=sub["auth_revision"])
        results, errors = [], []
        for cand in pulled.items:
            if not self._background_allowed():
                return counts(results) | {"source_id": sub_id, "status": "paused"}
            self._verify_source(evidence, sub_id)
            try:
                content = cand.extra.get("content_bytes")
                if content is None:
                    content = await read_image(self, plugin.meta.id, cand.source_url)
                result = await self.ingest_candidate(
                    cand, content, auto_approve=sub["auto_approve"], subscription_id=sub_id, origin="subscription",
                    auth_revision=sub["auth_revision"],
                )
                results.append(result)
            except Exception as err:
                errors.append(str(err)[:300])
                results.append({"outcome": "failed"})
        self._verify_source(evidence, sub_id)
        status = "not_modified" if meta.get("not_modified") else "ok"
        if errors:
            # Keep the last successful cursor. Replays deduplicate completed items.
            self._update_sync_state(sub_id, last_synced_at=time.time(), last_status="error", last_error=errors[0])
            return counts(results) | {"source_id": sub_id, "status": "error", "error": errors[0]}
        self._update_sync_state(
            sub_id, last_synced_at=time.time(), last_status=status, last_error="", last_etag=etag, last_cursor=cursor,
        )
        return counts(results) | {"source_id": sub_id, "status": status}

    async def sync_remote_feed(self, sub: dict) -> dict:
        return await self.sync_source(sub["source_id"])

    sync_bilibili_creator = sync_remote_feed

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
        revoke = any(
            key in updates and updates[key] != row[key]
            for key in ("enabled", "auto_approve", "license_name", "license_url", "license_note")
        )
        if revoke:
            updates.update(auth_revision=row["auth_revision"] + 1, last_cursor="", last_etag="", last_synced_at=None)
        cols = ", ".join(f"{k}=?" for k in updates)
        with self.store.db:
            self.store.db.execute(f"UPDATE meme_subscriptions SET {cols} WHERE source_id=?", (*updates.values(), source_id))
            if revoke:
                self.catalog.revoke_source(source_id)
        return format_source_row(self.store.one("SELECT * FROM meme_subscriptions WHERE source_id=?", (source_id,)))

    def delete_source(self, source_id: str) -> dict:
        if self.store.one("SELECT source_id FROM meme_subscriptions WHERE source_id=?", (source_id,)) is None:
            raise LookupError("未找到该订阅源")
        for q in self.store.all("SELECT queue_id, cached_blob FROM meme_harvest_queue WHERE subscription_id=?", (source_id,)):
            self._remove_pending_blob(q["cached_blob"])
        with self.store.db:
            self.store.db.execute("DELETE FROM meme_harvest_queue WHERE subscription_id=?", (source_id,))
            self.store.db.execute("DELETE FROM meme_subscriptions WHERE source_id=?", (source_id,))
            self.catalog.revoke_source(source_id)
        return {"source_id": source_id, "deleted": True}

    async def sync_source(self, source_id: str) -> dict:
        async with self._sync_lock:
            row = self.store.one("SELECT * FROM meme_subscriptions WHERE source_id=?", (source_id,))
            if row is None:
                raise LookupError("未找到该订阅源")
            if not row["enabled"]:
                return {"source_id": source_id, "status": "disabled"}
            sub = self._format_source_row(row) | {"auth_revision": row["auth_revision"]}
            try:
                return await self._sync_via_plugin(sub)
            except Exception as err:
                self._update_sync_state(source_id, last_synced_at=time.time(), last_status="error", last_error=str(err))
                return {"source_id": source_id, "status": "error", "error": str(err)}

    async def sync_all(self, *, only_due: bool = False) -> dict:
        queue = await self.drain_queue()
        now = time.time()
        rows = self.store.all("SELECT * FROM meme_subscriptions WHERE enabled=1 ORDER BY created_at ASC")
        results = []
        for row in rows:
            sub = self._format_source_row(row)
            if not self._background_allowed():
                break
            if only_due and sub["last_synced_at"] is not None and now - sub["last_synced_at"] < sub["sync_interval_hours"] * 3600:
                continue
            try:
                results.append(await self.sync_source(sub["source_id"]))
            except LookupError:
                continue
        return {
            "sources": results, "queue": queue,
            "auto_approved": sum(result.get("auto_approved", 0) for result in results),
            "added_inbox": queue["added_inbox"] + sum(result.get("added_inbox", 0) for result in results),
        }

    @staticmethod
    def _format_inbox_row(row: dict) -> dict:
        return format_inbox_row(row)

    def _visible_inbox(self, row):
        private = json.loads(row["evidence"]).get("private")
        return not private or private["character_id"] == self._resolved_character_id()

    def list_inbox(self, *, status: str = "pending") -> dict:
        rows = (
            self.store.all("SELECT * FROM meme_inbox ORDER BY created_at DESC, item_id ASC") if status == "all"
            else self.store.all("SELECT * FROM meme_inbox WHERE status=? ORDER BY created_at DESC, item_id ASC", (status,))
        )
        items = [self._format_inbox_row(row) for row in rows if self._visible_inbox(row)]
        retries = self.retry_summaries()
        return {
            "items": items, "total": len(items),
            "pending_count": sum(1 for item in items if item["status"] == "pending"),
            "retries": retries, "pending_vision_count": sum(r["status"] != "queued" for r in retries),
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
        if row is None or not self._visible_inbox(row):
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
        license_name: str | None = None, license_url: str | None = None, license_note: str | None = None,
        usage_scope: Literal["all_channels", "interaction_only"] | None = None, character_id: str | None = None,
        verify_owner: Callable[[], None] | None = None,
    ) -> dict:
        target_char_id = self._resolved_character_id(character_id)
        async with self._inbox_lock:
            row = self.store.one("SELECT * FROM meme_inbox WHERE item_id=? AND status='pending'", (item_id,))
            if row is None or not self._visible_inbox(row):
                raise LookupError("未找到待审表情或该条目已处理")
            _, content = self._read_inbox_blob(row)
            item = self._format_inbox_row(row)
            evidence = SourceEvidence.model_validate_json(row["evidence"])
            if item["usage_scope"] == "interaction_only" and usage_scope == "all_channels":
                raise ValueError("不可扩大原图允许的使用范围")
            scope = usage_scope or item["usage_scope"]
            original = item["license"]
            license_data = original
            if any((license_name, license_url, license_note)):
                update = {
                    key: value.strip() for key, value in (("name", license_name), ("url", license_url), ("note", license_note))
                    if value and value.strip() and value.strip() != original.get(key)
                }
                if not item["license_required"] and ("name" in update or "url" in update and original.get("url")):
                    raise ValueError("不能替换原始许可或链接")
                if update:
                    combined = original | update
                    combined["note"] = "原声明：" + json.dumps(original, ensure_ascii=False)
                    if update.get("note"):
                        combined["note"] += "\n号主补充：" + update["note"]
                    license_data = MemeLicense.model_validate(combined).model_dump()
            grant, reason = admission(
                origin="capture", authorized=True, usage_scope=scope, source_id=row["subscription_id"],
                private=evidence.private.model_dump() if evidence.private else None,
                license_name=license_data["name"],
            )
            if not grant:
                raise ValueError(reason)

            sub_id = row["subscription_id"]
            sub = self.store.one("SELECT auth_revision FROM meme_subscriptions WHERE source_id=?", (sub_id,))
            if sub:
                evidence = evidence.model_copy(update={"auth_revision": sub["auth_revision"]})

            def verify():
                if verify_owner:
                    verify_owner()
                current = self.store.one("SELECT status FROM meme_inbox WHERE item_id=?", (item_id,))
                if not current or current["status"] != "pending" or not self._visible_inbox(row):
                    raise ValueError("该条目已处理或失效")
                self._verify_source(evidence.model_copy(update={"passive": False}), sub_id)

            verify()
            changes = {key: value for key, value in dict(title=title, emotions=emotions, tags=tags, description=description,
                       caption_text=caption_text, usage_triggers=usage_triggers, meme_style=meme_style,
                       **(interaction_labels or {})).items() if value is not None and value != item.get(key)}
            asset = await self.catalog.register(
                target_char_id, content,
                title=_clean_title(title if title is not None else item["title"]),
                emotions=emotions if emotions is not None else item["emotions"],
                source=item["source"], license=license_data,
                tags=tags if tags is not None else item["tags"],
                description=description if description is not None else item["description"],
                caption_text=caption_text if caption_text is not None else item["caption_text"],
                usage_triggers=usage_triggers if usage_triggers is not None else item["usage_triggers"],
                meme_style=meme_style if meme_style is not None else item["meme_style"],
                interaction_labels={key: changes.get(key, item[key]) for key in INTERACTION_LABEL_FIELDS},
                manual_fields=changes.keys(), grant=grant, verify=verify,
                usage_scope=scope, dhash=item["dhash"],
            )
            return self._consume_inbox_row(item_id, row["blob_name"], {"item_id": item_id, "approved": True, "asset": asset})

    def ignore_inbox_item(self, item_id: str) -> dict:
        return self._dismiss_item(item_id, block=False)

    def reject_inbox_item(self, item_id: str) -> dict:
        return self._dismiss_item(item_id, block=True)

    def _dismiss_item(self, item_id, *, block):
        status = "rejected" if block else "ignored"
        with self.store._lock, self.store.db:
            row = self.store.one("SELECT * FROM meme_inbox WHERE item_id=? AND status='pending'", (item_id,))
            if not row or not self._visible_inbox(row):
                raise LookupError("未找到待审表情或该条目已处理")
            self.store.db.execute("UPDATE meme_inbox SET status=? WHERE item_id=?", (status, item_id))
            if block:
                source = json.loads(row["source"])
                self.catalog.record_rejected(
                    row["sha256"], row["dhash"], source_kind=source.get("kind", ""),
                    source_url=source.get("url", ""), owner="inbox:" + item_id,
                )
        return {"item_id": item_id, status: True, "sha256": row["sha256"], "status": status}

    def restore_inbox_item(self, item_id: str) -> dict:
        with self.store._lock, self.store.db:
            row = self.store.one("SELECT * FROM meme_inbox WHERE item_id=? AND status IN ('ignored','rejected')", (item_id,))
            if not row or not self._visible_inbox(row):
                raise LookupError("未找到可撤销的忽略或禁止记录")
            if row["blob_name"]:
                self._read_inbox_blob(row)
                self.store.db.execute("UPDATE meme_inbox SET status='pending' WHERE item_id=?", (item_id,))
            else:
                self.store.db.execute("DELETE FROM meme_inbox WHERE item_id=?", (item_id,))
            if row["status"] == "rejected":
                self.catalog.undo_rejection(row["sha256"], owner="inbox:" + item_id)
        return {"item_id": item_id, "restored": True, "status": "pending" if row["blob_name"] else "evicted"}

    def _consume_inbox_row(self, item_id: str, blob_name: str, result: dict) -> dict:
        with self.store.db:
            self.store.db.execute("DELETE FROM meme_inbox WHERE item_id=?", (item_id,))
        if not self.store.one("SELECT 1 FROM meme_inbox WHERE blob_name=?", (blob_name,)):
            self._unlink_inbox_blob(blob_name)
        return result

    async def batch_inbox_action(
        self, action: Literal["approve", "ignore", "reject"], item_ids: list[str], *,
        usage_scope: Literal["all_channels", "interaction_only"] | None = None, character_id: str | None = None,
        verify_owner: Callable[[], None] | None = None,
        edits: dict[str, dict] | None = None,
    ) -> dict:
        if action not in {"approve", "ignore", "reject"}:
            raise ValueError("批量操作须为 approve、ignore 或 reject")
        succeeded, failed = [], []
        for item_id in list(dict.fromkeys(str(i) for i in item_ids if str(i).strip()))[:100]:
            if verify_owner:
                verify_owner()
            try:
                if action == "approve":
                    patch = (edits or {}).get(item_id, {})
                    await self.approve_inbox_item(
                        item_id, **({"usage_scope": usage_scope} | patch), character_id=character_id, verify_owner=verify_owner,
                    )
                elif action == "ignore":
                    self.ignore_inbox_item(item_id)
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
            # Keep a revocable block even when MediaCache has reclaimed the preview.
            self.store.db.execute(
                f"UPDATE meme_inbox SET blob_name='' WHERE status='rejected' AND blob_name IN ({placeholders})",
                tuple(blob_names),
            )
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
                if self._background_allowed():
                    from ....core.turns import model_request_guard

                    with model_request_guard(self._check_background):
                        await self.sync_all(only_due=True)
            except Exception:
                pass
