"""Pull-mode MemeSourcePlugin for local directories, .zip archives, and uploaded file batches."""

from __future__ import annotations

import hashlib
import io
import json
import stat
import zipfile
from collections import Counter
from pathlib import Path, PurePosixPath
from typing import Any

from .....core.meme_plugins import MemeCandidate, MemePullResult, TagMode
from .....core.plugins import PluginHealth, PluginMeta
from .....core.validation import linked
from ...memes import MAX_BYTES

IMAGE_EXTS = frozenset({".png", ".jpg", ".jpeg", ".gif", ".webp"})
MAX_MANIFEST_BYTES = 4 * 1024 * 1024
DEFAULT_MAX_FILES = 200
DEFAULT_MAX_TOTAL_BYTES = 128 * 1024 * 1024


def _normalize_tag_mode(raw: Any, default: TagMode = "vlm_overwrite") -> TagMode:
    if raw in ("vlm_overwrite", "vlm_enrich", "trust_manifest"):
        return raw
    return default


def _safe_zip_member_rel(raw_name: str) -> str | None:
    cleaned = raw_name.replace("\\", "/").strip()
    if not cleaned or cleaned.endswith("/") or cleaned.startswith("/") or "\x00" in cleaned:
        return None
    if ":" in cleaned.split("/", 1)[0]:
        return None
    posix = PurePosixPath(cleaned)
    if any(part in {"", ".", ".."} for part in posix.parts):
        return None
    return posix.as_posix()


def _parse_manifest_entries(raw_bytes: bytes) -> tuple[dict[str, dict[str, Any]], dict[str, Any]]:
    if len(raw_bytes) > MAX_MANIFEST_BYTES:
        raise ValueError("本地图包 manifest.json 超过 4 MiB 上限")
    try:
        payload = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"本地图包 manifest.json 解析失败: {exc}") from None

    credits: dict[str, Any] = {}
    if isinstance(payload, list):
        entries = payload
    elif isinstance(payload, dict) and isinstance(payload.get("entries"), list):
        entries = payload["entries"]
        if isinstance(payload.get("sources"), dict):
            credits = payload["sources"]
    else:
        return {}, {}

    by_path: dict[str, dict[str, Any]] = {}
    by_basename: dict[str, list[dict[str, Any]]] = {}
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        raw_path = str(entry.get("path") or entry.get("file") or entry.get("filename") or "").strip()
        rel = _safe_zip_member_rel(raw_path) if raw_path else None
        if rel:
            if rel in by_path:
                raise ValueError(f"本地图包清单重复文件: {rel}")
            by_path[rel] = entry
            by_basename.setdefault(PurePosixPath(rel).name, []).append(entry)
    for name, matches in by_basename.items():
        if len(matches) == 1:
            by_path.setdefault(name, matches[0])
    return by_path, credits


def _check_no_links_under(root: Path, target: Path) -> None:
    cur = target
    while True:
        if linked(cur):
            raise ValueError(f"本地图包拒绝符号链接或联接: {cur}")
        if cur == root:
            break
        parent = cur.parent
        if parent == cur:
            break
        cur = parent


def _iter_directory_files(
    root: Path,
    *,
    max_files: int,
    max_total_bytes: int,
) -> tuple[list[tuple[str, bytes]], bytes | None]:
    if linked(root):
        raise ValueError("本地图包目录不能使用链接")
    if not root.is_dir():
        raise ValueError("本地图包目录不存在")
    resolved_root = root.resolve()
    manifest_bytes: bytes | None = None
    manifest_path = root / "manifest.json"
    if manifest_path.exists():
        _check_no_links_under(root, manifest_path)
        if not manifest_path.resolve().is_relative_to(resolved_root):
            raise ValueError("本地图包 manifest 路径越界")
        if manifest_path.stat().st_size > MAX_MANIFEST_BYTES:
            raise ValueError("本地图包 manifest.json 超过大小上限")
        manifest_bytes = manifest_path.read_bytes()

    collected: list[tuple[str, bytes]] = []
    total_bytes = 0
    for item in sorted(root.rglob("*"), key=lambda p: p.as_posix()):
        _check_no_links_under(root, item)
        if not item.is_file():
            continue
        if item.suffix.lower() not in IMAGE_EXTS:
            continue
        if not item.resolve().is_relative_to(resolved_root):
            raise ValueError(f"本地图包文件路径越界: {item}")
        size = item.stat().st_size
        if size <= 0 or size > MAX_BYTES:
            raise ValueError(f"图包图片 {item.name} 超过 {MAX_BYTES} 字节限制或为空")
        if len(collected) >= max_files:
            raise ValueError(f"单次导入图包图片数量不能超过 {max_files} 张")
        if total_bytes + size > max_total_bytes:
            raise ValueError("图包总大小超过导入上限")
        data = item.read_bytes()
        total_bytes += len(data)
        rel = item.relative_to(root).as_posix()
        collected.append((rel, data))
    return collected, manifest_bytes


def _iter_zip_bytes(
    raw_zip: bytes,
    *,
    max_files: int,
    max_total_bytes: int,
) -> tuple[list[tuple[str, bytes]], bytes | None]:
    if not raw_zip:
        raise ValueError("ZIP 图包不能为空")
    try:
        zf = zipfile.ZipFile(io.BytesIO(raw_zip), "r")
    except zipfile.BadZipFile:
        raise ValueError("无效的 ZIP 压缩包") from None

    collected: list[tuple[str, bytes]] = []
    manifest_bytes: bytes | None = None
    total_bytes = 0
    with zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            mode = info.external_attr >> 16
            if stat.S_ISLNK(mode):
                raise ValueError(f"ZIP 图包包含非法符号链接条目: {info.filename}")
            rel = _safe_zip_member_rel(info.filename)
            if rel is None:
                raise ValueError(f"ZIP 图包包含非法路径（疑似路径穿越）: {info.filename}")
            if PurePosixPath(rel).name == "manifest.json" and manifest_bytes is None:
                if info.file_size > MAX_MANIFEST_BYTES:
                    raise ValueError("ZIP 内 manifest.json 超过大小上限")
                with zf.open(info, "r") as handle:
                    manifest_bytes = handle.read(MAX_MANIFEST_BYTES + 1)
                if len(manifest_bytes) > MAX_MANIFEST_BYTES:
                    raise ValueError("ZIP 内 manifest.json 超过大小上限")
                continue
            if PurePosixPath(rel).suffix.lower() not in IMAGE_EXTS:
                continue
            if info.file_size > MAX_BYTES:
                raise ValueError(f"ZIP 条目 {rel} 声明大小超过单图限制")
            if len(collected) >= max_files:
                raise ValueError(f"单次导入图包图片数量不能超过 {max_files} 张")
            with zf.open(info, "r") as handle:
                data = handle.read(MAX_BYTES + 1)
            if not 0 < len(data) <= MAX_BYTES:
                raise ValueError(f"ZIP 条目 {rel} 实际大小超过单图限制或为空")
            total_bytes += len(data)
            if total_bytes > max_total_bytes:
                raise ValueError("ZIP 图包解压总字节数超出上限")
            collected.append((rel, data))
    return collected, manifest_bytes


class LocalPackSourcePlugin:
    """Pull-mode plugin importing local image directories, .zip archives, or uploaded file batches."""

    meta = PluginMeta(
        id="local_pack",
        domain="meme_source",
        name="本地图包导入",
        version="1.0.0",
        description="从本地目录、ZIP 压缩包或批量上传文件安全导入表情包，默认采用 VLM 实用重打标。",
        default_enabled=True,
        capabilities=["pull", "zip", "directory", "incremental_cursor"],
        origin="builtin",
    )
    mode = "pull"

    def health(self) -> PluginHealth:
        return PluginHealth(plugin_id=self.meta.id, domain="meme_source", enabled=True, status="ready")

    def normalize_push(self, payload: dict[str, Any]) -> list[MemeCandidate]:
        return []

    async def pull(self, source_cfg: dict[str, Any], *, cursor: str | None = None) -> MemePullResult:
        max_files = max(1, min(int(source_cfg.get("max_files") or DEFAULT_MAX_FILES), 500))
        max_total_bytes = max(MAX_BYTES, int(source_cfg.get("max_total_bytes") or DEFAULT_MAX_TOTAL_BYTES))
        tag_mode = _normalize_tag_mode(source_cfg.get("tag_mode"), "vlm_overwrite")
        usage_scope = (
            "interaction_only" if source_cfg.get("usage_scope") == "interaction_only" else "all_channels"
        )
        default_author = str(source_cfg.get("author") or source_cfg.get("name") or "local_pack")[:300]
        default_license = str(source_cfg.get("license_name") or "本地导入图包")[:300]
        default_license_url = str(source_cfg.get("license_url") or "")[:2048]
        default_license_note = str(source_cfg.get("license_note") or "")[:3000]

        files_input: list[tuple[str, bytes]] = []
        manifest_bytes: bytes | None = None

        if isinstance(source_cfg.get("zip_bytes"), (bytes, bytearray)):
            files_input, manifest_bytes = _iter_zip_bytes(
                bytes(source_cfg["zip_bytes"]), max_files=max_files, max_total_bytes=max_total_bytes
            )
        elif source_cfg.get("files"):
            total_bytes = 0
            for raw_item in source_cfg["files"]:
                if isinstance(raw_item, tuple) and len(raw_item) == 2:
                    raw_name, data = str(raw_item[0]), bytes(raw_item[1])
                elif isinstance(raw_item, dict):
                    raw_name = str(raw_item.get("filename") or raw_item.get("name") or "")
                    data = bytes(raw_item.get("content") or b"")
                else:
                    continue
                rel = _safe_zip_member_rel(raw_name)
                if rel is None:
                    raise ValueError(f"上传文件名非法: {raw_name}")
                if PurePosixPath(rel).name == "manifest.json" and manifest_bytes is None:
                    manifest_bytes = data[: MAX_MANIFEST_BYTES + 1]
                    continue
                if PurePosixPath(rel).suffix.lower() not in IMAGE_EXTS:
                    continue
                if not 0 < len(data) <= MAX_BYTES:
                    raise ValueError(f"文件 {rel} 大小超出限制或为空")
                if len(files_input) >= max_files:
                    raise ValueError(f"单次导入文件数量不能超过 {max_files} 个")
                total_bytes += len(data)
                if total_bytes > max_total_bytes:
                    raise ValueError("批量导入总大小超出上限")
                files_input.append((rel, data))
        else:
            raw_path = source_cfg.get("path") or source_cfg.get("directory") or source_cfg.get("zip_path")
            if not raw_path:
                raise ValueError("请提供本地图包目录、ZIP 文件或上传内容")
            target = Path(str(raw_path))
            if linked(target):
                raise ValueError("本地图包路径不能使用链接")
            if target.is_dir():
                files_input, manifest_bytes = _iter_directory_files(
                    target, max_files=max_files, max_total_bytes=max_total_bytes
                )
            elif target.is_file() and target.suffix.lower() == ".zip":
                zip_size = target.stat().st_size
                if zip_size > max_total_bytes:
                    raise ValueError("ZIP 图包超过大小上限")
                files_input, manifest_bytes = _iter_zip_bytes(
                    target.read_bytes(), max_files=max_files, max_total_bytes=max_total_bytes
                )
            else:
                raise ValueError("本地图包须为有效目录或 .zip 文件")

        entries_by_path: dict[str, dict[str, Any]] = {}
        credits: dict[str, Any] = {}
        if manifest_bytes is not None:
            entries_by_path, credits = _parse_manifest_entries(manifest_bytes)

        prev_hashes: dict[str, str] = {}
        if cursor:
            try:
                parsed_cursor = json.loads(cursor)
                if isinstance(parsed_cursor, dict):
                    prev_hashes = {str(k): str(v) for k, v in parsed_cursor.items()}
            except ValueError:
                prev_hashes = {}

        next_hashes: dict[str, str] = {}
        candidates: list[MemeCandidate] = []
        basename_counts = Counter(PurePosixPath(rel).name for rel, _ in files_input)
        for rel, data in files_input:
            sha = hashlib.sha256(data).hexdigest()
            next_hashes[rel] = sha
            if prev_hashes.get(rel) == sha:
                continue
            basename = PurePosixPath(rel).name
            entry = entries_by_path.get(rel) or (entries_by_path.get(basename) if basename_counts[basename] == 1 else None)
            credit = (
                credits.get(entry.get("credit"), {})
                if isinstance(entry, dict) and isinstance(credits, dict)
                else {}
            )
            if not isinstance(credit, dict):
                credit = {}
            author = str(
                (credit.get("author") if isinstance(credit, dict) else "")
                or (entry.get("author") if isinstance(entry, dict) else "")
                or default_author
            )[:300]
            lic = (
                credit.get("license")
                if isinstance(credit, dict) and isinstance(credit.get("license"), dict)
                else (entry.get("license") if isinstance(entry, dict) else None)
            )
            lic_name = str(
                (lic.get("name") if isinstance(lic, dict) else "") or default_license
            )[:300]
            lic_url = str(
                (lic.get("url") if isinstance(lic, dict) else "") or default_license_url
            )[:2048]
            lic_note = str(
                (lic.get("note") if isinstance(lic, dict) else "") or default_license_note
            )[:3000]
            entry_tag_mode = _normalize_tag_mode(
                source_cfg.get("tag_mode") or (entry.get("tag_mode") if isinstance(entry, dict) else None),
                tag_mode,
            )
            provenance = str((entry or {}).get("source") or (entry or {}).get("url")
                             or (credit or {}).get("url") or (credit or {}).get("repository") or "")[:2048]
            revision = str((entry or {}).get("revision") or (credit or {}).get("revision") or "")[:200]
            entry_scope = "interaction_only" if (entry or {}).get("usage_scope") == "interaction_only" else usage_scope
            candidates.append(
                MemeCandidate(
                    source_plugin_id=self.meta.id,
                    external_ref=f"local_pack:{rel}",
                    title=str((entry or {}).get("title") or "")[:120],
                    raw_tags=[
                        str(t)[:40]
                        for t in ((entry or {}).get("tags") or ())
                        if isinstance(t, str) and t.strip()
                    ][:12],
                    description=str((entry or {}).get("description") or "")[:400],
                    author=author,
                    author_id=str((entry or {}).get("author_id") or (credit or {}).get("author_id") or "")[:120],
                    license_name=lic_name,
                    license_url=lic_url,
                    usage_scope=entry_scope,
                    tag_mode=entry_tag_mode,
                    extra={
                        "content_bytes": data,
                        "filename": PurePosixPath(rel).name,
                        "relative_path": rel,
                        "sha256": sha,
                        "source_kind": "local_pack",
                        "provenance_url": provenance,
                        "revision": revision,
                        "source_note": str((entry or {}).get("note") or f"local_pack:{rel}")[:3000],
                        "license_note": lic_note,
                        "manifest_entry": entry if isinstance(entry, dict) else None,
                    },
                )
            )

        return MemePullResult(
            items=candidates,
            next_cursor=json.dumps(next_hashes, sort_keys=True),
            has_more=False,
        )
