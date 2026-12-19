"""Shared local meme assets with stable IDs.

Uploaded originals are durable library data, not an evictable cache. No network,
model, platform write, image generation or format conversion is performed here.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import time
import unicodedata
from contextlib import nullcontext
from typing import Annotated, Literal, Protocol, get_args
from urllib.parse import urlsplit
from uuid import NAMESPACE_URL, uuid4, uuid5

from pydantic import Field, field_validator

from ...core.meme_plugins import MemeStyle
from ...core.models import Emotion, StrictModel
from ...core.validation import linked
from ...infra.media.creative_space import budget
from .gallery_search import delete_gallery_fts_asset, sync_gallery_fts_asset
from .meme_curation import GalleryCuration, attach_grant, install_curation
from .meme_dhash import compute_dhash, dhash_matches
from .meme_inspection import MAX_BYTES, ImageInspector, _file_bytes, _format
from .meme_inspection import MAX_FRAMES as MAX_FRAMES
from .meme_inspection import MAX_PIXELS as MAX_PIXELS
from .meme_labels import INTERACTION_LABEL_FIELDS, MemeInteractionLabels
from .meme_policy import MemeGrant, UsageScope, access_view, allowed, audience_key

VALID_USAGE_SCOPES = frozenset(get_args(UsageScope))

ASSET_ID = re.compile(r"meme_[a-f0-9]{32}")
BLOB_NAME = re.compile(r"[a-f0-9]{64}\.(gif|png|jpg|webp)")
BUNDLED_MEME_NAME = re.compile(r"[a-z0-9-]+\.(gif|png|webp)")
ASSET_SELECT = (
    "SELECT a.*,l.tags,l.description,l.caption_text,l.usage_triggers,l.meme_style,"
    "l.interaction_labels,l.manual_fields,l.retagged_at,g.tier,g.max_scope,g.source_id AS grant_source,"
    "g.audience,g.character_id AS grant_character,g.restriction "
    "FROM meme_assets a LEFT JOIN meme_labels l USING(asset_id) LEFT JOIN meme_grants g USING(asset_id) "
)
PRESETS = {
    "idle": ["idle"],
    "talking": ["cheerful"],
    "cheerful": ["cheerful"],
    "angry": ["angry"],
    "confused": ["confused"],
    "gift": ["excited", "cheerful"],
}


def _validate_usage_scope(value: str) -> UsageScope:
    if value not in VALID_USAGE_SCOPES:
        raise ValueError("表情使用范围须为 all_channels 或 interaction_only")
    return value


class MemeSource(StrictModel):
    kind: Literal[
        "existing_user_assets", "user_upload", "licensed_pack", "generated",
        "remote_feed", "bilibili_comment", "bilibili_creator", "local_pack", "external_channel_ingest",
    ]
    author: str = Field(min_length=1, max_length=300)
    author_id: str = Field(default="", max_length=120)
    url: str = Field(default="", max_length=2048)
    revision: str = Field(default="", max_length=200)
    note: str = Field(default="", max_length=3000)

    @field_validator("url")
    @classmethod
    def provenance_url(cls, value):
        if value:
            try:
                parsed = urlsplit(value)
                if (
                    parsed.scheme not in {"https", "http"}
                    or not parsed.hostname
                    or parsed.username
                    or parsed.password
                ):
                    raise ValueError
            except ValueError:
                raise ValueError("出处只能是无凭证的HTTP(S)说明链接，不用于下载") from None
        return value


class MemeLicense(StrictModel):
    name: str = Field(min_length=1, max_length=300)
    url: str = Field(default="", max_length=2048)
    note: str = Field(default="", max_length=5000)

    _url = field_validator("url")(MemeSource.provenance_url.__func__)


class MemeSelection(StrictModel):
    asset_id: str | None = Field(pattern=r"^meme_[a-f0-9]{32}$")


def _dedup_clean_phrases(values: list[str], error_msg: str) -> list[str]:
    cleaned: dict[str, str] = {}
    for value in values:
        val = value.strip()
        if not val or re.search(r"[\x00-\x1f\x7f]", val):
            raise ValueError(error_msg)
        cleaned.setdefault(unicodedata.normalize("NFKC", val).casefold(), val)
    return list(cleaned.values())


class MemeLabels(MemeInteractionLabels):
    tags: list[Annotated[str, Field(min_length=1, max_length=40)]] = Field(default_factory=list, max_length=12)
    description: str = Field(default="", max_length=400)
    caption_text: str = Field(default_factory=str, max_length=240)
    usage_triggers: list[Annotated[str, Field(min_length=1, max_length=80)]] = Field(default_factory=list, max_length=8)
    meme_style: MemeStyle = Field(default_factory=lambda: "chibi_reaction")

    @field_validator("tags")
    @classmethod
    def normalize_tags(cls, values):
        return _dedup_clean_phrases(values, "题材标签须含文字且不含控制字符")

    @field_validator("usage_triggers")
    @classmethod
    def normalize_usage_triggers(cls, values):
        return _dedup_clean_phrases(values, "使用场景触发词须含文字且不含控制字符")

    @field_validator("description")
    @classmethod
    def normalize_description(cls, value):
        if re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", value):
            raise ValueError("画面描述含不支持的控制字符")
        return value.strip()

    @field_validator("caption_text")
    @classmethod
    def normalize_caption_text(cls, value):
        if re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", value):
            raise ValueError("图内文字含不支持的控制字符")
        return value.strip()


class MemeLabelEdit(MemeLabels):
    title: str | None = Field(default=None, min_length=1, max_length=120)
    emotions: list[Emotion] | None = Field(default=None, min_length=1)
    release_manual_fields: list[str] = Field(default_factory=list, max_length=20)

    @field_validator("release_manual_fields")
    @classmethod
    def validate_release_fields(cls, values):
        if set(values) - (set(MemeLabels.model_fields) | {"title", "emotions"}):
            raise ValueError("未知的标签字段")
        return values


class MemeProvider(Protocol):
    """Replaceable catalog contract. Future generators must register bytes first."""

    def list(self, character, *, include_disabled=False, usage_scope=None, audience=None, management=False) -> list[dict]: ...
    def blocked_bundled_memes(self) -> tuple[set[str], set[str]]: ...
    def read(self, asset_id, character, *, allow_disabled=False, audience=None) -> dict: ...
    def resolve(self, asset_id, character, *, allow_disabled=False, audience=None) -> dict: ...
    async def register(
        self, character, content, *, title, emotions, source, license, mime_type=None,
        enabled=True, tags=(), description="", import_id=None, usage_scope="all_channels", dhash=None,
        caption_text="", usage_triggers=(), meme_style="chibi_reaction",
        interaction_labels=None, manual_fields=(), grant=None, verify=None,
    ) -> dict: ...
    async def seed_existing(self, *, enabled=False) -> list[dict]: ...
    def enable(self, asset_id, enabled=True) -> dict: ...
    def set_usage_scope(self, asset_id, usage_scope) -> dict: ...
    def update_availability(self, asset_id, *, enabled=None, usage_scope=None) -> dict: ...
    def find_duplicate(self, sha256: str, dhash: str = "") -> dict | None: ...
    def is_rejected(self, sha256: str, dhash: str = "") -> bool: ...
    def record_rejected(
        self, sha256: str, dhash: str = "", *, source_kind: str = "", source_url: str = "", owner: str = ""
    ) -> dict: ...
    def delete(self, asset_id) -> dict: ...
    def pin(self, asset_id, character, owner, *, seconds=None, audience=None) -> None: ...
    def release(self, owner, *, keep_asset_id=None) -> None: ...
    def selection_schema(self, character, *, candidates=None) -> dict: ...
    def selection_prompt(self, character, *, candidates=None) -> str: ...
    def select(self, selection, character, *, offered_ids=None, audience=None) -> dict | None: ...
    def record_usage(self, asset_id, *, account_id="", character_id="", channel="", session_key="",
                     used_at=None, receipt_key=None, private=False, curation=None) -> dict: ...
    def management(self, character, *, usage_scope=None) -> list[dict]: ...
    def public_picker(self, character, *, usage_scope=None) -> list[dict]: ...
    def eligible(self, character, *, character_id, account_id, channel, session_key, private=False) -> list[dict]: ...
    def require_usage(self, asset_id, *, character_id, account_id, channel, session_key, private=False) -> dict: ...
    def curate(self, asset_id, command, *, source_authorized=None) -> dict: ...
    def revoke_source(self, source_id) -> int: ...
    def undo_rejection(self, sha256, *, owner) -> bool: ...


class MemeCatalog(GalleryCuration):
    def __init__(self, settings, store):
        self.settings, self.store = settings, store
        self.directory = settings.runtime / "memes"
        self.library = self.directory / "library"
        self._safe_directory()
        self.inspector, self.lock = ImageInspector(), asyncio.Lock()
        self.store.db.executescript("""
            CREATE TABLE IF NOT EXISTS meme_assets(
                asset_id TEXT PRIMARY KEY, title TEXT NOT NULL, emotions TEXT NOT NULL,
                sha256 TEXT NOT NULL, storage_kind TEXT NOT NULL, blob_name TEXT NOT NULL,
                image_info TEXT NOT NULL, bytes INTEGER NOT NULL, source TEXT NOT NULL,
                license TEXT NOT NULL, enabled INTEGER NOT NULL, deleted INTEGER NOT NULL DEFAULT 0,
                created_at REAL NOT NULL,
                usage_scope TEXT NOT NULL DEFAULT 'all_channels',
                dhash TEXT NOT NULL DEFAULT '');
            CREATE TABLE IF NOT EXISTS meme_pins(
                asset_id TEXT NOT NULL, owner TEXT NOT NULL, expires_at REAL,
                PRIMARY KEY(asset_id,owner));
            CREATE TABLE IF NOT EXISTS meme_labels(
                asset_id TEXT PRIMARY KEY REFERENCES meme_assets(asset_id),
                tags TEXT NOT NULL,description TEXT NOT NULL,
                caption_text TEXT NOT NULL DEFAULT '',
                usage_triggers TEXT NOT NULL DEFAULT '[]',
                meme_style TEXT NOT NULL DEFAULT 'chibi_reaction',
                interaction_labels TEXT NOT NULL DEFAULT '{}',
                manual_fields TEXT NOT NULL DEFAULT '[]',
                retagged_at REAL);
            CREATE TABLE IF NOT EXISTS meme_usage_log(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                account_id TEXT NOT NULL DEFAULT '',
                character_id TEXT NOT NULL DEFAULT '',
                channel TEXT NOT NULL DEFAULT '',
                session_key TEXT NOT NULL DEFAULT '',
                asset_id TEXT NOT NULL,
                used_at REAL NOT NULL,
                receipt_key TEXT);
            CREATE INDEX IF NOT EXISTS meme_usage_log_session_idx
                ON meme_usage_log(session_key, used_at DESC, id DESC);
            CREATE INDEX IF NOT EXISTS meme_usage_log_channel_idx
                ON meme_usage_log(channel, used_at DESC, id DESC);
            CREATE TABLE IF NOT EXISTS meme_rejected_hashes(
                id TEXT PRIMARY KEY,
                sha256 TEXT NOT NULL,
                dhash TEXT NOT NULL DEFAULT '',
                source_kind TEXT NOT NULL DEFAULT '',
                source_url TEXT NOT NULL DEFAULT '',
                rejected_at REAL NOT NULL);
            CREATE INDEX IF NOT EXISTS meme_rejected_hashes_sha256 ON meme_rejected_hashes(sha256);
        """)
        columns = {row["name"] for row in self.store.all("PRAGMA table_info(meme_assets)")}
        label_columns = {row["name"] for row in self.store.all("PRAGMA table_info(meme_labels)")}
        usage_columns = {row["name"] for row in self.store.all("PRAGMA table_info(meme_usage_log)")}
        with self.store.db:
            if "usage_scope" not in columns:
                self.store.db.execute(
                    "ALTER TABLE meme_assets ADD COLUMN usage_scope TEXT NOT NULL DEFAULT 'all_channels'"
                )
            if "dhash" not in columns:
                self.store.db.execute(
                    "ALTER TABLE meme_assets ADD COLUMN dhash TEXT NOT NULL DEFAULT ''"
                )
            if "caption_text" not in label_columns:
                self.store.db.execute(
                    "ALTER TABLE meme_labels ADD COLUMN caption_text TEXT NOT NULL DEFAULT ''"
                )
            if "usage_triggers" not in label_columns:
                self.store.db.execute(
                    "ALTER TABLE meme_labels ADD COLUMN usage_triggers TEXT NOT NULL DEFAULT '[]'"
                )
            if "meme_style" not in label_columns:
                self.store.db.execute(
                    "ALTER TABLE meme_labels ADD COLUMN meme_style TEXT NOT NULL DEFAULT 'chibi_reaction'"
                )
            for name, declaration in (("interaction_labels", "TEXT NOT NULL DEFAULT '{}'"),
                                      ("manual_fields", "TEXT NOT NULL DEFAULT '[]'"),
                                      ("retagged_at", "REAL")):
                if name not in label_columns:
                    self.store.db.execute(f"ALTER TABLE meme_labels ADD COLUMN {name} {declaration}")
            if "manual_fields" not in label_columns:
                # Older rows have no editor provenance. Keep existing non-empty labels until the
                # owner explicitly releases them; the new interaction fields remain available for VLM.
                for row in self.store.all("SELECT asset_id,tags,description,caption_text,usage_triggers,meme_style FROM meme_labels"):
                    preserved = ["title", "emotions", "meme_style"]
                    preserved.extend(key for key in ("description", "caption_text") if row[key])
                    preserved.extend(key for key in ("tags", "usage_triggers") if json.loads(row[key]))
                    self.store.db.execute("UPDATE meme_labels SET manual_fields=? WHERE asset_id=?",
                                          (json.dumps(preserved), row["asset_id"]))
            if "receipt_key" not in usage_columns:
                self.store.db.execute("ALTER TABLE meme_usage_log ADD COLUMN receipt_key TEXT")
            self.store.db.execute("CREATE UNIQUE INDEX IF NOT EXISTS meme_usage_receipt_idx "
                                  "ON meme_usage_log(account_id,channel,receipt_key) WHERE receipt_key IS NOT NULL")

        install_curation(self.store)

    def _safe_directory(self):
        for directory in (self.directory, self.library):
            if linked(directory):
                raise ValueError("表情图库不能使用链接或联接目录")
            directory.mkdir(exist_ok=True)
            if not directory.resolve().is_relative_to(self.settings.runtime.resolve()):
                raise ValueError("表情图库路径越界")

    def _character(self, character):
        identity = character.get("id") if isinstance(character, dict) else character
        if not isinstance(identity, str) or not re.fullmatch(r"[a-z0-9_-]{1,50}", identity):
            raise ValueError("角色身份无效")
        self.store.character(identity)
        return identity

    def _row(self, asset_id):
        if not isinstance(asset_id, str) or not ASSET_ID.fullmatch(asset_id):
            raise ValueError("只能选择已登记assetId，不接受URL或路径")
        row = self.store.one(ASSET_SELECT + "WHERE a.asset_id=? AND a.deleted=0", (asset_id,))
        if not row:
            raise ValueError("表情不存在或已删除")
        return row

    def _path(self, row):
        self._safe_directory()
        if row["storage_kind"] == "library" and BLOB_NAME.fullmatch(row["blob_name"]):
            path = self.library / row["blob_name"]
        elif row["storage_kind"] == "existing_user_assets" and row["blob_name"] in PRESETS:
            path = self.settings.root / "assets" / "whale" / (row["blob_name"] + ".gif")
        elif row["storage_kind"] == "existing_user_assets" and BUNDLED_MEME_NAME.fullmatch(row["blob_name"]):
            path = self.settings.root / "assets" / "whale" / "memes" / row["blob_name"]
        else:
            raise ValueError("表情存储标识无效")
        if any(linked(part) for part in (path, path.parent, path.parent.parent)):
            raise ValueError("表情文件不能使用链接")
        return path

    def _public(self, row):
        path = self._path(row)
        return {
            "asset_id": row["asset_id"],
            "access": access_view(row),
            "title": row["title"],
            "emotions": json.loads(row["emotions"]),
            "tags": json.loads(row["tags"] or "[]"),
            "description": row["description"] or "",
            "caption_text": row.get("caption_text") or "",
            "usage_triggers": json.loads(row.get("usage_triggers") or "[]"),
            "meme_style": row.get("meme_style") or "chibi_reaction",
            **MemeInteractionLabels.model_validate_json(row.get("interaction_labels") or "{}").model_dump(),
            "manual_fields": json.loads(row.get("manual_fields") or "[]"),
            "retagged_at": row.get("retagged_at"),
            "sha256": row["sha256"],
            "dhash": row.get("dhash") or "",
            "usage_scope": row.get("usage_scope") or "all_channels",
            "bytes": row["bytes"],
            "storage_kind": row["storage_kind"],
            **json.loads(row["image_info"]),
            "source": json.loads(row["source"]),
            "license": json.loads(row["license"]),
            "enabled": bool(row["enabled"]),
            "missing": not path.is_file(),
        }

    def list(self, character, *, include_disabled=False, usage_scope=None, audience=None, management=False):
        role = self._character(character)
        if audience and audience.get("character_id") != role:
            raise ValueError("会话不属于当前角色")
        if usage_scope is not None:
            _validate_usage_scope(usage_scope)
            rows = self.store.all(
                ASSET_SELECT
                + "WHERE a.deleted=0 AND (? OR a.enabled=1) AND a.usage_scope=? ORDER BY a.created_at,a.asset_id",
                (int(include_disabled), usage_scope),
            )
        else:
            rows = self.store.all(
                ASSET_SELECT + "WHERE a.deleted=0 AND (? OR a.enabled=1) ORDER BY a.created_at,a.asset_id",
                (int(include_disabled),),
            )
        return [
            self._public(row) for row in rows
            if (not row.get("audience") or row["grant_character"] == role and (management or allowed(row, audience)))
            and (include_disabled or allowed(row, audience))
        ]

    @staticmethod
    def _metadata(title, emotions, source, license):
        if (
            not isinstance(title, str)
            or not 0 < len(title.strip()) <= 120
            or re.search(r"[\x00-\x1f\x7f]", title)
        ):
            raise ValueError("表情名称须为1到120字且不含控制字符")
        if (
            not isinstance(emotions, list)
            or not 0 < len(emotions) <= len(get_args(Emotion))
            or any(item not in get_args(Emotion) for item in emotions)
            or len(emotions) != len(set(emotions))
        ):
            raise ValueError("表情情绪须使用现有Emotion ID且不重复")
        source_data = MemeSource.model_validate(source).model_dump()
        if not source_data.get("author_id"):
            source_data.pop("author_id", None)
        return (
            title.strip(),
            source_data,
            MemeLicense.model_validate(license).model_dump(),
        )

    def _insert(
        self, asset_id, title, emotions, digest, kind, name, info, size, source, license, enabled, labels,
        *, usage_scope="all_channels", dhash="", manual_fields=(), grant=None
    ):
        usage_scope = _validate_usage_scope(usage_scope)
        with self.store.db:
            self.store.db.execute(
                "INSERT INTO meme_assets("
                "asset_id,title,emotions,sha256,storage_kind,blob_name,image_info,bytes,"
                "source,license,enabled,deleted,created_at,usage_scope,dhash"
                ") VALUES(?,?,?,?,?,?,?,?,?,?,?,0,?,?,?)",
                (
                    asset_id,
                    title,
                    json.dumps(emotions),
                    digest,
                    kind,
                    name,
                    json.dumps(info),
                    size,
                    json.dumps(source, ensure_ascii=False),
                    json.dumps(license, ensure_ascii=False),
                    int(enabled),
                    time.time(),
                    usage_scope,
                    dhash or "",
                ),
            )
            self._save_labels(asset_id, labels, manual_fields=manual_fields)
            attach_grant(self.store.db, asset_id, grant)

    async def register(
        self, character, content, *, title, emotions, source, license, mime_type=None,
        enabled=True, tags=(), description="", import_id=None, usage_scope="all_channels", dhash=None,
        caption_text="", usage_triggers=(), meme_style="chibi_reaction",
        interaction_labels=None, manual_fields=(), grant=None, verify=None,
    ):
        role = self._character(character)
        usage_scope = _validate_usage_scope(usage_scope)
        if grant is not None:
            grant = MemeGrant.model_validate(grant)
            if grant.character_id and grant.character_id != role:
                raise ValueError("不能为其他角色登记私图")
            if grant.usage_scope == "interaction_only":
                usage_scope = "interaction_only"
        title, source, license = self._metadata(title, emotions, source, license)
        labels = MemeLabels(
            tags=list(tags),
            description=description,
            caption_text=caption_text,
            usage_triggers=list(usage_triggers),
            meme_style=meme_style,
            **MemeInteractionLabels.model_validate(interaction_labels or {}).model_dump(),
        )
        if type(enabled) is not bool:
            raise ValueError("启用状态须为布尔值")
        try:
            info = await self.inspector.inspect(content, mime=mime_type)
        except ValueError as error:
            raise ValueError(f"表情「{title}」：{error}") from error
        computed_dhash = compute_dhash(content) if dhash is None else str(dhash)
        digest = hashlib.sha256(content).hexdigest()
        name = digest + "." + info.pop("extension")
        identity = uuid5(NAMESPACE_URL, "tuber-studio:gallery-import:" + import_id) if import_id else uuid4()
        asset_id = "meme_" + identity.hex
        async with self.lock:
            self._safe_directory()
            if verify:
                verify()
            if self.is_rejected(digest, computed_dhash):
                raise ValueError("该素材已禁止再次采集")
            if grant is None and self.store.one(
                "SELECT 1 FROM meme_grants g JOIN meme_assets a USING(asset_id) WHERE a.sha256=? "
                "AND (g.audience<>'' OR g.restriction<>'' OR g.max_scope='interaction_only')", (digest,),
            ):
                raise ValueError("不能通过重新登记扩大已有授权")
            if import_id and (existing := self.store.one("SELECT sha256 FROM meme_assets WHERE asset_id=?", (asset_id,))):
                if existing["sha256"] != digest:
                    raise ValueError("同一次导入的原文件发生变化，请重新选择文件")
                if grant:
                    matched = self._match_import(digest, grant, asset_id)
                    if not matched:
                        raise ValueError("本次导入的原会话或授权已变化")
                    return matched
                return self._public(self._row(asset_id))
            if grant and (matched := self._match_import(digest, grant)):
                return matched
            if self.store.one("SELECT COUNT(*) AS n FROM meme_assets WHERE deleted=0")["n"] >= 1024:
                raise ValueError("图库最多1024个条目，请先删除不需要的表情")
            path, temporary = self.library / name, self.library / (".upload-" + uuid4().hex)
            created = False
            try:
                if linked(path):
                    raise ValueError("表情目标不能使用链接")
                if path.exists():
                    if hashlib.sha256(_file_bytes(path)).hexdigest() != digest:
                        raise ValueError("已有同名表情文件完整性异常")
                else:
                    with budget(self.store, len(content), purpose="gallery"):
                        with temporary.open("xb") as handle:
                            handle.write(content)
                        temporary.replace(path)
                        created = True
                self._insert(
                    asset_id,
                    title,
                    emotions,
                    digest,
                    "library",
                    name,
                    info,
                    len(content),
                    source,
                    license,
                    enabled,
                    labels,
                    usage_scope=usage_scope,
                    dhash=computed_dhash,
                    manual_fields=manual_fields, grant=grant,
                )
            except BaseException:
                if created and not self.store.one(
                    "SELECT asset_id FROM meme_assets WHERE blob_name=? AND deleted=0", (name,)
                ):
                    path.unlink(missing_ok=True)
                raise
            finally:
                temporary.unlink(missing_ok=True)
        public_asset = self._public(self._row(asset_id))
        sync_gallery_fts_asset(self.store, public_asset)
        return public_asset

    async def seed_existing(self, *, enabled=False):
        """Register the locally bundled GIFs and reaction images once."""
        self._character("whale")
        manifest_path = self.settings.root / "assets/whale/manifest.json"
        if linked(manifest_path) or linked(manifest_path.parent) or linked(manifest_path.parent.parent):
            raise ValueError("已有表情manifest不能使用链接")
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        attribution = manifest["attribution"]["images"]
        presets = [
            {"id": name, "title": name, "emotions": emotions, "file": manifest_path.parent / (name + ".gif"),
             "storage_name": name, "enabled": enabled,
             "entry": next((item for item in manifest["entries"] if item["id"] == name), {})}
            for name, emotions in PRESETS.items()
        ]
        credits = {}
        reactions = manifest_path.parent / "memes" / "manifest.json"
        if reactions.is_file():
            if linked(reactions) or linked(reactions.parent):
                raise ValueError("已有表情manifest不能使用链接")
            catalog = json.loads(reactions.read_text(encoding="utf-8"))
            credits = catalog.get("sources", {})
            for entry in catalog["entries"]:
                name = entry["path"]
                if not BUNDLED_MEME_NAME.fullmatch(name):
                    raise ValueError("已有表情文件名无效")
                presets.append(entry | {"file": reactions.parent / name, "storage_name": name,
                                        "enabled": True, "entry": entry})
        pet_license = {
            "name": attribution["license"],
            "url": attribution["repository"] + "/blob/" + attribution["revision"] + "/LICENSE",
            "note": "完整来源声明：" + attribution["license_path"] + "；" + attribution["asset_license_path"]
            + "。底层社区参考见项目素材清单，包含第三方来源。",
        }
        for preset in presets:
            asset_id = "meme_" + uuid5(NAMESPACE_URL, "tuber-studio:existing-whale-meme:" + preset["id"]).hex
            entry = preset["entry"]
            if "credit" in entry:
                credit = credits[entry["credit"]]
                license = credit["license"]
                kind = "licensed_pack"
            else:
                if not entry["source"].startswith(f"{attribution['repository']}/blob/{attribution['revision']}/"):
                    raise ValueError("其他来源的内置表情须登记自己的作者、修订与许可")
                credit, license, kind = attribution, pet_license, "existing_user_assets"
            source = {
                "kind": kind,
                "author": credit["author"],
                "url": entry["source"],
                "revision": credit["revision"],
                "note": entry.get("note") or "项目现有素材，保留登记时的图像字节。",
            }
            labels = MemeLabels(tags=entry.get("tags", []), description=entry.get("description", ""))
            async with self.lock:
                existing = self.store.one(ASSET_SELECT + "WHERE a.asset_id=?", (asset_id,))
                if existing is None:
                    try:
                        content = _file_bytes(preset["file"])
                        info = await self.inspector.inspect(content)
                    except (FileNotFoundError, ValueError) as error:
                        reason = "缺少图片文件，未登记" if isinstance(error, FileNotFoundError) else str(error)
                        raise ValueError(f"内置表情「{preset['title']}」（{preset['file'].name}）：{reason}") from error
                    info.pop("extension")
                    self._insert(
                        asset_id,
                        preset["title"],
                        preset["emotions"],
                        hashlib.sha256(content).hexdigest(),
                        "existing_user_assets",
                        preset["storage_name"],
                        info,
                        len(content),
                        source,
                        license,
                        preset["enabled"],
                        labels,
                        dhash=compute_dhash(content),
                    )
                elif not existing["deleted"]:
                    if existing["tags"] is None:
                        self.update_labels(asset_id, labels, manual=False)
                    if not (existing.get("dhash") or "") or existing["dhash"].count(":") == 1:
                        try:
                            content = _file_bytes(preset["file"])
                            self.store.execute(
                                "UPDATE meme_assets SET dhash=? WHERE asset_id=?",
                                (compute_dhash(content), asset_id),
                            )
                        except (OSError, ValueError):
                            pass
        for row in self.store.all("SELECT * FROM meme_assets WHERE deleted=0 AND (dhash IS NULL OR dhash='' OR length(dhash)=33)"):
            try:
                content = _file_bytes(self._path(row))
                self.store.execute(
                    "UPDATE meme_assets SET dhash=? WHERE asset_id=?",
                    (compute_dhash(content), row["asset_id"]),
                )
            except (OSError, ValueError):
                continue
        return self.list("whale", include_disabled=True)

    def enable(self, asset_id, enabled=True):
        return self.update_availability(asset_id, enabled=enabled)

    def set_usage_scope(self, asset_id, usage_scope):
        return self.update_availability(asset_id, usage_scope=usage_scope)

    def update_availability(self, asset_id, *, enabled=None, usage_scope=None):
        if enabled is None and usage_scope is None:
            raise ValueError("至少需要提供 enabled 或 usage_scope")
        row = self._row(asset_id)
        if enabled and row.get("restriction"):
            raise ValueError("请先核实来源并恢复素材使用授权")
        if usage_scope == "all_channels" and row.get("max_scope") == "interaction_only":
            raise ValueError("不能超过素材原始许可范围")
        updates, params = [], []
        if enabled is not None:
            if type(enabled) is not bool:
                raise ValueError("启用状态须为布尔值")
            updates.append("enabled=?")
            params.append(int(enabled))
        if usage_scope is not None:
            updates.append("usage_scope=?")
            params.append(_validate_usage_scope(usage_scope))
        params.append(asset_id)
        self.store.execute(f"UPDATE meme_assets SET {', '.join(updates)} WHERE asset_id=?", tuple(params))
        result = self._public(self._row(asset_id))
        sync_gallery_fts_asset(self.store, result)
        return result

    def find_duplicate(self, sha256: str, dhash: str = "") -> dict | None:
        if isinstance(sha256, str) and sha256.strip():
            row = self.store.one(
                ASSET_SELECT + "WHERE a.deleted=0 AND a.sha256=? ORDER BY a.created_at,a.asset_id LIMIT 1",
                (sha256.strip().lower(),),
            )
            if row:
                return self._public(row)
        if isinstance(dhash, str) and dhash.strip():
            for row in self.store.all(
                ASSET_SELECT + "WHERE a.deleted=0 AND a.dhash != '' ORDER BY a.created_at,a.asset_id"
            ):
                if dhash_matches(dhash, row["dhash"]):
                    return self._public(row)
        return None

    def is_rejected(self, sha256: str, dhash: str = "") -> bool:
        if isinstance(sha256, str) and sha256.strip():
            if self.store.one("SELECT 1 FROM meme_rejected_hashes WHERE sha256=? LIMIT 1", (sha256.strip().lower(),)):
                return True
        if isinstance(dhash, str) and dhash.strip():
            for row in self.store.all("SELECT dhash FROM meme_rejected_hashes WHERE dhash != ''"):
                if dhash_matches(dhash, row["dhash"]):
                    return True
        return False

    def record_rejected(
        self, sha256: str, dhash: str = "", *, source_kind: str = "", source_url: str = "", owner: str = ""
    ) -> dict:
        if not isinstance(sha256, str) or not sha256.strip():
            raise ValueError("sha256 不能为空")
        digest = sha256.strip().lower()
        clean_dhash = dhash.strip().lower() if isinstance(dhash, str) else ""
        clean_kind = str(source_kind or "")[:120]
        clean_url = str(source_url or "")[:2048]
        now = time.time()
        with self.store._lock, nullcontext() if self.store.db.in_transaction else self.store.db:
            existing = self.store.one(
                "SELECT * FROM meme_rejected_hashes WHERE sha256=? AND owner=? LIMIT 1", (digest, owner),
            )
            if existing:
                self.store.db.execute(
                    "UPDATE meme_rejected_hashes SET dhash=?, source_kind=?, source_url=?, rejected_at=? WHERE id=?",
                    (clean_dhash or existing["dhash"], clean_kind or existing["source_kind"],
                     clean_url or existing["source_url"], now, existing["id"]),
                )
                row_id = existing["id"]
            else:
                row_id = "rej_" + uuid4().hex
                self.store.db.execute(
                    "INSERT INTO meme_rejected_hashes(id,sha256,dhash,source_kind,source_url,rejected_at,owner) "
                    "VALUES(?,?,?,?,?,?,?)",
                    (row_id, digest, clean_dhash, clean_kind, clean_url, now, owner),
                )
        return self.store.one("SELECT * FROM meme_rejected_hashes WHERE id=?", (row_id,))

    def label(self, asset_id, labels):
        return self.update_labels(asset_id, labels)

    def update_labels(
        self, asset_id, labels=None, *, title=None, emotions=None, tags=None,
        description=None, caption_text=None, usage_triggers=None, meme_style=None,
        interaction_labels=None, manual=True, retagged=False, release_manual_fields=(),
    ):
        row = self._row(asset_id)
        if not manual and (row.get("restriction") or row.get("audience")):
            raise ValueError("授权已撤回或限原会话，不能自动更新标签")
        current = self._public(row)
        locked = set(current["manual_fields"])
        if labels is not None:
            patch = MemeLabels.model_validate(labels).model_dump(exclude_unset=True)
        else:
            patch = {key: value for key, value in {
                "tags": list(tags) if tags is not None else None, "description": description, "caption_text": caption_text,
                "usage_triggers": list(usage_triggers) if usage_triggers is not None else None, "meme_style": meme_style,
            }.items() if value is not None}
            if interaction_labels is not None:
                patch.update(MemeInteractionLabels.model_validate(interaction_labels).model_dump(exclude_unset=True))
        if manual:
            locked.update(key for key, value in patch.items() if value != current.get(key))
        else:
            patch = {key: val for key, val in patch.items() if key not in locked}
            title = None if "title" in locked else title
            emotions = None if "emotions" in locked else emotions
        validated = MemeLabels.model_validate({key: patch.get(key, current[key]) for key in MemeLabels.model_fields})
        new_title = None
        if title is not None:
            if not isinstance(title, str) or not 0 < len(title.strip()) <= 120 or re.search(r"[\x00-\x1f\x7f]", title):
                raise ValueError("表情名称须为1到120字且不含控制字符")
            new_title = title.strip()
            if manual and new_title != current["title"]:
                locked.add("title")
        new_emotions = None
        if emotions is not None:
            if (
                not isinstance(emotions, list) or not 0 < len(emotions) <= len(get_args(Emotion))
                or any(item not in get_args(Emotion) for item in emotions) or len(emotions) != len(set(emotions))
            ):
                raise ValueError("表情情绪须使用现有Emotion ID且不重复")
            new_emotions = emotions
            if manual and new_emotions != current["emotions"]:
                locked.add("emotions")
        locked.difference_update(release_manual_fields)
        with self.store.db:
            if new_title is not None or new_emotions is not None:
                self.store.db.execute(
                    "UPDATE meme_assets SET title=?, emotions=? WHERE asset_id=?",
                    (new_title if new_title is not None else row["title"],
                     json.dumps(new_emotions) if new_emotions is not None else row["emotions"], asset_id),
                )
            self._save_labels(asset_id, validated, manual_fields=locked,
                              retagged_at=time.time() if retagged else current["retagged_at"])
        updated = self._public(self._row(asset_id))
        sync_gallery_fts_asset(self.store, updated)
        return updated

    def _save_labels(self, asset_id, labels, *, manual_fields=(), retagged_at=None):
        self.store.db.execute(
            "INSERT INTO meme_labels(asset_id,tags,description,caption_text,usage_triggers,meme_style,"
            "interaction_labels,manual_fields,retagged_at) VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(asset_id) DO UPDATE SET "
            "tags=excluded.tags, description=excluded.description, caption_text=excluded.caption_text, "
            "usage_triggers=excluded.usage_triggers, meme_style=excluded.meme_style, "
            "interaction_labels=excluded.interaction_labels, manual_fields=excluded.manual_fields,"
            "retagged_at=excluded.retagged_at",
            (asset_id, json.dumps(labels.tags, ensure_ascii=False), labels.description, labels.caption_text,
             json.dumps(labels.usage_triggers, ensure_ascii=False), labels.meme_style,
             json.dumps(labels.model_dump(include=INTERACTION_LABEL_FIELDS), ensure_ascii=False),
             json.dumps(sorted(set(manual_fields))), retagged_at),
        )

    def record_usage(
        self, asset_id: str, *, account_id: str = "", character_id: str = "",
        channel: str = "", session_key: str = "", used_at: float | None = None, receipt_key: str | None = None,
        private: bool = False, curation: dict | None = None,
    ) -> dict:
        if not isinstance(asset_id, str) or not ASSET_ID.fullmatch(asset_id):
            raise ValueError("只能记录已登记 assetId 的表情使用")
        ts = time.time() if used_at is None else float(used_at)
        acct, char_id = str(account_id or "").strip()[:120], str(character_id or "").strip()[:80]
        chan, sess = str(channel or "").strip()[:80], str(session_key or "").strip()[:240]
        receipt = str(receipt_key or "").strip() or None
        if receipt and len(receipt) > 240:
            raise ValueError("表情使用回执标识过长")
        with self.store._lock, nullcontext() if self.store.db.in_transaction else self.store.db:
            if receipt:
                existing = self.store.one(
                    "SELECT * FROM meme_usage_log WHERE account_id=? AND channel=? AND receipt_key=?",
                    (acct, chan, receipt),
                )
                if existing:
                    if existing["asset_id"] != asset_id:
                        raise ValueError("同一表情使用回执对应不同素材")
                    if existing["character_id"] != char_id or existing["session_key"] != sess:
                        raise ValueError("同一表情使用回执不能跨角色或会话复用")
                    return existing
            scope = dict(account_id=acct, character_id=char_id, channel=chan, session_key=sess, private=private)
            grant = self.store.one("SELECT audience FROM meme_grants WHERE asset_id=?", (asset_id,))
            if grant and grant["audience"] and (private is not True or audience_key(scope) != grant["audience"]):
                raise ValueError("私图回执不属于原会话")
            cur = self.store.db.execute(
                "INSERT INTO meme_usage_log(account_id,character_id,channel,session_key,asset_id,used_at,receipt_key) "
                "VALUES(?,?,?,?,?,?,?)", (acct, char_id, chan, sess, asset_id, ts, receipt),
            )
            row_id = int(cur.lastrowid)
            if receipt:
                self._on_delivery(asset_id, scope, ts, curation)
        return {"id": row_id, "account_id": acct, "character_id": char_id, "channel": chan,
                "session_key": sess, "asset_id": asset_id, "used_at": ts, "receipt_key": receipt}

    def recent_usage(
        self, *, session_key: str | None = None, channel: str | None = None,
        character_id: str | None = None, account_id: str | None = None,
        since: float | None = None, limit: int = 100,
    ) -> list[dict]:
        clauses, params = [], []
        for col, val in (("session_key", session_key), ("channel", channel),
                         ("character_id", character_id), ("account_id", account_id)):
            if val is not None:
                clauses.append(f"{col}=?")
                params.append(str(val))
        if since is not None:
            clauses.append("used_at>=?")
            params.append(float(since))
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        bounded = max(1, min(int(limit), 500))
        return self.store.all(
            f"SELECT * FROM meme_usage_log {where} ORDER BY used_at DESC, id DESC LIMIT ?", (*params, bounded),
        )

    def resolve(self, asset_id, character, *, allow_disabled=False, audience=None):
        asset = self._resolve(asset_id, character, allow_disabled=allow_disabled, audience=audience)
        self._checked_content(asset)
        return asset

    def _resolve(self, asset_id, character, *, allow_disabled=False, audience=None):
        if type(allow_disabled) is not bool:
            raise ValueError("预览权限标志须为布尔值")
        role = self._character(character)
        row = self._row(asset_id)
        if row.get("audience") and row["grant_character"] != role:
            raise ValueError("私图不属于当前角色")
        if not allow_disabled and not allowed(row, audience):
            raise ValueError("表情未启用或当前会话未获得使用授权")
        path = self._path(row)
        if not path.is_file() or path.stat().st_size != row["bytes"] or not 0 < row["bytes"] <= MAX_BYTES:
            raise ValueError("表情文件缺失或大小已变化")
        return self._public(row) | {"path": path}

    @staticmethod
    def _checked_content(asset):
        content = _file_bytes(asset["path"])
        if len(content) != asset["bytes"] or hashlib.sha256(content).hexdigest() != asset["sha256"]:
            raise ValueError("表情字节完整性已变化，未使用")
        _format(content, asset["mime_type"])
        return content

    def read(self, asset_id, character, *, allow_disabled=False, audience=None):
        asset = self._resolve(asset_id, character, allow_disabled=allow_disabled, audience=audience)
        content = self._checked_content(asset)
        asset.pop("path")
        return {"asset": asset, "content": content, "mime_type": asset["mime_type"]}

    def selection_schema(self, character, *, candidates=None):
        items = self.list(character) if candidates is None else candidates
        ids = [item["asset_id"] for item in items if not item["missing"]]
        choice = [{"type": "null"}] + ([{"type": "string", "enum": ids}] if ids else [])
        return {
            "type": "object",
            "additionalProperties": False,
            "required": ["asset_id"],
            "properties": {"asset_id": {"anyOf": choice}},
        }

    def selection_prompt(self, character, *, candidates=None):
        items = self.list(character) if candidates is None else candidates
        opt_fields = {"tags", "description", "caption_text", "usage_triggers", *INTERACTION_LABEL_FIELDS}
        fields = ("asset_id", "title", "emotions", "tags", "description", "caption_text", "usage_triggers", "meme_style",
                  *sorted(INTERACTION_LABEL_FIELDS))
        cleaned = [
            {k: row[k] for k in fields if k in row and (k not in opt_fields or row[k])}
            for row in items if not row["missing"]
        ]
        return "asset_id填写一项候选ID或null。当前角色的候选表情：" + json.dumps(cleaned, ensure_ascii=False)

    def select(self, selection, character, *, offered_ids=None, audience=None):
        if selection is None:
            return None
        value = MemeSelection.model_validate(selection)
        if value.asset_id is None:
            return None
        if offered_ids is not None and value.asset_id not in offered_ids:
            raise ValueError("表情不是本次提供的候选assetId")
        return self.read(value.asset_id, character, audience=audience)["asset"]

    def pin(self, asset_id, character, owner, *, seconds=None, audience=None):
        self.read(asset_id, character, audience=audience)
        if not isinstance(owner, str) or not 0 < len(owner) <= 160:
            raise ValueError("表情占用标识无效")
        if seconds is not None and (type(seconds) not in (int, float) or not 0 < seconds <= 31 * 86400):
            raise ValueError("表情占用期限无效")
        self.store.execute(
            "INSERT INTO meme_pins VALUES(?,?,?) ON CONFLICT(asset_id,owner) DO UPDATE SET expires_at=excluded.expires_at",
            (asset_id, owner, None if seconds is None else time.time() + seconds),
        )

    def release(self, owner, *, keep_asset_id=None):
        if keep_asset_id is not None and (
            not isinstance(keep_asset_id, str) or not ASSET_ID.fullmatch(keep_asset_id)
        ):
            raise ValueError("保留的表情必须为已登记assetId格式")
        if keep_asset_id is None:
            self.store.execute("DELETE FROM meme_pins WHERE owner=?", (owner,))
        else:
            self.store.execute("DELETE FROM meme_pins WHERE owner=? AND asset_id!=?", (owner, keep_asset_id))

    def delete(self, asset_id):
        row = self._row(asset_id)
        if row["enabled"]:
            raise ValueError("删除前请先禁用表情")
        if row.get("restriction") == "blocked":
            raise ValueError("请先解除禁止，以保留撤销入口")
        if self.store.one("SELECT 1 FROM meme_usage_log WHERE asset_id=? AND receipt_key IS NOT NULL", (asset_id,)):
            raise ValueError("已有送达回执，请撤销使用授权并保留原件")
        if self.store.one("SELECT 1 FROM meme_preferences WHERE asset_id=? AND favorite=1", (asset_id,)):
            raise ValueError("素材仍被角色收藏，请先取消收藏")
        has_jobs = self.store.one("SELECT 1 FROM sqlite_master WHERE type='table' AND name='operation_image_jobs'")
        for table, field, path in (("drafts", "image_ref", "$"), ("dm_drafts", "image_ref", "$"),
                                   ("dynamic_posts", "image_ref", "$"), ("browsing_intents", "target", "$.image_ref")):
            if field not in {column["name"] for column in self.store.all(f"PRAGMA table_info({table})")}:
                continue
            references = [f"json_extract({field},'{path}.asset_id')=:asset"]
            if has_jobs:
                references.append(f"json_extract({field},'{path}.job_id') IN "
                                  "(SELECT job_id FROM operation_image_jobs WHERE status='gallery' "
                                  "AND json_extract(brief,'$.asset_id')=:asset)")
            if self.store.one(f"SELECT 1 FROM {table} WHERE status IN "
                              "('pending_review','approved','publishing','publish_uncertain') AND ("
                              + " OR ".join(references) + ") LIMIT 1", {"asset": asset_id}):
                raise ValueError("表情正在被草稿或发送任务使用，不能删除")
        if self.store.one(
            "SELECT owner FROM meme_pins WHERE asset_id=? AND (expires_at IS NULL OR expires_at>?)",
            (asset_id, time.time()),
        ):
            raise ValueError("表情正在被草稿或发送任务使用，不能删除")
        path = self._path(row)
        if row["storage_kind"] == "library" and not self.store.one(
            "SELECT asset_id FROM meme_assets WHERE blob_name=? AND deleted=0 AND asset_id!=?",
            (row["blob_name"], asset_id),
        ):
            path.unlink(missing_ok=True)
        self.store.execute("UPDATE meme_assets SET deleted=1 WHERE asset_id=?", (asset_id,))
        delete_gallery_fts_asset(self.store, asset_id)
        return {"asset_id": asset_id, "deleted": True, "original_project_asset_removed": False}
