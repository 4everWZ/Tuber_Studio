"""Read-only retrieval over the current account's already resolved video material."""

import json
import re
import unicodedata
from collections import Counter

from ...core.models import content_hash
from ...persona.context.video_segments import DEFAULT_SEGMENT_SLICE_MAX_CHARS, normalize_video_segments

_PAGE = re.compile(r"(?<![a-z0-9])p\s*(\d{1,6})(?![a-z0-9])|第\s*(\d{1,6})\s*p")
_TIME = re.compile(r"(?<![\d:])(?:(\d{1,4}):)?(\d{1,6}):([0-5]\d)(?![\d:])|(\d{1,6})分([0-5]?\d)秒")
_SOURCES = {"subtitle": "字幕", "audio_transcript": "音频转写", "visual_observation": "画面观察"}


def public_work_binding(thread):
    """Bind a non-video invitation to the same public body and bounded image sources on recheck."""
    return content_hash([thread.get("public_text") or "", thread.get("_work_images") or []])


def comment_material(material, thread, allowed=None):
    """Scope both native read tools and excerpt selection to the same source and read range."""
    bvid = (thread.get("target") or {}).get("bvid")
    if not bvid or (material or {}).get("metadata", {}).get("bvid") != bvid:
        return None
    if allowed is None:
        return material
    parts = [
        part | {"segments": [s for s in part["segments"] if s["id"] in allowed]}
        for part in material["parts"]
    ]
    return material | {"parts": parts} if any(p["segments"] for p in parts) else None


def _normal(text):
    return unicodedata.normalize("NFKC", text).casefold()


def _terms(text):
    # Overlapping character pairs let Chinese questions match partial phrases without a tokenizer.
    return set(re.findall(r"(?=([\u3400-\u9fff]{2}))", text)) | set(re.findall(r"[a-z0-9]{2,}", text))


def _excerpt(seg):
    return {
        "id": seg.segment_id, "cid": seg.cid, "part": seg.part,
        "start": seg.start, "end": seg.end, "text": seg.text,
        "source_label": f"P{seg.part} {_SOURCES.get(seg.kind, seg.kind)}",
    }


def cited_video_segments(material, allowed):
    """Rehydrate prior excerpts for a persona refresh without searching for different evidence."""
    return [_excerpt(seg) for seg in normalize_video_segments(material) if seg.segment_id in allowed]


def _seconds(clock):
    hours, minutes, secs, zh_min, zh_sec = (int(v or 0) for v in clock.groups())
    return 3600 * hours + 60 * (minutes + zh_min) + secs + zh_sec


def _bounded_timeline(excerpts):
    """Keep complete spans or defer to sampling. Include wire metadata in the budget."""
    timeline = []
    budget = DEFAULT_SEGMENT_SLICE_MAX_CHARS - 2
    for excerpt in excerpts:
        budget -= len(json.dumps(excerpt, ensure_ascii=False, separators=(",", ":"))) + 1
        if budget < 0:
            return None
        timeline.append(excerpt)
    return timeline


def comment_video_context(material, thread, allowed=None, *, quote=None):
    """Locate excerpts by an original comment (or its verified quotation), never by generated prose."""
    context = {"bvid": (thread.get("target") or {}).get("bvid"), "scope": "comment_only", "segments": []}
    material = comment_material(material, thread, allowed)
    source = (thread.get("source") or {}).get("text") or ""
    if not material or not source.strip() or (quote is not None and quote not in source):
        return context
    if title := material["metadata"].get("title"):
        context["title"] = title
    segments = normalize_video_segments(material)
    if thread.get("work_invitation") and quote is None:
        # Preserve adjacent dialogue when the authorized timeline fits, including
        # per-segment metadata so many tiny captions cannot exhaust the window.
        timeline = _bounded_timeline(
            _excerpt(seg) for seg in segments if seg.segment_id and seg.cid and seg.text.strip()
        )
        if timeline:
            return context | {"scope": "excerpts", "segments": timeline}

    full = _normal(source)
    query = _normal(quote or source)
    page = _PAGE.search(query) or _PAGE.search(full)
    clock = _TIME.search(query) or _TIME.search(full)
    seconds = _seconds(clock) if clock else None
    terms = _terms(_TIME.sub(" ", _PAGE.sub(" ", query)))
    matches = []
    frequency = Counter()
    for seg in segments:
        if not seg.segment_id or not seg.cid or (page and seg.part != int(page[1] or page[2])):
            continue
        if seconds is not None and not seg.start <= seconds <= seg.end:
            continue
        overlap = terms & _terms(_normal(seg.text))
        if not overlap and seconds is None:
            continue
        matches.append((seg, overlap))
        frequency.update(overlap)
    # Prefer distinctive matches over repeated boilerplate. Keep original IDs and exact time bounds.
    matches.sort(key=lambda pair: -sum(1 / frequency[token] for token in sorted(pair[1])))
    remaining = DEFAULT_SEGMENT_SLICE_MAX_CHARS
    for seg, _ in matches[:6]:
        if context["segments"] and len(seg.text) > remaining:
            break
        context["segments"].append(_excerpt(seg))
        remaining -= len(seg.text)
    if thread.get("work_invitation") and quote is None and remaining > 0:
        # Reserve space for explicit matches before sampling the remaining material.
        # Present the selected spans in source order, even for a targeted invitation.
        seen = {item["id"] for item in context["segments"]}
        available = [s for s in segments if s.segment_id and s.cid and s.text.strip() and s.segment_id not in seen]
        count = min(12 - len(seen), len(available))
        for index in range(count):
            segment = available[round(index * (len(available) - 1) / max(1, count - 1))]
            if segment.segment_id in seen or remaining <= 0:
                continue
            excerpt = _excerpt(segment)
            excerpt["text"] = segment.text[:max(1, remaining // (count - index))]
            remaining -= len(excerpt["text"])
            context["segments"].append(excerpt)
            seen.add(segment.segment_id)
        order = {s.segment_id: i for i, s in enumerate(segments)}
        context["segments"].sort(key=lambda excerpt: order[excerpt["id"]])
    if context["segments"]:
        context["scope"] = "excerpts"
    return context


def material_evidence_segments(materials):
    """Extract verified text spans from read comment attachments (articles and sampled images)."""
    segments = []
    for item in materials or ():
        if not isinstance(item, dict) or item.get("status") != "read":
            continue
        if title := str(item.get("title") or "").strip():
            segments.append({"text": title})
        if text := str(item.get("text") or "").strip():
            segments.append({"text": text})
        for frame in item.get("frames") or ():
            if isinstance(frame, dict) and (caption := str(frame.get("text") or "").strip()):
                segments.append({"text": caption})
    return segments


def contribution_review_materials(video_segments, comment_materials):
    """Project the same bounded, observed public sources into either contribution reviewer."""
    videos = {item["id"]: item for item in video_segments if item.get("id")}
    attachments = []
    for item in comment_materials or ():
        excerpts = material_evidence_segments([item])
        if excerpts:
            attachments.append({"kind": item.get("kind", ""), "coverage": item.get("coverage"),
                                "excerpts": [segment["text"][:800] for segment in excerpts[:4]]})
            if len(attachments) == 8:
                break
    spans = [
        {key: item[key] for key in ("id", "cid", "part", "start", "end", "source_label", "text") if key in item}
        for item in videos.values()
    ]
    return {
        "video_segments": _bounded_timeline(spans) or [
            item | {"text": str(item.get("text") or "")[:800]} for item in spans[:8]
        ],
        "attachments": attachments,
    }


def matches_comment_evidence(value, thread, video_context, extra=()):
    """Only an observed comment, excerpt or successful video tool result can supply an anchor."""
    value = str(value or "").strip()
    if not value or not video_context.get("bvid"):
        return True
    source = thread.get("source") or {}
    quote = value.strip("“”「」\"")
    if source.get("comment_id") and value == f"public:{source['comment_id']}":
        return True
    if len(quote) >= 2 and quote in (source.get("text") or ""):
        return True
    location = _normal(value)
    page, clock = _PAGE.match(location), _TIME.search(location)
    timed = page and clock and not location[page.end():clock.start()].strip() and clock.end() == len(location)
    for seg in [*video_context.get("segments", []), *extra]:
        if value == seg.get("id") or (len(quote) >= 2 and quote in seg.get("text", "")):
            return True
        if timed and seg.get("part") == int(page[1] or page[2]) and seg["start"] <= _seconds(clock) <= seg["end"]:
            return True
    return False


def require_comment_evidence(signal, thread, video_context, extra=()):
    value = signal.get("evidence") if isinstance(signal, dict) else getattr(signal, "evidence", "")
    if not matches_comment_evidence(value, thread, video_context, extra):
        raise ValueError("本次互动的依据无法在原评或已读片段中核实，保留原稿与诊断")


def viewing_issue(text, context, *, video_tool_read=False):
    """Flag explicit first-person viewing assertions without rewriting or blocking ordinary discussion."""
    if not context.get("bvid"):
        return None
    visible = re.sub(r'“[^”]*”|「[^」]*」|"[^"]*"|\x60[^\x60]*\x60', " ", text)
    if re.search(r"(?:我|刚|已经)(?:刚刚?|已经)?(?:从头到尾|完整地?)看完|(?:我|刚|已经)看完了?(?:整期|整部|整个视频)", visible):
        return "本轮仅提供片段或评论，无法核实完整观看，原稿留待审核"
    if not video_tool_read and not context.get("segments") and re.search(
        r"(?:我|刚|已经)(?:刚刚?|已经)?看(?:过|完|了)了?(?:这(?:个视频|部|期|段)|该视频|原片|视频|整期|整段|[，。！]|$)"
        r"|(?:这(?:个视频|期|段)|原片|视频)我(?:刚刚?|已经)?看(?:过|完|了)", visible,
    ):
        return "本轮未读到原片片段，无法核实观看表述，原稿留待审核"
    return None
