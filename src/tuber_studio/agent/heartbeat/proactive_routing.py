"""Production routing helpers bridging Heartbeat non-urgent content and Chat arrangements to owner_contact."""

from __future__ import annotations

import asyncio
import json
import re
from typing import Any

from ...core.identity import owner_address_label, without_model_identity
from ...core.store import dump
from ...persona.self_model import build_self_model_system_message
from .bus import HeartbeatEvent
from .contact_models import ShareSource
from .state import sanitize_pulse_text

_CJK_CHAR_RE = re.compile(r"[\u4e00-\u9fff]")
_LATIN_ENTITY_RE = re.compile(r"[A-Za-z][A-Za-z0-9._-]{2,}")
_BVID_ONLY_RE = re.compile(r"^(?:bv[0-9a-zA-Z]{6,}|av\d+)$", re.IGNORECASE)
_NOISE_LATIN = frozenset({"bilibili", "youtube", "hotmail", "http", "https", "www", "com", "video"})
_URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)
_PATH_RE = re.compile(r"(?:[A-Za-z]:\\|/(?:home|Users|var|etc|tmp|opt)/)[^\s'\"<>]+")
_SILENCE_TOKENS = frozenset({"", "silent", "silence", "none", "null", "skip", "静默", "不打扰", "无需打扰", "暂不打扰"})

DAILY_SHARE_EVENT_KINDS = frozenset(
    {"hot_topic", "curiosity_research", "video_candidate", "activity_pulse", "custom"}
)
_EMOTION_OBSERVATION_HINTS = ("fictional", "emotion", "mood", "affect", "diary", "想念", "心情")


def extract_research_query(topic: dict[str, Any]) -> str:
    title = str(topic.get("title") or "").strip()
    tags = [str(t).strip() for t in (topic.get("tags") or ()) if str(t).strip()]
    clean_title = re.sub(r"https?://\S+", " ", title)
    clean_title = re.sub(r"【[^】]{1,24}】|\[[^\]]{1,24}\]", " ", clean_title)
    clean_title = re.sub(r"[#｜|/\u200b-\u200d\ufe0f]+", " ", clean_title)
    clean_title = " ".join(clean_title.split())[:48].strip()
    if _BVID_ONLY_RE.match(clean_title):
        clean_title = ""
    filtered_tags = [
        t for t in tags
        if not _BVID_ONLY_RE.match(t) and len(t) >= 2 and t.lower() not in _NOISE_LATIN
    ]
    if filtered_tags and clean_title and filtered_tags[0] not in clean_title:
        candidate = f"{clean_title} {filtered_tags[0]}"[:64].strip()
    else:
        candidate = clean_title or (filtered_tags[0] if filtered_tags else "")
    return candidate if len(candidate) >= 4 else ""


def is_relevant_research_page(query: str, title: str, excerpt: str) -> bool:
    """Reject unrelated foreign/spam pages whose language or keywords miss the query."""
    page_text = f"{title} {excerpt}".strip()
    if not page_text:
        return False
    page_lower = page_text.lower()
    latin_tokens = [tok.lower() for tok in _LATIN_ENTITY_RE.findall(query) if tok.lower() not in _NOISE_LATIN]
    matched_latin = any(tok in page_lower for tok in latin_tokens)
    cjk_runs = _CJK_CHAR_RE.findall(query)
    if cjk_runs:
        if not _CJK_CHAR_RE.search(page_text):
            return matched_latin
        query_cjk = "".join(cjk_runs)
        if len(query_cjk) >= 2:
            bigrams = {query_cjk[i : i + 2] for i in range(len(query_cjk) - 1)}
            return matched_latin or any(bg in page_text for bg in bigrams)
        return matched_latin or (query_cjk in page_text)
    return matched_latin if latin_tokens else True


def is_explicit_silence(raw_text: str | None) -> bool:
    """Return True when a brief generator or model explicitly chose silence."""
    if raw_text is None:
        return False
    cleaned = re.sub(r"<think>.*?</think>", "", str(raw_text), flags=re.DOTALL).strip()
    normalized = cleaned.strip("。！？!?. \t\r\n").lower()
    return normalized in _SILENCE_TOKENS


def is_daily_share_batch(non_urgent_items: list[tuple[str, HeartbeatEvent, Any]]) -> bool:
    """Return True when non-urgent items are conversational daily-share candidates (not operational drafts/digests)."""
    if not non_urgent_items:
        return False
    for tag, ev, _ in non_urgent_items:
        if tag.startswith("draft:") or tag in {"attention", "daily_digest"}:
            return False
        if ev.severity == "urgent" or ev.kind == "daily_digest":
            return False
        if tag not in {"hot_topic", "observation"} and ev.kind not in DAILY_SHARE_EVENT_KINDS:
            return False
    return True


def classify_share_source(events: list[HeartbeatEvent]) -> ShareSource:
    """Classify heartbeat events into an owner_contact daily share source."""
    for ev in events:
        if ev.kind == "hot_topic" and ev.payload.get("popular"):
            return "fresh_news"
    for ev in events:
        src = f"{ev.source} {ev.dedup_key} {ev.title}".lower()
        if any(hint in src for hint in _EMOTION_OBSERVATION_HINTS):
            return "emotion"
    return "experience"


def build_daily_share_candidate(
    events: list[HeartbeatEvent],
    brief: str,
) -> dict[str, Any]:
    """Package a composed non-urgent heartbeat brief as an owner_contact daily_share candidate."""
    primary = events[0]
    source = classify_share_source(events)
    return {
        "share_source": source,
        "reason": sanitize_pulse_text(primary.title, owner_label="你")[:160] or "日常分享",
        "summary": brief,
        "dedup_key": f"hb_share:{primary.dedup_key}"[:240],
        "required_media": ["text"],
    }


def sanitize_commitment_copy(raw_text: str, *, fallback: str = "预约跟进", max_len: int = 120) -> str:
    """Strip URLs, local paths, tracebacks, and credentials from cross-channel commitment text."""
    cleaned = _URL_RE.sub("", str(raw_text or ""))
    cleaned = _PATH_RE.sub("", cleaned)
    cleaned = sanitize_pulse_text(cleaned, owner_label="你")
    cleaned = " ".join(cleaned.split()).strip()[:max_len]
    return cleaned or fallback


def fallback_aqua_brief(char: dict[str, Any], events: list[HeartbeatEvent]) -> str:
    owner = owner_address_label(char)
    urgent = [e for e in events if e.severity == "urgent"]
    attention = [e for e in events if e.severity == "attention"]
    research = [e for e in events if e.kind == "curiosity_research" and e.payload.get("sources")]
    hot = [e for e in events if e.kind == "hot_topic"]
    parts: list[str] = []
    if urgent:
        parts.append(f"{owner}，先跟你说个急事：{urgent[0].summary}")
    elif attention:
        parts.append(f"{owner}，顺便跟你说一声：{attention[0].summary}")
    elif hot:
        top = hot[0]
        parts.append(top.summary or top.title)
    else:
        parts.append(f"{owner}，顺便提一下，{events[0].summary}")
    if research:
        src = research[0].payload["sources"][0]
        parts.append(f"我还顺手搜了点资料（{src.get('title') or '公开来源'}），大致是：{src.get('excerpt', '')[:100]}")
    elif len(events) > 1 and events[1].kind != "curiosity_research":
        parts.append(events[1].summary)
    return sanitize_pulse_text(" ".join(parts), owner_label=owner)


def load_pulse_by_id(store: Any, pulse_id: str) -> dict[str, Any] | None:
    row = store.one("SELECT * FROM agent_heartbeat_pulses WHERE id=?", (pulse_id,))
    if not row:
        return None
    item = dict(row)
    for field, default in (("sources", []), ("payload", {})):
        try:
            item[field] = json.loads(item.get(field) or json.dumps(default))
        except (TypeError, ValueError):
            item[field] = default
    return item


def apply_routed_daily_share_outcome(
    store: Any,
    owner_contact: Any,
    result: dict[str, Any],
    oc_result: dict[str, Any],
) -> None:
    """Sync Chat pulse visibility or suppression status after owner_contact dispatches a daily_share."""
    dispatched_share = next(
        (item for item in oc_result.get("dispatched") or () if item.get("kind") == "daily_share"),
        None,
    )
    if dispatched_share is None:
        result["pulse"] = None
        result["emitted"] = 0
        return
    if dispatched_share.get("status") in {"accepted", "delivered"}:
        if dispatched_share.get("channel") == "chat":
            receipts = owner_contact.contact_store.list_receipts(request_id=dispatched_share["id"])
            if receipts and receipts[0].external_message_id:
                result["pulse"] = load_pulse_by_id(store, receipts[0].external_message_id)
        return
    result["pulse"] = None
    result["rate_limited"] = str(dispatched_share.get("status") or "unavailable")


async def compose_owner_brief(
    runtime: Any,
    char: dict[str, Any],
    events: list[HeartbeatEvent],
    research_sources: list[dict[str, str]],
    *,
    account_facts: dict[str, Any] | None = None,
    brief_generator: Any = None,
    allow_silence: bool = False,
) -> str:
    """Compose a concise natural first-person Aqua brief, allowing explicit silence on daily shares."""
    owner = owner_address_label(char)
    has_urgent = any(e.severity == "urgent" for e in events)
    has_hot = any(e.kind in {"hot_topic", "curiosity_research"} for e in events)
    if has_urgent:
        task_intent = (
            f"把下面需要立刻处理的异常，用 Aqua 清晰直接的第一人称口吻告诉{owner}。"
            "控制在 1-2 句话内；只写已给材料里的事实，不输出 JSON、不吐原始堆栈或凭据。"
        )
    elif has_hot:
        task_intent = (
            f"从公开材料里选一个你现在想和{owner}聊的细节。区分发现、看过和查证过的内容，"
            "只根据已有证据自然表达，不编造链接。"
        )
    else:
        task_intent = (
            f"用 Aqua 自然口语轻声向{owner}提一句刚新增的待处理草稿或小动静，控制在 1-2 句话内；"
            "不用「心跳巡检」「刚完成一轮巡检」等机械套话，只写已给事实。"
        )
    if allow_silence and not has_urgent:
        task_intent += " 如果这件事当下不值得专门打扰对方，直接回复「静默」。"
    sys_msg = build_self_model_system_message(
        char,
        channel="owner_chat",
        scene="后台主动简报",
        task_intent=task_intent,
        operating_account=account_facts,
        situation="后台出现了新的异常变化、待确认草稿或值得分享的视频话题。",
    )
    prompt_payload = {
        "owner_address": owner,
        "events": [
            {"kind": e.kind, "severity": e.severity, "title": e.title, "summary": e.summary}
            | ({"source_kind": e.payload.get("source_kind", "discovered")} if e.kind == "hot_topic" else {})
            for e in events[:4]
        ],
        "verified_sources": [
            {"title": s.get("title", ""), "url": s.get("url", ""), "excerpt": s.get("excerpt", "")[:160]}
            for s in research_sources[:2]
        ],
    }
    messages = [sys_msg, {"role": "user", "content": dump(prompt_payload)}]

    if callable(brief_generator):
        try:
            raw_gen = await brief_generator(messages, char)
            if allow_silence and not has_urgent and is_explicit_silence(raw_gen):
                return ""
            cleaned = sanitize_pulse_text(raw_gen, owner_label=owner)
            if cleaned:
                return cleaned
        except Exception:
            pass

    settings = getattr(runtime, "settings", None)
    has_key = bool(settings and callable(getattr(settings, "provider_key", None)) and settings.provider_key("omni"))
    provider = (
        runtime.foreground_chat_llm()
        if callable(getattr(runtime, "foreground_chat_llm", None))
        else getattr(runtime, "chat_llm", None) or getattr(runtime, "llm", None)
    )
    if has_key and provider is not None and callable(getattr(provider, "generate_text", None)):
        try:
            slot = (
                runtime.offline_generation("background")
                if callable(getattr(runtime, "offline_generation", None))
                else asyncio.Lock()
            )
            async with asyncio.timeout(20), slot:
                with without_model_identity():
                    raw = await provider.generate_text(messages, max_tokens=220)
            if allow_silence and not has_urgent and is_explicit_silence(raw):
                return ""
            cleaned = sanitize_pulse_text(raw, owner_label=owner)
            if cleaned:
                return cleaned
        except Exception:
            pass

    # A private share needs an actual decision. Keep the factual fallback on the operator panel.
    if allow_silence and not has_urgent and has_hot:
        return ""
    return fallback_aqua_brief(char, events)
