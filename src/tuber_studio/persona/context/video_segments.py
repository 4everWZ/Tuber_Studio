"""Video segment normalization, token budgeting, chapter digests, and slicing helpers."""

from __future__ import annotations

import json
import math
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

from .subtitles import timestamp
from .temporal import format_relative_elapsed

DEFAULT_VIDEO_BASE_TOKEN_LIMIT = 24_000
DEFAULT_SEGMENT_SLICE_MAX_CHARS = 6_000


@dataclass(frozen=True, slots=True)
class VideoSegmentRef:
    """Normalized timestamped subtitle, ASR, or visual observation segment."""

    part: int
    cid: str
    part_title: str
    kind: str
    start: float
    end: float
    text: str
    segment_id: str = ""


@dataclass(frozen=True, slots=True)
class VideoChapterDigest:
    """Bounded chapter digest used when full video transcript exceeds the base budget."""

    part: int
    cid: str
    part_title: str
    start: float
    end: float
    segment_count: int
    char_count: int
    preview: str
    frame_notes: tuple[str, ...] = ()


def _is_cjk(char: str) -> bool:
    code = ord(char)
    return (
        0x3400 <= code <= 0x4DBF
        or 0x4E00 <= code <= 0x9FFF
        or 0xF900 <= code <= 0xFAFF
        or 0x3000 <= code <= 0x30FF
        or 0xFF00 <= code <= 0xFFEF
    )


def estimate_tokens(text: str) -> int:
    """Fast CJK-aware token estimate for local base-context budgeting."""
    if not text:
        return 0
    cjk_count = sum(1 for ch in text if _is_cjk(ch))
    non_cjk = "".join(ch for ch in text if not _is_cjk(ch))
    non_cjk_tokens = (len(non_cjk.encode("utf-8")) + 3) // 4
    return max(1, cjk_count + non_cjk_tokens)


def estimate_messages_tokens(
    messages: Sequence[dict[str, Any]],
    token_counter: Callable[[str], int] | None = None,
) -> int:
    counter = token_counter or estimate_tokens
    total = 0
    for msg in messages:
        total += 4
        content = msg.get("content")
        if isinstance(content, str):
            total += counter(content)
        elif isinstance(content, list):
            for part in content:
                if isinstance(part, str):
                    total += counter(part)
                    continue
                if not isinstance(part, dict):
                    total += counter(json.dumps(part, ensure_ascii=False))
                    continue
                part_type = str(part.get("type") or "").strip().lower()
                if part_type in {"image_url", "input_image"} or "image_url" in part or "input_image" in part:
                    total += 256
                elif part_type in {"text", "input_text"} or isinstance(part.get("text"), str):
                    text = str(part.get("text") or "")
                    if text:
                        total += counter(text)
                else:
                    total += counter(json.dumps(part, ensure_ascii=False))
        elif content is not None:
            total += counter(json.dumps(content, ensure_ascii=False))
        if msg.get("tool_calls"):
            total += counter(json.dumps(msg["tool_calls"], ensure_ascii=False))
    return total


def _safe_float(value: Any, default: float = 0.0) -> float:
    try:
        num = float(value)
    except (TypeError, ValueError):
        return default
    return num if math.isfinite(num) and num >= 0 else default


def _part_catalog(material: dict[str, Any]) -> dict[str, tuple[int, str]]:
    metadata = material.get("metadata") if isinstance(material.get("metadata"), dict) else {}
    parts_meta = metadata.get("parts") if isinstance(metadata.get("parts"), list) else []
    catalog: dict[str, tuple[int, str]] = {}
    for index, entry in enumerate(parts_meta, start=1):
        if not isinstance(entry, dict):
            continue
        cid = str(entry.get("cid") or "").strip()
        if not cid:
            continue
        page = entry.get("page")
        page_num = int(page) if isinstance(page, int) and page >= 1 else index
        title = str(entry.get("part") or entry.get("title") or "").strip()
        catalog[cid] = (page_num, title)
    return catalog


def normalize_video_segments(material: dict[str, Any]) -> list[VideoSegmentRef]:
    """Extract normalized, sorted subtitle/ASR/visual segments from a video material dict."""
    if not isinstance(material, dict):
        return []
    catalog = _part_catalog(material)
    raw_parts = material.get("parts") if isinstance(material.get("parts"), list) else []
    segments: list[VideoSegmentRef] = []
    fallback_part = 1
    for part in raw_parts:
        if not isinstance(part, dict):
            continue
        cid = str(part.get("cid") or "").strip()
        if cid and cid in catalog:
            part_num, part_title = catalog[cid]
        else:
            raw_page = part.get("page")
            part_num = int(raw_page) if isinstance(raw_page, int) and raw_page >= 1 else fallback_part
            part_title = str(part.get("title") or part.get("part") or "").strip()
            if cid:
                catalog[cid] = (part_num, part_title)
            fallback_part += 1
        kind = str(part.get("kind") or "").strip()
        if not kind:
            if part.get("visual"):
                kind = "visual_observation"
            elif part.get("asr"):
                kind = "audio_transcript"
            else:
                kind = "subtitle"
        for seg in part.get("segments") or ():
            if not isinstance(seg, dict):
                continue
            text = " ".join(str(seg.get("text") or "").split())
            if not text:
                continue
            start = _safe_float(seg.get("start"), 0.0)
            end = max(start, _safe_float(seg.get("end"), start))
            seg_id = str(seg.get("id") or "").strip()
            segments.append(
                VideoSegmentRef(
                    part=part_num,
                    cid=cid,
                    part_title=part_title,
                    kind=kind,
                    start=start,
                    end=end,
                    text=text,
                    segment_id=seg_id,
                )
            )
    kind_order = {"subtitle": 0, "audio_transcript": 1, "visual_observation": 2}
    segments.sort(key=lambda item: (item.part, item.start, kind_order.get(item.kind, 3), item.end))
    return segments


def _format_segment_line(seg: VideoSegmentRef) -> str:
    prefix = "画面" if seg.kind == "visual_observation" else "语音" if seg.kind == "audio_transcript" else "字幕"
    return f"[{prefix} {timestamp(seg.start)}] {seg.text}"


def build_video_chapter_digests(
    material: dict[str, Any],
    *,
    target_chapters: int = 10,
    max_window_seconds: float = 300.0,
) -> list[VideoChapterDigest]:
    """Group long video segments into bounded chapter digests for >24K fallback."""
    segments = normalize_video_segments(material)
    if not segments:
        return []
    metadata = material.get("metadata") if isinstance(material.get("metadata"), dict) else {}
    explicit_chapters = metadata.get("chapters") if isinstance(metadata.get("chapters"), list) else []

    by_part: dict[int, list[VideoSegmentRef]] = {}
    for seg in segments:
        by_part.setdefault(seg.part, []).append(seg)

    digests: list[VideoChapterDigest] = []
    if explicit_chapters:
        for chapter in explicit_chapters:
            if not isinstance(chapter, dict):
                continue
            part_num = int(chapter.get("part") or 1)
            start = _safe_float(chapter.get("start"), 0.0)
            end = max(start, _safe_float(chapter.get("end"), start))
            matched = [
                seg for seg in by_part.get(part_num, ()) if seg.end >= start and seg.start <= end
            ]
            if not matched:
                continue
            text_segs = [seg for seg in matched if seg.kind != "visual_observation"]
            frame_segs = [seg for seg in matched if seg.kind == "visual_observation"]
            title = str(chapter.get("title") or matched[0].part_title or f"章节 {timestamp(start)}").strip()
            preview = _chapter_preview(text_segs or matched, headline=title)
            digests.append(
                VideoChapterDigest(
                    part=part_num,
                    cid=matched[0].cid,
                    part_title=matched[0].part_title,
                    start=start,
                    end=end,
                    segment_count=len(matched),
                    char_count=sum(len(seg.text) for seg in matched),
                    preview=preview,
                    frame_notes=tuple(f"[{timestamp(seg.start)}] {seg.text[:80]}" for seg in frame_segs[:3]),
                )
            )
        if digests:
            return digests

    per_part_target = max(2, min(target_chapters, max(2, target_chapters // max(1, len(by_part)))))
    for part_num in sorted(by_part):
        part_segs = by_part[part_num]
        part_start = part_segs[0].start
        part_end = max(seg.end for seg in part_segs)
        span = max(1.0, part_end - part_start)
        window = min(max_window_seconds, max(30.0, span / per_part_target))
        if span / window > per_part_target * 2:
            window = span / per_part_target
        buckets: dict[int, list[VideoSegmentRef]] = {}
        for seg in part_segs:
            idx = int((seg.start - part_start) // window)
            buckets.setdefault(idx, []).append(seg)
        for idx in sorted(buckets):
            bucket = buckets[idx]
            win_start = bucket[0].start
            win_end = max(seg.end for seg in bucket)
            text_segs = [seg for seg in bucket if seg.kind != "visual_observation"]
            frame_segs = [seg for seg in bucket if seg.kind == "visual_observation"]
            digests.append(
                VideoChapterDigest(
                    part=part_num,
                    cid=bucket[0].cid,
                    part_title=bucket[0].part_title,
                    start=win_start,
                    end=win_end,
                    segment_count=len(bucket),
                    char_count=sum(len(seg.text) for seg in bucket),
                    preview=_chapter_preview(text_segs or bucket),
                    frame_notes=tuple(f"[{timestamp(seg.start)}] {seg.text[:80]}" for seg in frame_segs[:3]),
                )
            )
    return digests


def _chapter_preview(segments: Sequence[VideoSegmentRef], *, headline: str = "") -> str:
    if not segments:
        return headline
    parts: list[str] = []
    if headline:
        parts.append(headline)
    head = segments[0].text[:110]
    parts.append(head)
    if len(segments) >= 3:
        mid = segments[len(segments) // 2].text[:90]
        if mid and mid != head:
            parts.append(mid)
    if len(segments) >= 2:
        tail = segments[-1].text[:90]
        if tail and tail != head:
            parts.append(tail)
    return " / ".join(parts)[:280]


def slice_video_segments(
    material: dict[str, Any],
    *,
    part: int | None = None,
    cid: str | None = None,
    start_seconds: float | None = None,
    end_seconds: float | None = None,
    max_chars: int = DEFAULT_SEGMENT_SLICE_MAX_CHARS,
) -> dict[str, Any]:
    """Fetch bounded timestamped subtitle/ASR/visual slices for `read_video_segment`."""
    metadata = material.get("metadata") if isinstance(material.get("metadata"), dict) else {}
    bvid = str(metadata.get("bvid") or "")
    segments = normalize_video_segments(material)
    target_cid = str(cid).strip() if cid is not None else None
    start_bound = _safe_float(start_seconds, 0.0) if start_seconds is not None else None
    end_bound = _safe_float(end_seconds, 0.0) if end_seconds is not None else None

    filtered: list[VideoSegmentRef] = []
    for seg in segments:
        if part is not None and seg.part != part:
            continue
        if target_cid and seg.cid != target_cid:
            continue
        if start_bound is not None and seg.end < start_bound:
            continue
        if end_bound is not None and seg.start > end_bound:
            continue
        filtered.append(seg)

    lines: list[str] = []
    returned: list[dict[str, Any]] = []
    used = 0
    has_more = False
    next_start: float | None = None
    last_part: int | None = None

    for idx, seg in enumerate(filtered):
        line = _format_segment_line(seg)
        header = f"P{seg.part}" + (f" {seg.part_title}" if seg.part_title else "")
        need_header = seg.part != last_part
        projected = used + (len(header) + 1 if need_header else 0) + len(line) + 1
        if returned and projected > max(200, int(max_chars)):
            has_more = True
            next_start = seg.start
            break
        if need_header:
            lines.append(header)
            used += len(header) + 1
            last_part = seg.part
        lines.append(line)
        used += len(line) + 1
        seg_entry: dict[str, Any] = {
            "part": seg.part,
            "cid": seg.cid,
            "kind": seg.kind,
            "start": seg.start,
            "end": seg.end,
            "text": seg.text,
        }
        if seg.segment_id:
            seg_entry["id"] = seg.segment_id
        returned.append(seg_entry)
        if not returned and idx == len(filtered) - 1:
            break

    actual_start = returned[0]["start"] if returned else (start_bound or 0.0)
    actual_end = max((item["end"] for item in returned), default=(end_bound or actual_start))
    return {
        "ok": True,
        "bvid": bvid,
        "part": part,
        "cid": target_cid,
        "start_seconds": actual_start,
        "end_seconds": actual_end,
        "content": "\n".join(lines),
        "segment_count": len(returned),
        "has_more": has_more,
        "next_start_seconds": next_start,
        "segments": returned,
    }


def _video_header_lines(
    material: dict[str, Any], *, first_impression: str = "", account_uid: str = ""
) -> list[str]:
    metadata = material.get("metadata") if isinstance(material.get("metadata"), dict) else {}
    lines = ["【观看视频材料】"]
    if bvid := str(metadata.get("bvid") or "").strip():
        lines.append(f"- BV号：{bvid}")
    if title := str(metadata.get("title") or "").strip():
        lines.append(f"- 标题：{title}")
    owner = str(metadata.get("owner") or "").strip()
    owner_uid = str(metadata.get("owner_uid") or "").strip()
    if owner or owner_uid:
        uid_part = f" (UID:{owner_uid})" if owner_uid else ""
        ownership = ""
        if owner_uid and account_uid:
            ownership = "（本账号的投稿）" if owner_uid == account_uid else "（其他账号的投稿，本轮以观众身份阅读）"
        lines.append(f"- UP主：{owner or '未知'}{uid_part}{ownership}")
    if duration := metadata.get("duration"):
        lines.append(f"- 时长：{timestamp(_safe_float(duration))}（{int(_safe_float(duration))}秒）")
    if pub_elapsed := format_relative_elapsed(
        metadata.get("pubdate") if metadata.get("pubdate") is not None else metadata.get("published_at"),
        include_hm=False,
    ):
        lines.append(f"- 投稿时间：{pub_elapsed}")
    tags = [str(tag).strip() for tag in (metadata.get("tags") or ()) if str(tag).strip()]
    if tags:
        lines.append(f"- 标签：{'、'.join(tags[:12])}")
    if desc := str(metadata.get("description") or "").strip():
        bounded_desc = desc if len(desc) <= 1200 else desc[:1200] + "…"
        lines.append(f"- 简介：{bounded_desc}")
    if impression := str(first_impression or material.get("first_impression") or "").strip():
        lines.append(f"- 初看印象：{impression}")
    return lines


def format_video_base_text(
    material: dict[str, Any],
    *,
    first_impression: str = "",
    account_uid: str = "",
    max_tokens: int = DEFAULT_VIDEO_BASE_TOKEN_LIMIT,
    token_counter: Callable[[str], int] | None = None,
) -> tuple[str, bool, int]:
    """Render watched video base text, degrading to chapter digests if > max_tokens."""
    counter = token_counter or estimate_tokens
    header_lines = _video_header_lines(material, first_impression=first_impression, account_uid=account_uid)
    segments = normalize_video_segments(material)

    if not segments:
        text = "\n".join([*header_lines, "", "（暂无可用字幕或画面观察记录）"])
        return text, False, counter(text)

    body_lines: list[str] = ["", "【完整字幕、转录与画面记录】"]
    current_part: int | None = None
    for seg in segments:
        if seg.part != current_part:
            part_label = f"P{seg.part}" + (f" {seg.part_title}" if seg.part_title else "")
            body_lines.append(f"## {part_label}")
            current_part = seg.part
        body_lines.append(_format_segment_line(seg))

    full_text = "\n".join([*header_lines, *body_lines])
    full_tokens = counter(full_text)
    if full_tokens <= max_tokens:
        return full_text, False, full_tokens

    digests = build_video_chapter_digests(material)
    digest_lines = [
        "",
        "【分章节摘要（全文较长已折叠）】",
        f"提示：完整字幕/转录约 {full_tokens} tokens，超过 {max_tokens} tokens 直载上限。"
        "若需查看某一段的逐字原话或细看画面，请调用 `read_video_segment`（传入 part、start_seconds、end_seconds）或 `inspect_video_frames`。",
    ]
    for chapter in digests:
        part_tag = f"P{chapter.part}" + (f" {chapter.part_title}" if chapter.part_title else "")
        line = (
            f"- {part_tag} [{timestamp(chapter.start)}-{timestamp(chapter.end)}] "
            f"(start_seconds={int(chapter.start)}, end_seconds={int(math.ceil(chapter.end))}, "
            f"{chapter.segment_count}段): {chapter.preview}"
        )
        digest_lines.append(line)
        for note in chapter.frame_notes:
            digest_lines.append(f"  · 画面观察 {note}")

    degraded_text = "\n".join([*header_lines, *digest_lines])
    return degraded_text, True, counter(degraded_text)


__all__ = [
    "DEFAULT_SEGMENT_SLICE_MAX_CHARS",
    "DEFAULT_VIDEO_BASE_TOKEN_LIMIT",
    "VideoChapterDigest",
    "VideoSegmentRef",
    "build_video_chapter_digests",
    "estimate_messages_tokens",
    "estimate_tokens",
    "format_video_base_text",
    "normalize_video_segments",
    "slice_video_segments",
]
