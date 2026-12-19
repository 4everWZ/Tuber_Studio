"""Stage-2 pragmatic VLM meme screener and resumable batch gallery retagger."""

from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import inspect
import ipaddress
import json
import math
import re
import sys
from contextlib import nullcontext
from email.parser import BytesParser
from email.policy import default as default_email_policy
from io import BytesIO
from pathlib import Path
from typing import Any, Literal, get_args
from urllib.parse import unquote, urldefrag, urlsplit

import httpx
from PIL import Image, ImageOps
from pydantic import Field

from ....core.meme_plugins import MemeStyle, TagMode
from ....core.models import Emotion, StrictModel
from ....core.turns import operation_ticket
from ....core.validation import linked
from ....infra.platforms.bilibili.account import space_uid
from ....infra.web_client.fetch import MAX_URL, public_https_address, public_ip
from ..meme_dhash import compute_dhash
from ..meme_policy import has_license
from ..memes import (
    INTERACTION_LABEL_FIELDS,
    MAX_BYTES,
    MAX_FRAMES,
    MAX_PIXELS,
    MemeInteractionLabels,
    MemeLabels,
    MemeLicense,
    UsageScope,
)

VISION_PASS_CONFIDENCE = 0.55
MAX_FEED_JSON_BYTES = 4 * 1024 * 1024
MAX_REDIRECTS = 3
GITHUB_TREE_RE = re.compile(r"^/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)/tree/([^/]+)(?:/(.*))?$")
CV_RE = re.compile(r"^(?:https?://(?:www\.|m\.)?bilibili\.com/read/)?cv([1-9][0-9]{0,19})/?$", re.I)
RL_RE = re.compile(
    r"^(?:https?://(?:www\.|m\.)?bilibili\.com/read/readlist/)?(?:rl)?([1-9][0-9]{0,19})/?$", re.I
)
_VALID_EMOTIONS = frozenset(get_args(Emotion))
_VALID_STYLES = frozenset(get_args(MemeStyle))
_VALID_TAG_MODES = frozenset(get_args(TagMode))


def _clean_title(raw: str, fallback: str = "未命名表情") -> str:
    cleaned = re.sub(r"[\x00-\x1f\x7f]+", " ", str(raw or "")).strip()
    if not cleaned:
        return fallback
    return cleaned[:120]


def _filename_title(source_hint: str) -> str:
    stem = unquote(Path(urlsplit(str(source_hint or "")).path).stem)
    stem = re.sub(r"[-_]+", " ", stem).strip()
    return _clean_title(stem, fallback="未命名表情")


def _normalize_emotions(raw: Any) -> list[str]:
    if not isinstance(raw, list):
        return ["idle"]
    picked: list[str] = []
    for item in raw:
        if isinstance(item, str) and item in _VALID_EMOTIONS and item not in picked:
            picked.append(item)
        if len(picked) >= 3:
            break
    return picked or ["idle"]


def _normalize_usage_triggers(raw: Any) -> list[str]:
    if not isinstance(raw, (list, tuple)):
        return []
    cleaned: list[str] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, str):
            continue
        val = re.sub(r"[\x00-\x1f\x7f]+", " ", item).strip()[:80]
        key = val.casefold()
        if val and key not in seen:
            seen.add(key)
            cleaned.append(val)
        if len(cleaned) >= 8:
            break
    return cleaned


def _normalize_caption_text(raw: Any) -> str:
    if not isinstance(raw, str):
        return ""
    return re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]+", " ", raw).strip()[:240]


def _normalize_meme_style(raw: Any, *, animated: bool = False) -> MemeStyle:
    if isinstance(raw, str) and raw in _VALID_STYLES:
        return raw  # type: ignore[return-value]
    return "gif_motion" if animated else "chibi_reaction"


def _normalize_usage_scope(raw: Any, fallback: UsageScope = "all_channels") -> UsageScope:
    if raw in ("all_channels", "interaction_only"):
        return raw
    return fallback


def _normalize_labels(
    tags: Any,
    description: str,
    *,
    caption_text: str = "",
    usage_triggers: Any = (),
    meme_style: MemeStyle = "chibi_reaction",
    interaction_data: dict | None = None,
) -> MemeLabels:
    clean_tags: list[str] = []
    for tag in tags if isinstance(tags, (list, tuple)) else ():
        if isinstance(tag, str):
            val = re.sub(r"[\x00-\x1f\x7f]+", "", tag).strip()[:40]
            if val:
                clean_tags.append(val)
        if len(clean_tags) >= 8:
            break
    clean_desc = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]+", " ", str(description or "")).strip()[:400]
    return MemeLabels(
        tags=clean_tags,
        description=clean_desc,
        caption_text=_normalize_caption_text(caption_text),
        usage_triggers=_normalize_usage_triggers(usage_triggers),
        meme_style=_normalize_meme_style(meme_style),
        **{field: re.sub(r"[\x00-\x1f\x7f]+", " ", str((interaction_data or {}).get(field) or "")).strip()[:200]
           for field in INTERACTION_LABEL_FIELDS},
    )


def _sample_frames_bounded(
    content: bytes,
    *,
    max_frames: int = 3,
    max_pixels: int = 1024 * 1024,
    max_bytes: int = 1024 * 1024,
) -> list[dict]:
    """Sample 1..max_frames JPEG frames bounded by pixels and bytes."""
    max_frames = max(1, min(int(max_frames), 3))
    max_pixels = max(65536, int(max_pixels))
    max_bytes = max(32768, int(max_bytes))
    edge = min(1024, math.isqrt(max_pixels))

    def encode_frame(img: Image.Image, byte_budget: int) -> dict:
        rgb = img.convert("RGB")
        rgb.thumbnail((edge, edge))
        for quality in (83, 65, 45):
            out = BytesIO()
            rgb.save(out, "JPEG", quality=quality)
            if out.tell() <= byte_budget:
                return {"image": out.getvalue(), "width": rgb.width, "height": rgb.height, "mime_type": "image/jpeg"}
            rgb.thumbnail((max(1, rgb.width * 3 // 4), max(1, rgb.height * 3 // 4)))
        raise ValueError("表情采样帧超出视觉字节上限")

    try:
        with Image.open(BytesIO(content), formats=("JPEG", "PNG", "GIF", "WEBP")) as img:
            if img.width * img.height > MAX_PIXELS:
                raise ValueError("表情图片像素超出上限")
            if img.format not in {"GIF", "WEBP"} or not getattr(img, "is_animated", False):
                return [encode_frame(ImageOps.exif_transpose(img), max_bytes)]
            frames_meta: list[tuple[int, int]] = []
            timestamp = 0
            for idx in range(MAX_FRAMES):
                try:
                    img.seek(idx)
                except EOFError:
                    break
                frames_meta.append((idx, timestamp))
                dur = img.info.get("duration", 100)
                timestamp += max(10, dur if type(dur) is int else 100)
            count = min(max_frames, len(frames_meta))
            indices = [0] if count == 1 else [i * (len(frames_meta) - 1) // (count - 1) for i in range(count)]
            result = []
            for pos in indices:
                frame_idx, ts = frames_meta[pos]
                img.seek(frame_idx)
                result.append(encode_frame(img, max_bytes // count) | {"time_ms": ts})
            return result
    except (OSError, SyntaxError, Image.DecompressionBombError):
        raise ValueError("表情图片无法安全解码") from None


def _pragmatic_schema() -> dict[str, Any]:
    return {
        "type": "object",
        "additionalProperties": False,
        "required": [
            "clean_ok", "confidence", "title", "emotions", "tags",
            "description", "caption_text", "usage_triggers", "meme_style", "usage_scope", *sorted(INTERACTION_LABEL_FIELDS),
        ],
        "properties": {
            "clean_ok": {"type": "boolean"},
            "confidence": {"type": "number", "minimum": 0, "maximum": 1},
            "title": {"type": "string", "minLength": 1, "maxLength": 120},
            "emotions": {"type": "array", "minItems": 1, "maxItems": 3, "items": {"type": "string", "enum": list(get_args(Emotion))}},
            "tags": {"type": "array", "maxItems": 8, "items": {"type": "string", "minLength": 1, "maxLength": 40}},
            "description": {"type": "string", "maxLength": 400},
            "caption_text": {"type": "string", "maxLength": 240},
            "usage_triggers": {"type": "array", "minItems": 3, "maxItems": 5, "items": {"type": "string", "minLength": 1, "maxLength": 80}},
            "meme_style": {"type": "string", "enum": list(get_args(MemeStyle))},
            "usage_scope": {"type": "string", "enum": ["all_channels", "interaction_only"]},
            **{key: {"type": "string", "maxLength": 200} for key in sorted(INTERACTION_LABEL_FIELDS)},
        },
    }


async def _invoke_pragmatic_api(
    provider: Any, frames: list[dict], *, context_hint: str, character: dict | None, runtime: Any,
) -> dict[str, Any]:
    content: list[dict[str, Any]] = []
    image_order = getattr(getattr(provider, "config", None), "image_order", "image_first")
    for idx, frame in enumerate(frames, 1):
        img_block, _ = await provider._image_content(frame)
        timing = f"，GIF 抽样时间 {frame['time_ms']} ms" if "time_ms" in frame else ""
        label = {"type": "text", "text": f"表情审核画面 {idx}{timing}"}
        content.extend((img_block, label) if image_order == "image_first" else (label, img_block))
    if context_hint:
        content.append({"type": "text", "text": f"来源线索（仅供参考，须以画面所见为准）：{context_hint[:600]}"})

    messages = [
        {
            "role": "system",
            "content": (
                "审核并标注表情包，返回严格 JSON。"
                "clean_ok 判断画面是否干净合规（无色情暴力、无广告二维码、无无关截图或严重遮挡水印）；"
                "confidence 为 0 到 1 的判断置信度；"
                "title 为 1 到 120 字简短中文表情名；"
                "emotions 从枚举中选择 1 到 3 个最贴合的情绪；"
                "tags 填写最多 8 个简短标签；description 填写不超过 400 字的画面描述；"
                "caption_text 原样抄录图片内部自带的文字/台词（无文字则填空字符串 \"\"）；"
                "usage_triggers 填写 3 到 5 条描述“什么时候/什么对话语境适合发送这张图”的场景触发词，不要只复述画了什么；"
                "meme_style 从 chibi_reaction、text_macro、gif_motion、scene_art 中选一项；"
                "action_description 概括按时间发生的真实动作；emotion_progression 标记从开始到结束的情绪变化，静图描述当前情绪；"
                "interaction_direction 描述是谁向谁示意（自娱、对方、双向或不明确）；"
                "relationship_context 描述适用的关系亲疏及表情分寸，不把猜测的关系写成事实；"
                "usage_scope 判断是全渠道可用 all_channels 还是仅互动回复 interaction_only。"
            ),
        },
        {"role": "user", "content": content},
    ]

    has_ticket = operation_ticket.get() is not None
    rt = runtime if runtime is not None else getattr(provider, "runtime", None)
    slot = (
        rt.offline_generation("background")
        if (not has_ticket and rt is not None and callable(getattr(rt, "offline_generation", None)))
        else nullcontext()
    )
    timeout_s = float(getattr(getattr(provider, "config", None), "timeout_seconds", 45.0) or 45.0)
    max_out = min(1600, int(getattr(getattr(provider, "config", None), "max_output_tokens", 1600) or 1600))
    identity = provider.identity() if callable(getattr(provider, "identity", None)) else None
    async with slot:
        props = await provider._confirmed_properties(None, identity) if callable(getattr(provider, "_confirmed_properties", None)) else None
        if props and callable(getattr(provider.api, "adopt_context_window", None)):
            provider.api.adopt_context_window(props["context_tokens"])
        async with asyncio.timeout(timeout_s):
            raw = await provider.api.generate_json(messages, _pragmatic_schema(), max_tokens=max_out)
        if callable(getattr(provider, "_confirmed_properties", None)):
            confirmed = await provider._confirmed_properties(props, identity)
            if callable(getattr(provider, "_record_observation", None)):
                provider._record_observation(confirmed, len(frames))
    if not isinstance(raw, dict):
        raise ValueError("表情分类结果须为 JSON 对象")
    return raw


async def classify_meme_with_vlm(
    provider: Any, content: bytes, *, context_hint: str = "", character: dict | None = None, runtime: Any = None,
    tag_mode: TagMode = "vlm_overwrite", source_title: str = "", source_tags: list[str] | tuple[str, ...] = (),
    source_description: str = "", animated: bool = False,
) -> tuple[dict[str, Any] | None, str | None]:
    """Run Stage-2 VLM inspection and return (normalized_result, error_message)."""
    if provider is None:
        return None, "视觉识别服务未就绪"
    has_pragmatic = callable(getattr(provider, "classify_meme_pragmatic", None))
    has_legacy = callable(getattr(provider, "classify_meme_image", None))
    has_api = (
        getattr(provider, "api", None) is not None and callable(getattr(provider.api, "generate_json", None))
        and callable(getattr(provider, "_image_content", None)) and "classify_meme_image" not in getattr(provider, "__dict__", {})
    )
    if not (has_pragmatic or has_legacy or has_api):
        return None, "视觉识别服务未就绪"

    try:
        caps = provider.capabilities() if callable(getattr(provider, "capabilities", None)) else {}
        frames = await asyncio.to_thread(
            _sample_frames_bounded, content, max_frames=int((caps or {}).get("max_frames") or 3),
            max_pixels=int((caps or {}).get("max_pixels") or 1024 * 1024), max_bytes=int((caps or {}).get("max_bytes") or 1024 * 1024),
        )
    except Exception as err:
        return None, str(err)

    if animated and len(frames) < 2:
        return None, "当前视觉服务无法观察动图的多帧动作，保留原标签"
    hint_parts: list[str] = []
    if context_hint and tag_mode != "vlm_overwrite":
        hint_parts.append(str(context_hint).strip())
    elif context_hint and tag_mode == "vlm_overwrite" and not (source_title or source_tags or source_description):
        hint_parts.append(str(context_hint).strip())
    if tag_mode == "vlm_enrich":
        if source_title:
            hint_parts.append(f"原标题：{source_title}")
        if source_tags:
            hint_parts.append(f"原标签：{' / '.join(str(t) for t in source_tags[:8])}")
        if source_description:
            hint_parts.append(f"原说明：{source_description[:200]}")
    effective_hint = "；".join(p for p in hint_parts if p)[:600]

    raw: dict[str, Any] | None = None
    try:
        if has_pragmatic:
            raw = await provider.classify_meme_pragmatic(frames, context_hint=effective_hint, character=character or None)
        elif has_api:
            raw = await _invoke_pragmatic_api(provider, frames, context_hint=effective_hint, character=character or None, runtime=runtime)
        else:
            has_ticket = operation_ticket.get() is not None
            slot = runtime.offline_generation("background") if (not has_ticket and runtime is not None and callable(getattr(runtime, "offline_generation", None))) else nullcontext()
            classify_fn = provider.classify_meme_image
            sig_params = inspect.signature(classify_fn).parameters
            supports_char = "character" in sig_params or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig_params.values())
            async with slot:
                raw = await (classify_fn(frames, context_hint=effective_hint, character=character or None) if supports_char else classify_fn(frames, context_hint=effective_hint))
    except Exception as err:
        return None, str(err)

    if not isinstance(raw, dict):
        return None, "视觉分类返回格式无效"

    clean_ok, confidence = raw.get("clean_ok"), raw.get("confidence")
    if type(clean_ok) is not bool or type(confidence) not in (float, int) or not 0 <= confidence <= 1:
        return None, "视觉分类缺少有效的合规判断或置信度"
    if confidence < VISION_PASS_CONFIDENCE:
        return None, f"标签置信度不足（{confidence:.2f}），等待重新识别"

    vlm_tags = raw.get("tags", [])
    merged_tags = list(vlm_tags) if isinstance(vlm_tags, list) else []
    if tag_mode == "vlm_enrich" and source_tags:
        for st in source_tags:
            if isinstance(st, str) and st.strip() and st.strip() not in merged_tags:
                merged_tags.append(st.strip())

    vlm_desc = str(raw.get("description") or "")
    if tag_mode == "vlm_enrich" and not vlm_desc.strip() and source_description:
        vlm_desc = source_description

    style = _normalize_meme_style(raw.get("meme_style"), animated=animated)
    labels = _normalize_labels(
        merged_tags, vlm_desc, caption_text=str(raw.get("caption_text") or ""),
        usage_triggers=raw.get("usage_triggers") or (), meme_style=style,
        interaction_data=raw,
    )
    return {
        "clean_ok": clean_ok, "confidence": confidence,
        "title": _clean_title(raw.get("title") or (source_title if tag_mode == "vlm_enrich" else "")),
        "emotions": _normalize_emotions(raw.get("emotions")), "labels": labels,
        "usage_scope": _normalize_usage_scope(raw.get("usage_scope"), fallback="all_channels"),
    }, None


def has_trusted_manifest_metadata(entry: dict[str, Any] | None) -> bool:
    return (
        isinstance(entry, dict) and isinstance(entry.get("title"), str) and bool(entry["title"].strip())
        and isinstance(entry.get("emotions"), list) and bool(entry["emotions"])
        and all(isinstance(e, str) and e in _VALID_EMOTIONS for e in entry["emotions"])
    )


def labels_from_manifest_entry(entry: dict[str, Any], *, animated: bool = False) -> tuple[str, list[str], MemeLabels]:
    title = _clean_title(str(entry.get("title") or ""))
    emotions = list(dict.fromkeys(entry.get("emotions") or ["idle"]))
    style = _normalize_meme_style(entry.get("meme_style"), animated=animated)
    labels = _normalize_labels(
        entry.get("tags", []), str(entry.get("description") or ""),
        caption_text=str(entry.get("caption_text") or ""), usage_triggers=entry.get("usage_triggers") or (), meme_style=style,
        interaction_data=entry,
    )
    return title, emotions, labels


async def retag_existing_gallery(
    harvester_or_catalog: Any, *, store: Any = None, character_id: str = "",
    mode: TagMode = "vlm_overwrite", only_missing: bool = True, limit: int = 50, visual_provider: Any = None,
    asset_ids: list[str] | None = None, retry: bool = True,
) -> dict[str, Any]:
    """Resumable batch VLM re-tagging of existing gallery assets."""
    if mode not in _VALID_TAG_MODES:
        raise ValueError(f"不支持的打标模式: {mode!r}")
    bounded_limit = max(1, min(int(limit), 500))
    if hasattr(harvester_or_catalog, "catalog"):
        catalog = harvester_or_catalog.catalog
        resolved_store = store if store is not None else getattr(harvester_or_catalog, "store", None)
        provider = visual_provider if visual_provider is not None else getattr(harvester_or_catalog, "visual_provider", None)
        runtime = getattr(harvester_or_catalog, "runtime", None)
        if not character_id and callable(getattr(harvester_or_catalog, "_resolved_character_id", None)):
            character_id = harvester_or_catalog._resolved_character_id()
    else:
        catalog, resolved_store = harvester_or_catalog, store if store is not None else getattr(harvester_or_catalog, "store", None)
        provider, runtime = visual_provider, None

    target_char = str(character_id or "").strip() or resolved_store.character()["id"]
    char_card: dict[str, Any] = {}
    if resolved_store is not None and callable(getattr(resolved_store, "character", None)):
        try:
            char_card = resolved_store.character(target_char)
        except Exception:
            char_card = {}

    selected_ids = set(asset_ids) if asset_ids is not None else None
    candidates = [
        asset for asset in catalog.list(target_char, include_disabled=True)
        if not asset.get("missing") and (selected_ids is None or asset["asset_id"] in selected_ids)
        and asset.get("access", {}).get("status") not in {"revoked", "blocked"}
        and not asset.get("access", {}).get("private")
        and (not only_missing or not asset.get("retagged_at") and (
            not asset.get("usage_triggers") or not all(asset.get(field) for field in INTERACTION_LABEL_FIELDS)))
    ]
    processed = updated = skipped = failed = 0
    updated_ids: list[str] = []
    errors: list[dict[str, str]] = []
    for asset in candidates[:bounded_limit]:
        aid = asset["asset_id"]
        processed += 1
        if mode == "trust_manifest":
            skipped += 1
            continue
        try:
            content = catalog.read(aid, target_char, allow_disabled=True)["content"]
        except Exception as err:
            failed += 1
            errors.append({"asset_id": aid, "error": str(err)[:200]})
            continue

        result, vlm_err = await classify_meme_with_vlm(
            provider, content, character=char_card or None, runtime=runtime, tag_mode=mode,
            source_title=str(asset.get("title") or ""), source_tags=list(asset.get("tags") or ()),
            source_description=str(asset.get("description") or ""), animated=bool(asset.get("animated")),
        )
        if result is None:
            failed += 1
            error = str(vlm_err or "视觉识别失败")[:200]
            errors.append({"asset_id": aid, "error": error})
            if retry and hasattr(harvester_or_catalog, "queue_retag"):
                harvester_or_catalog.queue_retag(aid, error=error, mode=mode, character_id=target_char)
            continue
        if not result["clean_ok"]:
            failed += 1
            errors.append({"asset_id": aid, "error": "视觉重标未通过审核，保留原标签"})
            continue
        labels: MemeLabels = result["labels"]
        new_title = result["title"] if mode == "vlm_overwrite" and result["title"] != "未命名表情" else None
        new_emotions = result["emotions"] if mode == "vlm_overwrite" else None
        try:
            catalog.update_labels(
                aid, title=new_title, emotions=new_emotions, tags=labels.tags, description=labels.description,
                caption_text=labels.caption_text, usage_triggers=labels.usage_triggers, meme_style=labels.meme_style,
                interaction_labels=labels.model_dump(include=INTERACTION_LABEL_FIELDS), manual=False, retagged=True,
            )
            if hasattr(harvester_or_catalog, "finish_retag"):
                harvester_or_catalog.finish_retag(aid)
            updated += 1
            updated_ids.append(aid)
        except Exception as err:
            failed += 1
            errors.append({"asset_id": aid, "error": str(err)[:200]})

    remaining = max(0, len(candidates) - updated - skipped) if only_missing else max(0, len(candidates) - processed)
    return {
        "processed": processed, "updated": updated, "skipped": skipped, "failed": failed, "remaining": remaining,
        "mode": mode, "only_missing": only_missing, "updated_ids": updated_ids, "errors": errors,
    }


def parse_public_https_url(raw: str) -> httpx.URL:
    """Validate URL syntax synchronously and reject non-HTTPS, credentials, custom ports, localhost, or private IPs."""
    clean = str(raw or "").strip()
    if not 1 <= len(clean) <= MAX_URL or any(ch.isspace() or ch in "\\\x00" for ch in clean):
        raise ValueError("订阅链接格式无效")
    try:
        url = httpx.URL(urldefrag(clean).url)
    except (ValueError, httpx.InvalidURL):
        raise ValueError("订阅链接格式无效") from None
    host = (url.host or "").rstrip(".").lower()
    if (
        url.scheme != "https" or not host or url.userinfo or url.port is not None
        or host == "localhost" or host.endswith((".localhost", ".local", ".internal", ".ts.net"))
        or ("." not in host and ":" not in host)
    ):
        raise ValueError("仅支持公开 HTTPS 链接（不支持 HTTP、凭据、自定义端口或内网/本机地址）")
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        addr = None
    if addr is not None and not public_ip(str(addr)):
        raise ValueError("订阅链接不能指向内网、回环或链路本地 IP")
    return url


def _github_contents_api_url(url: str) -> str | None:
    parsed = parse_public_https_url(url)
    host = (parsed.host or "").lower()
    if host == "api.github.com" and parsed.path.startswith("/repos/"):
        return str(parsed)
    if host != "github.com":
        return None
    match = GITHUB_TREE_RE.fullmatch(parsed.path)
    if not match:
        return None
    owner, repo, ref, subpath = match.groups()
    clean_path = (subpath or "").strip("/")
    base = f"https://api.github.com/repos/{owner}/{repo.removesuffix('.git')}/contents"
    return f"{base}/{clean_path}?ref={ref}" if clean_path else f"{base}?ref={ref}"


def _resolve_public_https_address():
    shim = sys.modules.get("tuber_studio.persona.assets.meme_harvester")
    fn = getattr(shim, "public_https_address", None) if shim is not None else None
    return fn if callable(fn) else public_https_address


async def safe_fetch_bytes(
    raw_url: str, *, headers: dict[str, str] | None = None, max_bytes: int = MAX_BYTES, http_client_factory=None
) -> dict[str, Any]:
    current, extra_headers = raw_url, dict(headers or {})
    resolve_addr = _resolve_public_https_address()
    client_cm = (
        http_client_factory() if http_client_factory is not None
        else httpx.AsyncClient(
            trust_env=False, follow_redirects=False, timeout=httpx.Timeout(30, connect=10),
            limits=httpx.Limits(max_keepalive_connections=0),
        )
    )
    async with client_cm as client:
        for _ in range(MAX_REDIRECTS + 1):
            parsed = parse_public_https_url(current)
            host, address = await resolve_addr(parsed)
            target = parsed.copy_with(host=address)
            req_headers = {"Host": f"[{host}]" if ":" in host else host,
                           "User-Agent": "TuberStudio-MemeHarvester/1.0", **extra_headers}
            async with client.stream("GET", target, headers=req_headers, extensions={"sni_hostname": host}) as resp:
                if resp.status_code == 304:
                    return {"status_code": 304, "etag": resp.headers.get("etag", ""), "content": b"", "url": str(parsed)}
                if resp.status_code in {301, 302, 303, 307, 308}:
                    location = resp.headers.get("location")
                    if not location:
                        raise ValueError("重定向缺少目标地址")
                    current = str(parsed.join(location))
                    extra_headers.pop("If-None-Match", None)
                    continue
                resp.raise_for_status()
                buf = bytearray()
                async for chunk in resp.aiter_bytes():
                    if len(buf) + len(chunk) > max_bytes:
                        raise ValueError("远程文件超出大小上限")
                    buf.extend(chunk)
                return {"status_code": resp.status_code, "etag": resp.headers.get("etag", ""),
                        "content": bytes(buf), "url": str(parsed)}
    raise ValueError("远程重定向次数超过限制")


def ensure_harvester_tables(store: Any) -> None:
    store.db.executescript(
        """
        CREATE TABLE IF NOT EXISTS meme_inbox(
            item_id TEXT PRIMARY KEY, sha256 TEXT NOT NULL, dhash TEXT NOT NULL,
            blob_name TEXT NOT NULL, bytes INTEGER NOT NULL, image_info TEXT NOT NULL,
            title TEXT NOT NULL, emotions TEXT NOT NULL, tags TEXT NOT NULL,
            description TEXT NOT NULL, caption_text TEXT NOT NULL DEFAULT '',
            usage_triggers TEXT NOT NULL DEFAULT '[]',
            meme_style TEXT NOT NULL DEFAULT 'chibi_reaction',
            interaction_labels TEXT NOT NULL DEFAULT '{}',
            usage_scope TEXT NOT NULL DEFAULT 'all_channels',
            confidence REAL NOT NULL DEFAULT 0.0, ai_tagged INTEGER NOT NULL DEFAULT 1,
            source TEXT NOT NULL, license TEXT NOT NULL,
            subscription_id TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT 'pending',
            created_at REAL NOT NULL
        );
        CREATE INDEX IF NOT EXISTS meme_inbox_status_idx ON meme_inbox(status, created_at);
        CREATE INDEX IF NOT EXISTS meme_inbox_sha256_idx ON meme_inbox(sha256);
        CREATE TABLE IF NOT EXISTS meme_discard_cache(
            sha256 TEXT PRIMARY KEY, dhash TEXT NOT NULL DEFAULT '',
            reason TEXT NOT NULL DEFAULT '', expires_at REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS meme_subscriptions(
            source_id TEXT PRIMARY KEY, kind TEXT NOT NULL, target_kind TEXT NOT NULL,
            name TEXT NOT NULL, url TEXT NOT NULL, enabled INTEGER NOT NULL DEFAULT 1,
            auto_approve INTEGER NOT NULL DEFAULT 0, sync_interval_hours INTEGER NOT NULL DEFAULT 12,
            license_name TEXT NOT NULL DEFAULT '', license_url TEXT NOT NULL DEFAULT '',
            license_note TEXT NOT NULL DEFAULT '', last_etag TEXT NOT NULL DEFAULT '',
            last_cursor TEXT NOT NULL DEFAULT '', last_synced_at REAL,
            last_status TEXT NOT NULL DEFAULT 'idle', last_error TEXT NOT NULL DEFAULT '',
            created_at REAL NOT NULL, updated_at REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS meme_harvest_queue(
            queue_id TEXT PRIMARY KEY, channel TEXT NOT NULL, image_url TEXT NOT NULL,
            cached_blob TEXT NOT NULL DEFAULT '', source TEXT NOT NULL, license TEXT NOT NULL,
            subscription_id TEXT NOT NULL DEFAULT '', auto_approve INTEGER NOT NULL DEFAULT 0,
            context_hint TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT 'queued',
            attempts INTEGER NOT NULL DEFAULT 0, last_error TEXT NOT NULL DEFAULT '',
            created_at REAL NOT NULL, updated_at REAL NOT NULL
        );
        """
    )
    # Missing evidence in pre-upgrade rows never implies a grant.
    migrations = {
        "meme_inbox": {"review_reason": "TEXT NOT NULL DEFAULT ''", "evidence": "TEXT NOT NULL DEFAULT '{}'"},
        "meme_harvest_queue": {
            "options": "TEXT NOT NULL DEFAULT '{}'", "sha256": "TEXT NOT NULL DEFAULT ''",
            "dhash": "TEXT NOT NULL DEFAULT ''",
        },
        "meme_subscriptions": {"auth_revision": "INTEGER NOT NULL DEFAULT 0"},
    }
    with store.db:
        for table, columns in migrations.items():
            existing = {row["name"] for row in store.all(f"PRAGMA table_info({table})")}
            for col, declaration in columns.items():
                if col not in existing:
                    store.db.execute(f"ALTER TABLE {table} ADD COLUMN {col} {declaration}")
    inbox_cols = {row["name"] for row in store.all("PRAGMA table_info(meme_inbox)")}
    with store.db:
        if "caption_text" not in inbox_cols:
            store.db.execute("ALTER TABLE meme_inbox ADD COLUMN caption_text TEXT NOT NULL DEFAULT ''")
        if "usage_triggers" not in inbox_cols:
            store.db.execute("ALTER TABLE meme_inbox ADD COLUMN usage_triggers TEXT NOT NULL DEFAULT '[]'")
        if "meme_style" not in inbox_cols:
            store.db.execute("ALTER TABLE meme_inbox ADD COLUMN meme_style TEXT NOT NULL DEFAULT 'chibi_reaction'")
        if "interaction_labels" not in inbox_cols:
            store.db.execute("ALTER TABLE meme_inbox ADD COLUMN interaction_labels TEXT NOT NULL DEFAULT '{}'")


async def promote_generated_artifact(
    harvester: Any, *, artifact_id: str | None = None, content: bytes | None = None, title: str = "",
    emotions: list[str] | None = None, tags: list[str] | None = None, description: str = "",
    caption_text: str = "", usage_triggers: list[str] | None = None, meme_style: MemeStyle = "scene_art",
    usage_scope: Literal["all_channels", "interaction_only"] = "all_channels",
    character_id: str | None = None, auto_tag: bool = True, enabled: bool = True,
) -> dict[str, Any]:
    target_char_id = harvester._resolved_character_id(character_id)
    model_name, revision, note, prompt_hint = "workstation_image", "", "工作室生成作品转入图库", ""
    if artifact_id is not None:
        row = harvester.store.one(
            "SELECT a.*, j.brief FROM operation_image_artifacts a "
            "LEFT JOIN operation_image_jobs j ON j.job_id = a.job_id WHERE a.artifact_id=?",
            (artifact_id,),
        )
        if row is None:
            raise LookupError("未找到对应的生成配图工件")
        raw_content = bytes(row["content"])
        model_name = str(row.get("model") or "workstation_image")[:300]
        revision = str(row.get("revision") or "")[:200]
        note = f"artifact_id={artifact_id}; job_id={row.get('job_id') or ''}"[:3000]
        if row.get("brief"):
            try:
                prompt_hint = str(json.loads(row["brief"]).get("prompt") or "")[:300]
            except ValueError:
                pass
    elif content is not None:
        raw_content = bytes(content)
    else:
        raise ValueError("请提供 artifact_id 或图片字节")

    if not raw_content:
        raise ValueError("生成图片内容不能为空")
    info = await harvester.catalog.inspector.inspect(raw_content)
    sha256, dhash = hashlib.sha256(raw_content).hexdigest(), compute_dhash(raw_content)
    if dup := harvester.catalog.find_duplicate(sha256, dhash):
        visible = dup if not dup.get("access", {}).get("private") else None
        return {"promoted": False, "duplicate": True, "reason": "duplicate_catalog", "asset": visible}

    final_title = _clean_title(title, fallback="")
    final_emotions = emotions
    final_tags = list(tags) if tags is not None else []
    final_desc = description or prompt_hint
    final_caption = caption_text
    final_triggers = list(usage_triggers) if usage_triggers is not None else []
    final_style = _normalize_meme_style(meme_style, animated=bool(info.get("animated")))
    final_interaction = {}

    if auto_tag and harvester.visual_provider is not None and (not final_title or not final_triggers):
        vlm_res, _ = await classify_meme_with_vlm(
            harvester.visual_provider, raw_content, context_hint=prompt_hint,
            character=harvester._active_character_card(target_char_id) or None, runtime=harvester.runtime,
            tag_mode="vlm_enrich" if (final_tags or final_desc) else "vlm_overwrite",
            source_title=final_title, source_tags=final_tags, source_description=final_desc,
            animated=bool(info.get("animated")),
        )
        if vlm_res is not None:
            vlm_labels: MemeLabels = vlm_res["labels"]
            final_title = final_title or vlm_res["title"]
            final_emotions = final_emotions or vlm_res["emotions"]
            final_tags = final_tags or vlm_labels.tags
            final_desc = final_desc or vlm_labels.description
            final_caption = final_caption or vlm_labels.caption_text
            final_triggers = final_triggers or vlm_labels.usage_triggers
            final_style = vlm_labels.meme_style
            final_interaction = vlm_labels.model_dump(include=INTERACTION_LABEL_FIELDS)

    asset = await harvester.catalog.register(
        target_char_id, raw_content, title=final_title or "生成配图",
        emotions=_normalize_emotions(final_emotions) if final_emotions else ["idle"],
        source={"kind": "generated", "author": model_name, "revision": revision, "note": note},
        license={"name": "工作室自有生成作品", "note": note}, enabled=enabled, tags=final_tags,
        description=final_desc[:400], caption_text=final_caption[:240],
        usage_triggers=final_triggers[:8], meme_style=final_style, usage_scope=usage_scope, dhash=dhash,
        interaction_labels=final_interaction,
    )
    return {"promoted": True, "duplicate": False, "asset": asset}


def format_source_row(row: dict) -> dict[str, Any]:
    return {
        "source_id": row["source_id"], "kind": row["kind"], "target_kind": row["target_kind"],
        "name": row["name"], "url": row["url"], "enabled": bool(row["enabled"]),
        "auto_approve": bool(row["auto_approve"]), "sync_interval_hours": int(row["sync_interval_hours"]),
        "license_name": row["license_name"], "license_url": row["license_url"],
        "license_note": row["license_note"], "last_etag": row["last_etag"],
        "last_cursor": row["last_cursor"], "last_synced_at": row["last_synced_at"],
        "last_status": row["last_status"], "last_error": row["last_error"],
        "created_at": row["created_at"], "updated_at": row["updated_at"],
    }


def format_inbox_row(row: dict) -> dict[str, Any]:
    license_data = json.loads(row["license"])
    return {
        "item_id": row["item_id"], "sha256": row["sha256"], "dhash": row["dhash"],
        "blob_name": row["blob_name"], "bytes": row["bytes"], **json.loads(row["image_info"]),
        "title": row["title"], "emotions": json.loads(row["emotions"]), "tags": json.loads(row["tags"]),
        "description": row["description"], "caption_text": row.get("caption_text") or "",
        "usage_triggers": json.loads(row.get("usage_triggers") or "[]"),
        "meme_style": row.get("meme_style") or "chibi_reaction", "usage_scope": row["usage_scope"],
        **MemeInteractionLabels.model_validate_json(row.get("interaction_labels") or "{}").model_dump(),
        "confidence": float(row["confidence"]), "ai_tagged": bool(row["ai_tagged"]),
        "source": json.loads(row["source"]), "license": license_data,
        "license_required": not has_license(license_data.get("name", "")),
        "review_reason": row["review_reason"] or "旧版待审，需确认来源和使用范围",
        "subscription_id": row["subscription_id"], "status": row["status"], "created_at": row["created_at"],
    }


def validate_subscription_create(data: dict, default_sync_hours: int) -> dict[str, Any]:
    kind = data.get("kind")
    if kind not in {"remote_feed", "bilibili_creator"}:
        raise ValueError("订阅类型须为 remote_feed 或 bilibili_creator")
    name = _clean_title(data.get("name") or "", fallback="")
    if not name:
        raise ValueError("请填写订阅名称")
    raw_url = str(data.get("url") or "").strip()
    if not raw_url:
        raise ValueError("请填写订阅地址或标识")
    sync_hours = default_sync_hours if data.get("sync_interval_hours") is None else data.get("sync_interval_hours")
    if type(sync_hours) is not int or not 1 <= sync_hours <= 168:
        raise ValueError("同步周期须为 1 到 168 小时")
    if kind == "remote_feed":
        parse_public_https_url(raw_url)
        target_kind = data.get("target_kind") or ("github_dir" if _github_contents_api_url(raw_url) else "manifest")
        if target_kind not in {"manifest", "github_dir"}:
            raise ValueError("远程订阅目标类型须为 manifest 或 github_dir")
        if target_kind == "github_dir" and _github_contents_api_url(raw_url) is None:
            raise ValueError("GitHub 目录链接须为 github.com/{owner}/{repo}/tree/{ref}/{path}")
    else:
        target_kind = data.get("target_kind") or "space_dynamic"
        if target_kind not in {"space_dynamic", "article", "readlist"}:
            raise ValueError("B站订阅类型须为 space_dynamic、article 或 readlist")
        if target_kind == "space_dynamic" or (target_kind == "article" and not CV_RE.fullmatch(raw_url)):
            space_uid(raw_url)
        elif target_kind == "readlist" and not RL_RE.fullmatch(raw_url):
            raise ValueError("文集链接须为 rl{id} 或 bilibili.com/read/readlist/rl{id}")
    auto_approve = bool(data.get("auto_approve", False))
    license_url = str(data.get("license_url") or "").strip()
    if license_url:
        MemeLicense.provenance_url(license_url)
    return {
        "kind": kind, "target_kind": target_kind, "name": name, "url": raw_url,
        "enabled": int(bool(data.get("enabled", True))), "auto_approve": int(auto_approve),
        "sync_interval_hours": sync_hours, "license_name": str(data.get("license_name") or "")[:300],
        "license_url": license_url[:2048], "license_note": str(data.get("license_note") or "")[:3000],
    }


def validate_subscription_patch(row: dict, patch: dict, now: float) -> dict[str, Any]:
    updates: dict[str, Any] = {"updated_at": now}
    if "enabled" in patch and patch["enabled"] is not None:
        updates["enabled"] = int(bool(patch["enabled"]))
    if "name" in patch and patch["name"] is not None:
        name = _clean_title(patch["name"], fallback="")
        if not name:
            raise ValueError("订阅名称不能为空")
        updates["name"] = name
    if "auto_approve" in patch and patch["auto_approve"] is not None:
        updates["auto_approve"] = int(bool(patch["auto_approve"]))
    if "sync_interval_hours" in patch and patch["sync_interval_hours"] is not None:
        hours = patch["sync_interval_hours"]
        if type(hours) is not int or not 1 <= hours <= 168:
            raise ValueError("同步周期须为 1 到 168 小时")
        updates["sync_interval_hours"] = hours
    for field in ("license_name", "license_url", "license_note"):
        if field in patch and patch[field] is not None:
            val = str(patch[field]).strip()
            if field == "license_url" and val:
                MemeLicense.provenance_url(val)
            updates[field] = val
    return updates


class _PackFileItem(StrictModel):
    filename: str = Field(min_length=1, max_length=260)
    content_base64: str = Field(min_length=4, max_length=((MAX_BYTES + 2) // 3) * 4)


class _PackImportBody(StrictModel):
    character: str | None = Field(default=None, min_length=1, max_length=50)
    pack_path: str | None = Field(default=None, min_length=1, max_length=512)
    zip_base64: str | None = Field(default=None, min_length=4, max_length=32 * 1024 * 1024)
    files: list[_PackFileItem] = Field(default_factory=list, max_length=200)
    tag_mode: TagMode = "vlm_overwrite"
    auto_approve: bool = True
    author: str = Field(default="local_pack", min_length=1, max_length=300)
    license_name: str = Field(default="", max_length=300)
    license_url: str = Field(default="", max_length=2048)


def parse_import_pack_payload(
    content_type: str,
    raw_body: bytes,
    *,
    runtime_dir: Path,
    root_dir: Path,
    default_character_id: str,
) -> dict[str, Any]:
    """Decode multipart, raw zip, or JSON pack import payload with strict path-traversal & link checks."""
    ctype = content_type.lower()
    char_id, tag_mode, auto_approve = default_character_id, "vlm_overwrite", True
    author, license_name, license_url = "local_pack", "", ""
    pack_path: str | None = None
    zip_bytes: bytes | None = None
    uploaded_files: list[tuple[str, bytes]] = []

    if ctype.startswith("multipart/form-data"):
        msg = BytesParser(policy=default_email_policy).parsebytes(
            f"Content-Type: {content_type}\r\nMIME-Version: 1.0\r\n\r\n".encode("latin-1") + raw_body
        )
        fields: dict[str, str] = {}
        for part in msg.iter_parts():
            field_name = part.get_param("name", header="content-disposition")
            if not field_name:
                continue
            filename, payload = part.get_filename(), part.get_payload(decode=True) or b""
            if filename:
                if filename.lower().endswith(".zip") and zip_bytes is None and not uploaded_files:
                    zip_bytes = payload
                else:
                    uploaded_files.append((filename, payload))
            else:
                fields[field_name] = payload.decode("utf-8", errors="replace").strip()
        char_id = fields.get("character") or char_id
        if fields.get("tag_mode") in ("vlm_overwrite", "vlm_enrich", "trust_manifest"):
            tag_mode = fields["tag_mode"]
        auto_approve = fields.get("auto_approve", "true").lower() in {"1", "true", "yes"}
        author = fields.get("author") or author
        license_name = fields.get("license_name") or ""
        license_url = fields.get("license_url") or ""
        pack_path = fields.get("pack_path") or None
    elif ctype.startswith(("application/zip", "application/x-zip-compressed")):
        zip_bytes = raw_body
    else:
        try:
            parsed_json = json.loads(raw_body.decode("utf-8")) if raw_body else {}
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise ValueError("导入图包请求体须为 multipart/form-data、ZIP 或 JSON") from None
        data = _PackImportBody.model_validate(parsed_json)
        char_id, tag_mode, auto_approve = data.character or char_id, data.tag_mode, data.auto_approve
        author, license_name, license_url = data.author, data.license_name, data.license_url
        pack_path = data.pack_path
        if data.zip_base64:
            try:
                zip_bytes = base64.b64decode(data.zip_base64, validate=True)
            except (ValueError, binascii.Error):
                raise ValueError("ZIP base64 无效") from None
        for fitem in data.files:
            try:
                uploaded_files.append((fitem.filename, base64.b64decode(fitem.content_base64, validate=True)))
            except (ValueError, binascii.Error):
                raise ValueError(f"文件 {fitem.filename} base64 无效") from None

    resolved_pack: Path | None = None
    if pack_path is not None:
        raw_p = Path(pack_path)
        if ".." in raw_p.parts:
            raise ValueError("图包路径不能包含上级目录跳转")
        candidate = raw_p if raw_p.is_absolute() else (runtime_dir / raw_p)
        if linked(candidate):
            raise ValueError("图包路径不能使用链接")
        resolved = candidate.resolve()
        if not (resolved.is_relative_to(runtime_dir.resolve()) or resolved.is_relative_to(root_dir.resolve())):
            raise ValueError("图包路径须位于工作区或运行目录内")
        resolved_pack = resolved

    return {
        "path": resolved_pack, "zip_bytes": zip_bytes, "files": uploaded_files or None,
        "character_id": char_id, "tag_mode": tag_mode, "auto_approve": auto_approve,
        "author": author, "license_name": license_name, "license_url": license_url,
    }
