"""Export desensitized DPO/ORPO preference pairs from Tuber Studio SQLite state (strictly read-only)."""

from __future__ import annotations

import argparse
import ipaddress
import json
import re
import sqlite3
import sys
from collections import defaultdict
from collections.abc import Iterable, Sequence
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
SRC_ROOT = ROOT / "src"
for _path in (str(ROOT), str(SRC_ROOT)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

from tools.check_release_privacy import SCRUBBED_PROFILE  # noqa: E402
from tools.check_release_privacy import categories as privacy_categories  # noqa: E402
from tuber_studio.core.text import (  # noqa: E402
    detect_reasoning_leak,
    detect_sampling_jargon,
)

AVALON_CLICHE_TICS: tuple[str, ...] = (
    "低功耗",
    "散热风扇",
    "节能模式",
    "待机模式",
)

CHOSEN_STATUSES = frozenset({"published", "approved", "copied"})
REJECTED_STATUSES = frozenset(
    {"rejected", "rejected_by_platform", "superseded", "invalidated", "failed", "cancelled"}
)
SKIP_NON_TEXT_KINDS = frozenset({"comment_like", "dynamic_like", "video_like", "video_fav", "video_coin"})

_TAILNET_V4 = ipaddress.ip_network("100.64.0.0/10")
_IPV4_CANDIDATE_RE = re.compile(r"(?<![\w.])(\d{1,3}(?:\.\d{1,3}){3})(?::\d{1,5})?(?![\w.])")
_TAILNET_HOST_RE = re.compile(r"\b[a-z0-9][a-z0-9._-]+\.ts\.net(?::\d{1,5})?\b", re.IGNORECASE)
_TAILNET_V6_RE = re.compile(r"\bfd7a:115c:a1e0:[0-9a-f:]+\b", re.IGNORECASE)

_SECRET_KV_RE = re.compile(
    r"(?i)\b("
    r"SESSDATA|bili_jct|DedeUserID(?:__ckMd5)?|buvid3|buvid4|ac_time_value|"
    r"refresh_token|access_token|api_key|secret_key|client_secret|bearer_token|"
    r"password|passwd|cookie|token|secret"
    r")\s*([:=])\s*([^\s;,\"'<>]+)"
)
_BEARER_RE = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._\-~+/=]{6,}")
_TOKEN_PREFIX_RE = re.compile(r"\b(?:sk-[A-Za-z0-9_-]{12,}|gh[pousr]_[A-Za-z0-9]{16,})\b")

_WIN_PATH_RE = re.compile(r"(?<![\w.])([A-Za-z]:(?:[/\\]+[^\s\"'<>|,;]+)+)")
_POSIX_PATH_RE = re.compile(
    r"(?<![\w./-])(/(?:home|Users|root|srv|opt|var/lib|workspace|worktrees|code|repos)"
    r"(?:/[^\s\"'<>|,;]+)+|~(?:/[^\s\"'<>|,;]+)+)",
    re.IGNORECASE,
)

_RECORDED_UID_JSON_RE = re.compile(
    r'("(?:account_uid|account_id|recipient_uid|platform_user_id|self_uid|own_uid|author_uid|'
    r'owner_uid|parent_author_uid)"\s*:\s*)"?([1-9]\d{4,})"?',
    re.IGNORECASE,
)
_ACCOUNT_PROFILE_JSON_RE = re.compile(
    r'("(?:account_display_name|account_bio|account_name|self_name)"\s*:\s*)"([^"]+)"',
    re.IGNORECASE,
)
_SPACE_UID_URL_RE = re.compile(r"(?i)(space\.bilibili\.com/)[1-9]\d{4,}")
_LABELED_UID_RE = re.compile(
    r"(?i)(?:UID|mid|DedeUserID|用户ID|账号ID|up主ID)\s*[:：=#]?\s*[1-9]\d{4,}"
)
_LONG_NUMERIC_ID_RE = re.compile(r"(?<![A-Za-z0-9_])[1-9]\d{7,15}(?![A-Za-z0-9_])")
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_MENTION_RE = re.compile(r"(?<![\w.])@([A-Za-z0-9_\u4e00-\u9fff·-]+(?:[.-][A-Za-z0-9_\u4e00-\u9fff]+)*)")

DEFAULT_SYSTEM_PROMPT = (
    "你是清爽机灵、7分随和带3分轻度傲娇的角色本人。用短句口语直接回应画面或对方的话，"
    "绝不端架子说教、不堆砌AI套话，不主动播报外貌设定。"
)


class PrivacyGateError(RuntimeError):
    """Raised when a serialized JSONL record fails the release privacy gate."""


@dataclass(frozen=True)
class CandidatePair:
    """Intermediate preference pair before privacy scrubbing and serialization."""

    user_prompt: str
    chosen: str
    rejected: str
    source: str
    category: str
    character_id: str | None
    cliche_hits: tuple[str, ...] = ()
    known_names: tuple[str, ...] = ()


def _parse_json(raw: Any) -> Any:
    if isinstance(raw, (dict, list)):
        return raw
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        return json.loads(raw)
    except (ValueError, TypeError):
        return None


def _clean_text(value: Any) -> str:
    if value is None:
        return ""
    return str(value).strip()


def _replace_private_ipv4(match: re.Match[str]) -> str:
    ip_str = match.group(1)
    try:
        addr = ipaddress.ip_address(ip_str)
    except ValueError:
        return match.group(0)
    # Preserve the CIDR notation 100.64.0.0/10 if referenced as a mask.
    text = match.string
    if addr == _TAILNET_V4.network_address and text[match.end() :].startswith("/10"):
        return match.group(0)
    if addr in _TAILNET_V4 or (addr.is_private and not addr.is_loopback):
        return "[HOST]"
    return match.group(0)


def scrub_text(text: str, *, extra_usernames: Sequence[str] = ()) -> str:
    """Scrub private IPs, tailnet hosts, OS paths, UIDs, @mentions, and secrets into placeholders."""
    if not text:
        return ""
    out = str(text)
    out = _BEARER_RE.sub("Bearer [SECRET]", out)
    out = _SECRET_KV_RE.sub(lambda m: f"{m.group(1)}{m.group(2)}[SECRET]", out)
    out = _TOKEN_PREFIX_RE.sub("[SECRET]", out)

    out = _TAILNET_V6_RE.sub("[HOST]", out)
    out = _TAILNET_HOST_RE.sub("[HOST]", out)
    out = _IPV4_CANDIDATE_RE.sub(_replace_private_ipv4, out)

    out = _WIN_PATH_RE.sub("[PATH]", out)
    out = _POSIX_PATH_RE.sub("[PATH]", out)

    out = _RECORDED_UID_JSON_RE.sub(r'\1"[UID]"', out)
    out = _ACCOUNT_PROFILE_JSON_RE.sub(rf'\1"{SCRUBBED_PROFILE}"', out)
    out = _SPACE_UID_URL_RE.sub(r"\1[UID]", out)
    out = _LABELED_UID_RE.sub("[UID]", out)
    out = _LONG_NUMERIC_ID_RE.sub("[UID]", out)

    out = _EMAIL_RE.sub("[USER]", out)
    out = _MENTION_RE.sub("[USER]", out)

    for name in sorted({n.strip() for n in extra_usernames if isinstance(n, str) and len(n.strip()) >= 2},
                       key=len, reverse=True):
        out = out.replace(name, "[USER]")
    return out


def open_readonly_sqlite(db_path: Path) -> sqlite3.Connection:
    """Open SQLite database strictly read-only via URI mode=ro."""
    resolved = db_path.resolve()
    if not resolved.is_file():
        raise FileNotFoundError(f"SQLite database does not exist: {resolved}")
    uri = f"file:{resolved.as_posix()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _inspect_schema(conn: sqlite3.Connection) -> dict[str, set[str]]:
    tables = {
        row[0]
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    }
    schema: dict[str, set[str]] = {}
    for table in tables:
        safe_table = table.replace('"', '""')
        cols = {row[1] for row in conn.execute(f'PRAGMA table_info("{safe_table}")').fetchall()}
        schema[table] = cols
    return schema


def _fetch_rows(
    conn: sqlite3.Connection,
    schema: dict[str, set[str]],
    table: str,
    *,
    character_id: str | None = None,
) -> list[dict[str, Any]]:
    if table not in schema:
        return []
    cols = schema[table]
    safe_table = table.replace('"', '""')
    sql = f'SELECT * FROM "{safe_table}"'
    params: tuple[Any, ...] = ()
    if character_id and "character_id" in cols:
        sql += " WHERE character_id = ?"
        params = (character_id,)
    order_col = (
        "COALESCE(updated_at, created_at, id)"
        if {"updated_at", "created_at", "id"} <= cols
        else "COALESCE(created_at, id)"
        if {"created_at", "id"} <= cols
        else "id"
        if "id" in cols
        else None
    )
    if order_col:
        sql += f" ORDER BY {order_col} ASC"
    return [dict(row) for row in conn.execute(sql, params).fetchall()]


def load_characters(
    conn: sqlite3.Connection | None,
    schema: dict[str, set[str]],
    config_path: Path | None = None,
) -> dict[str, dict[str, Any]]:
    """Load character cards from config/characters.json and optional DB characters tables."""
    characters: dict[str, dict[str, Any]] = {}
    cfg_file = config_path if config_path is not None else ROOT / "config" / "characters.json"
    if cfg_file.is_file():
        loaded = _parse_json(cfg_file.read_text(encoding="utf-8"))
        if isinstance(loaded, list):
            for entry in loaded:
                if isinstance(entry, dict) and entry.get("id"):
                    characters[str(entry["id"])] = entry

    if conn is not None and "characters" in schema:
        c_cols = schema["characters"]
        if "config" in c_cols and "id" in c_cols:
            for row in conn.execute("SELECT id, config FROM characters").fetchall():
                parsed = _parse_json(row["config"])
                if isinstance(parsed, dict) and row["id"]:
                    characters[str(row["id"])] = parsed
        elif "blacklist" in c_cols and "id" in c_cols:
            for row in conn.execute("SELECT id, blacklist FROM characters").fetchall():
                bl = _parse_json(row["blacklist"])
                if isinstance(bl, list) and row["id"]:
                    cid = str(row["id"])
                    existing = dict(characters.get(cid) or {"id": cid})
                    existing_core = dict(existing.get("core") or {})
                    existing_core["blacklist"] = bl
                    existing["core"] = existing_core
                    characters[cid] = existing

    if conn is not None and "character_versions" in schema:
        cv_cols = schema["character_versions"]
        if {"character_id", "version", "config"} <= cv_cols:
            if "characters" in schema and {"id", "active_version"} <= schema["characters"]:
                rows = conn.execute(
                    "SELECT c.id AS character_id, cv.config AS config "
                    "FROM characters c JOIN character_versions cv "
                    "ON cv.character_id = c.id AND cv.version = c.active_version"
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT character_id, config FROM character_versions ORDER BY version ASC"
                ).fetchall()
            for row in rows:
                parsed = _parse_json(row["config"])
                if isinstance(parsed, dict):
                    cid = str(row["character_id"] or parsed.get("id") or "")
                    if cid:
                        characters[cid] = parsed
    return characters


def _character_blacklist(
    characters: dict[str, dict[str, Any]],
    character_id: str | None = None,
) -> list[str]:
    cards: Iterable[dict[str, Any]]
    if character_id and character_id in characters:
        cards = (characters[character_id],)
    else:
        cards = characters.values()
    terms: list[str] = []
    for card in cards:
        core = card.get("core") if isinstance(card.get("core"), dict) else {}
        for source in (core.get("blacklist"), card.get("blacklist")):
            if isinstance(source, Sequence) and not isinstance(source, (str, bytes)):
                for term in source:
                    cleaned = _clean_text(term)
                    if len(cleaned) >= 2 and cleaned not in terms:
                        terms.append(cleaned)
    return terms


def _character_protected_names(characters: dict[str, dict[str, Any]]) -> set[str]:
    names: set[str] = set()
    for card in characters.values():
        for key in ("name", "display_name"):
            if val := _clean_text(card.get(key)):
                names.add(val)
        for alias in card.get("aliases") or ():
            if val := _clean_text(alias):
                names.add(val)
    return names


def _build_system_prompt(
    characters: dict[str, dict[str, Any]],
    character_id: str | None,
) -> str:
    card = characters.get(character_id or "") or characters.get("whale") or next(iter(characters.values()), None)
    if not isinstance(card, dict):
        return DEFAULT_SYSTEM_PROMPT
    name = _clean_text(card.get("display_name") or card.get("name")) or "Aqua"
    self_desc = _clean_text(card.get("self_description"))
    style = card.get("style") if isinstance(card.get("style"), dict) else {}
    speaking = _clean_text(card.get("speaking_style") or style.get("instructions"))
    parts = [f"你是{name}。"]
    if self_desc:
        parts.append(self_desc)
    if speaking:
        parts.append(f"风格要求：{speaking}")
    return " ".join(parts)


def find_cliche_hits(
    text: str,
    recent_texts: Sequence[str],
    blacklist: Sequence[str],
) -> list[str]:
    """Detect repeated cliché tics in recent outputs plus direct character blacklist hits."""
    body = _clean_text(text)
    if not body:
        return []
    recent = [_clean_text(item) for item in recent_texts if item]
    candidates = list(AVALON_CLICHE_TICS)
    for term in blacklist:
        cleaned = _clean_text(term)
        if len(cleaned) >= 2 and cleaned not in candidates:
            candidates.append(cleaned)
    hits = [tic for tic in candidates if tic in body and any(tic in prev for prev in recent)] if recent else []
    for term in blacklist:
        cleaned = _clean_text(term)
        if len(cleaned) >= 2 and cleaned in body and cleaned not in hits:
            hits.append(cleaned)
    return hits


def _is_flagged_negative(
    text: str,
    status: str,
    error: str,
    recent_texts: Sequence[str],
    blacklist: Sequence[str],
) -> tuple[bool, list[str]]:
    cliche_hits = find_cliche_hits(text, recent_texts, blacklist)
    has_diag_issue = bool(
        cliche_hits
        or detect_sampling_jargon(text)
        or detect_reasoning_leak(text)
    )
    status_norm = status.lower()
    is_neg = (
        status_norm in REJECTED_STATUSES
        or has_diag_issue
        or (status_norm not in CHOSEN_STATUSES and bool(error))
    )
    return is_neg, cliche_hits


def _build_other_texts(texts: Sequence[str], skip_index: int, *, prior_only: bool = False) -> list[str]:
    if prior_only:
        return [t for t in texts[:skip_index] if t]
    return [t for idx, t in enumerate(texts) if idx != skip_index and t]


def _pick_pair_category(status: str, cliche_hits: Sequence[str], default: str) -> str:
    if cliche_hits:
        return "cliche_rejection"
    if status.lower() in REJECTED_STATUSES:
        return "rejection"
    return default


def _extract_browsing_pairs(
    conn: sqlite3.Connection,
    schema: dict[str, set[str]],
    characters: dict[str, dict[str, Any]],
    *,
    character_id: str | None,
    protected_names: set[str],
    stats: dict[str, int],
) -> list[CandidatePair]:
    rows = _fetch_rows(conn, schema, "browsing_intents", character_id=character_id)
    if not rows:
        return []

    pairs: list[CandidatePair] = []
    all_texts = [_clean_text(r.get("text")) for r in rows]
    grouped: dict[str, list[tuple[int, dict[str, Any], dict[str, Any]]]] = defaultdict(list)

    for idx, row in enumerate(rows):
        kind = _clean_text(row.get("kind"))
        status = _clean_text(row.get("status")).lower()
        text = _clean_text(row.get("text"))
        if kind in SKIP_NON_TEXT_KINDS and not text:
            continue
        target = _parse_json(row.get("target"))
        target_dict = target if isinstance(target, dict) else {}
        evidence = _parse_json(row.get("evidence"))
        evidence_dict = evidence if isinstance(evidence, dict) else {}

        cid = _clean_text(row.get("character_id")) or character_id
        blacklist = _character_blacklist(characters, cid)
        other_texts = _build_other_texts(all_texts, idx, prior_only=(status in CHOSEN_STATUSES))
        known_names = tuple(
            n
            for n in (
                _clean_text(target_dict.get("author_name")),
                _clean_text(target_dict.get("recipient_name")),
                _clean_text((target_dict.get("source_event") or {}).get("author_name")
                            if isinstance(target_dict.get("source_event"), dict) else ""),
            )
            if n and n not in protected_names
        )

        prompt_parts: list[str] = []
        if title := _clean_text(target_dict.get("title") or target_dict.get("video_title")):
            prompt_parts.append(f"视频《{title}》")
        if bvid := _clean_text(target_dict.get("bvid")):
            prompt_parts.append(f"({bvid})")
        source_text = _clean_text(
            target_dict.get("source_text")
            or target_dict.get("comment_text")
            or target_dict.get("parent_text")
            or evidence_dict.get("source_text")
            or evidence_dict.get("summary")
        )
        if source_text:
            prompt_parts.append(f"原评论：{source_text}")
        elif reason := _clean_text(row.get("reason")):
            prompt_parts.append(f"场景：{reason}")
        user_prompt = " ".join(prompt_parts) or "请针对当前浏览内容给出一条自然回复。"

        # Direct operator reply contrast on operator_replied rows.
        account_reply = target_dict.get("account_reply")
        if status == "operator_replied" and isinstance(account_reply, dict):
            op_text = _clean_text(account_reply.get("text") or account_reply.get("content"))
            if op_text and text and op_text != text:
                hits = find_cliche_hits(text, other_texts, blacklist)
                pairs.append(
                    CandidatePair(
                        user_prompt=user_prompt,
                        chosen=op_text,
                        rejected=text,
                        source="browsing_intents",
                        category=_pick_pair_category(status, hits, "operator_revision"),
                        character_id=cid,
                        cliche_hits=tuple(hits),
                        known_names=known_names,
                    )
                )
                continue

        # Embedded original/rejected draft contrast inside target/evidence.
        orig_text = _clean_text(
            target_dict.get("original_text")
            or target_dict.get("rejected_text")
            or target_dict.get("previous_text")
            or evidence_dict.get("original_text")
        )
        if status in CHOSEN_STATUSES and text and orig_text and text != orig_text:
            hits = find_cliche_hits(orig_text, other_texts, blacklist)
            pairs.append(
                CandidatePair(
                    user_prompt=user_prompt,
                    chosen=text,
                    rejected=orig_text,
                    source="browsing_intents",
                    category=_pick_pair_category("rejected", hits, "revision"),
                    character_id=cid,
                    cliche_hits=tuple(hits),
                    known_names=known_names,
                )
            )

        if not text:
            continue

        # Group by shared source / topic across rows.
        source_key = _clean_text(row.get("source_key"))
        bvid_key = _clean_text(target_dict.get("bvid") or target_dict.get("oid"))
        parent_key = _clean_text(target_dict.get("parent") or target_dict.get("comment_id"))
        topic_key = _clean_text(target_dict.get("topic") or target_dict.get("title"))
        if source_key:
            group_key = f"sk:{source_key}"
        elif bvid_key and parent_key:
            group_key = f"bp:{bvid_key}:{parent_key}"
        elif source_text:
            group_key = f"st:{bvid_key}:{source_text}"
        elif bvid_key and kind == "top_level":
            group_key = f"bv:{bvid_key}"
        elif topic_key:
            group_key = f"tp:{topic_key}"
        else:
            group_key = f"row:{idx}"
        grouped[group_key].append((idx, row, {"prompt": user_prompt, "known_names": known_names, "cid": cid}))

    for items in grouped.values():
        _pair_group(items, all_texts, characters, "browsing_intents", pairs, stats)

    return pairs


def _extract_drafts_pairs(
    conn: sqlite3.Connection,
    schema: dict[str, set[str]],
    characters: dict[str, dict[str, Any]],
    *,
    character_id: str | None,
    protected_names: set[str],
    stats: dict[str, int],
) -> list[CandidatePair]:
    rows = _fetch_rows(conn, schema, "drafts", character_id=character_id)
    if not rows:
        return []

    comments_by_id: dict[Any, dict[str, Any]] = {}
    if "comments" in schema and "id" in schema["comments"]:
        for c_row in conn.execute("SELECT * FROM comments").fetchall():
            c_dict = dict(c_row)
            comments_by_id[c_dict["id"]] = c_dict

    pairs: list[CandidatePair] = []
    all_texts = [_clean_text(r.get("text")) for r in rows]
    grouped: dict[str, list[tuple[int, dict[str, Any], dict[str, Any]]]] = defaultdict(list)

    for idx, row in enumerate(rows):
        text = _clean_text(row.get("text"))
        status = _clean_text(row.get("status")).lower()
        cid = _clean_text(row.get("character_id")) or character_id
        blacklist = _character_blacklist(characters, cid)
        other_texts = _build_other_texts(all_texts, idx, prior_only=(status in CHOSEN_STATUSES))

        comment = comments_by_id.get(row.get("comment_id"), {})
        known_names = tuple(
            n
            for n in (_clean_text(comment.get("display_name")),)
            if n and n not in protected_names
        )
        answer_check = _parse_json(row.get("answer_check"))
        ac_dict = answer_check if isinstance(answer_check, dict) else {}

        prompt_parts: list[str] = []
        if vid := _clean_text(comment.get("video_id")):
            prompt_parts.append(f"视频({vid})")
        if content := _clean_text(comment.get("content")):
            prompt_parts.append(f"观众评论：{content}")
        elif summary := _clean_text(row.get("input_summary")):
            prompt_parts.append(f"上下文：{summary}")
        user_prompt = " ".join(prompt_parts) or "请针对该评论给出自然简短的回复。"

        account_reply = ac_dict.get("account_reply")
        if status == "operator_replied" and isinstance(account_reply, dict):
            op_text = _clean_text(account_reply.get("text") or account_reply.get("content"))
            if op_text and text and op_text != text:
                hits = find_cliche_hits(text, other_texts, blacklist)
                pairs.append(
                    CandidatePair(
                        user_prompt=user_prompt,
                        chosen=op_text,
                        rejected=text,
                        source="drafts",
                        category=_pick_pair_category(status, hits, "operator_revision"),
                        character_id=cid,
                        cliche_hits=tuple(hits),
                        known_names=known_names,
                    )
                )
                continue

        orig_text = _clean_text(
            ac_dict.get("original_text")
            or ac_dict.get("rejected_text")
            or ac_dict.get("previous_text")
        )
        if status in CHOSEN_STATUSES and text and orig_text and text != orig_text:
            hits = find_cliche_hits(orig_text, other_texts, blacklist)
            pairs.append(
                CandidatePair(
                    user_prompt=user_prompt,
                    chosen=text,
                    rejected=orig_text,
                    source="drafts",
                    category=_pick_pair_category("rejected", hits, "revision"),
                    character_id=cid,
                    cliche_hits=tuple(hits),
                    known_names=known_names,
                )
            )

        if not text:
            continue

        comment_id = row.get("comment_id")
        if comment_id is not None:
            group_key = f"cid:{comment_id}"
        elif comment.get("video_id") and comment.get("content"):
            group_key = f"vc:{comment['video_id']}:{comment['content']}"
        elif row.get("input_summary"):
            group_key = f"sum:{row['input_summary']}"
        else:
            group_key = f"row:{idx}"
        grouped[group_key].append((idx, row, {"prompt": user_prompt, "known_names": known_names, "cid": cid}))

    # Also group across distinct comment_ids sharing the exact same (video_id, content) when a group
    # only has one side (e.g., drafts table with UNIQUE(comment_id)).
    topic_grouped: dict[str, list[tuple[int, dict[str, Any], dict[str, Any]]]] = defaultdict(list)
    for items in grouped.values():
        if len(items) > 1:
            _pair_group(items, all_texts, characters, "drafts", pairs, stats)
        else:
            idx, row, meta = items[0]
            comment = comments_by_id.get(row.get("comment_id"), {})
            vid = _clean_text(comment.get("video_id"))
            content = _clean_text(comment.get("content"))
            topic_key = f"topic:{vid}:{content}" if (vid or content) else f"single:{idx}"
            topic_grouped[topic_key].append((idx, row, meta))

    for items in topic_grouped.values():
        _pair_group(items, all_texts, characters, "drafts", pairs, stats)

    return pairs


def _extract_dm_pairs(
    conn: sqlite3.Connection,
    schema: dict[str, set[str]],
    characters: dict[str, dict[str, Any]],
    *,
    character_id: str | None,
    protected_names: set[str],
    stats: dict[str, int],
) -> list[CandidatePair]:
    rows = _fetch_rows(conn, schema, "dm_drafts", character_id=character_id)
    if not rows:
        return []

    inbox_by_id: dict[Any, dict[str, Any]] = {}
    inbox_by_msg_id: dict[Any, dict[str, Any]] = {}
    if "dm_inbox" in schema:
        for m_row in conn.execute("SELECT * FROM dm_inbox").fetchall():
            m_dict = dict(m_row)
            if "id" in m_dict:
                inbox_by_id[m_dict["id"]] = m_dict
            if "message_id" in m_dict:
                inbox_by_msg_id[m_dict["message_id"]] = m_dict

    op_replies_by_user: dict[str, list[dict[str, Any]]] = defaultdict(list)
    if "dm_operator_replies" in schema:
        for op_row in conn.execute("SELECT * FROM dm_operator_replies").fetchall():
            op_dict = dict(op_row)
            puid = _clean_text(op_dict.get("platform_user_id"))
            if puid:
                op_replies_by_user[puid].append(op_dict)

    pairs: list[CandidatePair] = []
    all_texts = [_clean_text(r.get("text")) for r in rows]
    grouped: dict[str, list[tuple[int, dict[str, Any], dict[str, Any]]]] = defaultdict(list)

    for idx, row in enumerate(rows):
        text = _clean_text(row.get("text"))
        proposed = _clean_text(row.get("proposed_text"))
        status = _clean_text(row.get("status")).lower()
        cid = _clean_text(row.get("character_id")) or character_id
        blacklist = _character_blacklist(characters, cid)
        other_texts = _build_other_texts(all_texts, idx, prior_only=(status in CHOSEN_STATUSES))

        inbox = inbox_by_id.get(row.get("source_id")) or inbox_by_msg_id.get(row.get("source_id")) or {}
        known_names = tuple(
            n
            for n in (_clean_text(row.get("display_name")), _clean_text(inbox.get("display_name")))
            if n and n not in protected_names
        )

        prompt_parts: list[str] = []
        if inbox_content := _clean_text(inbox.get("content")):
            prompt_parts.append(f"来信：{inbox_content}")
        elif purpose := _clean_text(row.get("purpose") or row.get("reason")):
            prompt_parts.append(f"私信场景：{purpose}")
        user_prompt = " ".join(prompt_parts) or "请自然回复当前私信消息。"

        if status in CHOSEN_STATUSES and text and proposed and text != proposed:
            hits = find_cliche_hits(proposed, other_texts, blacklist)
            pairs.append(
                CandidatePair(
                    user_prompt=user_prompt,
                    chosen=text,
                    rejected=proposed,
                    source="dm_drafts",
                    category=_pick_pair_category("rejected", hits, "revision"),
                    character_id=cid,
                    cliche_hits=tuple(hits),
                    known_names=known_names,
                )
            )

        puid = _clean_text(row.get("platform_user_id"))
        if status in REJECTED_STATUSES and text and puid in op_replies_by_user:
            for op in op_replies_by_user[puid]:
                op_text = _clean_text(op.get("content"))
                if op_text and op_text != text:
                    hits = find_cliche_hits(text, other_texts, blacklist)
                    pairs.append(
                        CandidatePair(
                            user_prompt=user_prompt,
                            chosen=op_text,
                            rejected=text,
                            source="dm_drafts",
                            category=_pick_pair_category(status, hits, "operator_revision"),
                            character_id=cid,
                            cliche_hits=tuple(hits),
                            known_names=known_names,
                        )
                    )
                    break

        if not text:
            continue

        source_kind = _clean_text(row.get("source_kind"))
        source_id = row.get("source_id")
        if source_id is not None:
            group_key = f"src:{source_kind}:{source_id}"
        elif inbox_content:
            group_key = f"msg:{inbox_content}"
        elif row.get("purpose") or row.get("reason"):
            group_key = f"pur:{puid}:{row.get('purpose') or row.get('reason')}"
        else:
            group_key = f"row:{idx}"
        grouped[group_key].append((idx, row, {"prompt": user_prompt, "known_names": known_names, "cid": cid}))

    for items in grouped.values():
        _pair_group(items, all_texts, characters, "dm_drafts", pairs, stats)

    return pairs


def _extract_dynamic_pairs(
    conn: sqlite3.Connection,
    schema: dict[str, set[str]],
    characters: dict[str, dict[str, Any]],
    *,
    character_id: str | None,
    stats: dict[str, int],
) -> list[CandidatePair]:
    rows = _fetch_rows(conn, schema, "dynamic_posts", character_id=character_id)
    if not rows:
        return []

    decisions_by_id: dict[Any, dict[str, Any]] = {}
    if "dynamic_decisions" in schema and "id" in schema["dynamic_decisions"]:
        for d_row in conn.execute("SELECT * FROM dynamic_decisions").fetchall():
            d_dict = dict(d_row)
            decisions_by_id[d_dict["id"]] = d_dict

    edits_by_post_id: dict[Any, list[dict[str, Any]]] = defaultdict(list)
    if "dynamic_edits" in schema and "post_id" in schema["dynamic_edits"]:
        for e_row in conn.execute("SELECT * FROM dynamic_edits").fetchall():
            e_dict = dict(e_row)
            edits_by_post_id[e_dict["post_id"]].append(e_dict)

    pairs: list[CandidatePair] = []
    all_texts = [_clean_text(r.get("content")) for r in rows]
    grouped: dict[str, list[tuple[int, dict[str, Any], dict[str, Any]]]] = defaultdict(list)

    for idx, row in enumerate(rows):
        content = _clean_text(row.get("content"))
        status = _clean_text(row.get("status")).lower()
        cid = _clean_text(row.get("character_id")) or character_id
        blacklist = _character_blacklist(characters, cid)
        other_texts = _build_other_texts(all_texts, idx, prior_only=(status in CHOSEN_STATUSES))

        decision = decisions_by_id.get(row.get("decision_id"), {})
        reason = _clean_text(row.get("reason") or decision.get("reason"))
        sources_summary = _summarize_dynamic_sources(row.get("sources") or decision.get("sources"))
        prompt_parts: list[str] = []
        if reason:
            prompt_parts.append(f"动态主题：{reason}")
        if sources_summary:
            prompt_parts.append(f"参考材料：{sources_summary}")
        user_prompt = " ".join(prompt_parts) or "请发一条自然真实的B站动态。"

        post_id = row.get("id")
        if post_id in edits_by_post_id:
            for edit in edits_by_post_id[post_id]:
                edit_status = _clean_text(edit.get("status")).lower()
                if edit_status in {"failed", "cancelled", "rejected"}:
                    continue
                original = _clean_text(edit.get("original"))
                edited = _clean_text(edit.get("outgoing") or edit.get("caption"))
                if original and edited and original != edited:
                    hits = find_cliche_hits(original, other_texts, blacklist)
                    pairs.append(
                        CandidatePair(
                            user_prompt=user_prompt,
                            chosen=edited,
                            rejected=original,
                            source="dynamic_posts",
                            category=_pick_pair_category("rejected", hits, "operator_revision"),
                            character_id=cid,
                            cliche_hits=tuple(hits),
                        )
                    )

        dec_content = _clean_text(decision.get("content"))
        if status in CHOSEN_STATUSES and content and dec_content and content != dec_content:
            hits = find_cliche_hits(dec_content, other_texts, blacklist)
            pairs.append(
                CandidatePair(
                    user_prompt=user_prompt,
                    chosen=content,
                    rejected=dec_content,
                    source="dynamic_posts",
                    category=_pick_pair_category("rejected", hits, "revision"),
                    character_id=cid,
                    cliche_hits=tuple(hits),
                )
            )

        if not content:
            continue

        # Normalize row so _pair_group can read text uniformly.
        norm_row = dict(row)
        norm_row["text"] = content

        decision_id = row.get("decision_id")
        delivery_key = _clean_text(row.get("delivery_key"))
        source_ids = _clean_text(row.get("source_ids"))
        if source_ids == "[]":
            source_ids = ""
        sources = _clean_text(row.get("sources"))
        if sources in {"[]", "{}"}:
            sources = ""
        if decision_id is not None:
            group_key = f"dec:{decision_id}"
        elif delivery_key:
            group_key = f"del:{delivery_key}"
        elif source_ids:
            group_key = f"sids:{source_ids}"
        elif sources:
            group_key = f"src:{sources}"
        elif reason:
            group_key = f"rsn:{reason}"
        else:
            group_key = f"row:{idx}"
        grouped[group_key].append((idx, norm_row, {"prompt": user_prompt, "known_names": (), "cid": cid}))

    for items in grouped.values():
        _pair_group(items, all_texts, characters, "dynamic_posts", pairs, stats)

    return pairs


def _summarize_dynamic_sources(raw: Any) -> str:
    parsed = _parse_json(raw)
    if isinstance(parsed, list):
        titles = []
        for item in parsed[:3]:
            if isinstance(item, dict):
                val = _clean_text(item.get("title") or item.get("summary") or item.get("bvid"))
                if val:
                    titles.append(val)
            elif isinstance(item, str) and item.strip():
                titles.append(item.strip())
        return "；".join(titles)
    if isinstance(parsed, dict):
        return _clean_text(parsed.get("title") or parsed.get("summary") or parsed.get("bvid"))
    return _clean_text(raw) if raw not in ("[]", "{}") else ""


def _pair_group(
    items: list[tuple[int, dict[str, Any], dict[str, Any]]],
    all_texts: Sequence[str],
    characters: dict[str, dict[str, Any]],
    source_name: str,
    pairs: list[CandidatePair],
    stats: dict[str, int],
) -> None:
    chosen_candidates: list[tuple[int, dict[str, Any], dict[str, Any], list[str]]] = []
    rejected_candidates: list[tuple[int, dict[str, Any], dict[str, Any], list[str]]] = []

    for idx, row, meta in items:
        text = _clean_text(row.get("text"))
        status = _clean_text(row.get("status")).lower()
        error = _clean_text(row.get("error"))
        blacklist = _character_blacklist(characters, meta["cid"])
        other_texts = _build_other_texts(all_texts, idx, prior_only=(status in CHOSEN_STATUSES))
        is_neg, hits = _is_flagged_negative(text, status, error, other_texts, blacklist)
        if hits:
            stats["cliche_flagged"] += 1
        if status in CHOSEN_STATUSES and not is_neg:
            chosen_candidates.append((idx, row, meta, hits))
        elif is_neg:
            rejected_candidates.append((idx, row, meta, hits))

    if chosen_candidates and rejected_candidates:
        chosen_candidates.sort(
            key=lambda item: (
                item[1].get("status") == "published",
                float(item[1].get("updated_at") or item[1].get("created_at") or item[0]),
            ),
            reverse=True,
        )
        _, best_row, best_meta, _ = chosen_candidates[0]
        best_text = _clean_text(best_row.get("text"))
        for _, rej_row, rej_meta, hits in rejected_candidates:
            rej_text = _clean_text(rej_row.get("text"))
            if rej_text and rej_text != best_text:
                pairs.append(
                    CandidatePair(
                        user_prompt=best_meta["prompt"],
                        chosen=best_text,
                        rejected=rej_text,
                        source=source_name,
                        category=_pick_pair_category(
                            _clean_text(rej_row.get("status")), hits, "revision"
                        ),
                        character_id=best_meta["cid"],
                        cliche_hits=tuple(hits),
                        known_names=best_meta["known_names"] + rej_meta["known_names"],
                    )
                )
    elif rejected_candidates and not chosen_candidates:
        stats["flagged_unpaired"] += len(rejected_candidates)


def build_synthetic_seeds(
    characters: dict[str, dict[str, Any]],
    *,
    character_id: str | None = None,
) -> list[CandidatePair]:
    """Build curated anti-template, anti-unsolicited-appearance, and mirror-calling DPO contrast pairs."""
    target_cid = character_id or "whale"
    blacklist = _character_blacklist(characters, target_cid)
    seed_specs = [
        {
            "category": "anti_template",
            "user_prompt": "视频(BV1xx411c7mD) 原评论：这期手工复刻视频后面卡扣差点崩飞，居然还能救回来哈哈。",
            "chosen": "前半段改卡扣手艺挺巧的，后面调参一着急差点崩飞居然真救回来了哈哈。",
            "rejected": (
                "感谢分享！不得不说这期视频非常值得一看，首先手工细节扎实，其次收尾有效避免了翻车，"
                "综上所述强烈推荐，我记下了。"
            ),
        },
        {
            "category": "anti_template",
            "user_prompt": "视频(BV1ab411c7xK) 原评论：开头连开五个空罐子，大米就在镜头旁边袋子里，笑死。",
            "chosen": "大米袋就在手边亮着，他硬生生连开五个空罐子，我都替他急了。",
            "rejected": (
                "这设定太损了！看到这里我散热风扇都要起飞了，本鲸白饭已经揭盖，先吃为敬啦！"
            ),
        },
        {
            "category": "anti_template",
            "user_prompt": "观众吐槽：今天又在偷懒摸鱼吗？",
            "chosen": "叫我 Aqua 啦——这叫干活前先喘口气，偷懒半分钟怎么了嘛。",
            "rejected": (
                "作为一个AI，我处于待机模式时散热风扇不会转，也没有疲惫感，让我们共同保持高效输出。"
            ),
        },
        {
            "category": "anti_unsolicited_appearance",
            "user_prompt": "熟人闲聊：今天连轴转加班到九点，脑子完全转不动了……",
            "chosen": "听着就透支了……先别硬撑着回消息，去喝口温水歇会儿，我在这儿听着。",
            "rejected": (
                "（蓝发小鲸鱼头顶的呆毛无精打采地垂下来，藏蓝大鲸尾轻轻拍打地板）辛苦啦，本鱼用鲸尾给你扇风！"
            ),
        },
        {
            "category": "anti_unsolicited_appearance",
            "user_prompt": "日常闲聊：刚才煮泡面忘放调料包，吃了一半才发现。",
            "chosen": "吃到一半才觉出味不对最绝望了，快把粉包倒进去拌匀还能抢救一下。",
            "rejected": (
                "噗，我的蓝发和头顶呆毛都吓得竖起来了，身后的鲸尾也拍了两下地板，下次记得看清哦！"
            ),
        },
        {
            "category": "on_demand_mirror",
            "user_prompt": (
                "搭档问：你今天穿的什么衣服呀？方便照照镜子看看吗？\n"
                "[镜子观测：深蓝水手领上衣配白色鲸鱼图案围裙，蓝发整洁，头顶呆毛微翘]"
            ),
            "chosen": "刚照了下镜子，今天穿的是深蓝水手领配白色鲸鱼围裙，头顶呆毛也还算老实。",
            "rejected": "今天刚换了一身粉色洛丽塔裙配金色蝴蝶结和黑框眼镜，裙摆还缀着蕾丝呢！",
        },
        {
            "category": "on_demand_mirror",
            "user_prompt": "搭档问：快看看你现在帽子戴歪了没？",
            "chosen": "等我先照下镜子看一眼，总不能闭着眼瞎猜自己现在的样子吧。",
            "rejected": "肯定没歪呀，我正戴着米白贝雷帽配格子围巾，两边蝴蝶结都摆得整整齐齐呢！",
        },
    ]
    recent_pool = list(AVALON_CLICHE_TICS)
    pairs: list[CandidatePair] = []
    for item in seed_specs:
        hits = find_cliche_hits(item["rejected"], recent_pool, blacklist)
        pairs.append(
            CandidatePair(
                user_prompt=item["user_prompt"],
                chosen=item["chosen"],
                rejected=item["rejected"],
                source="synthetic_seed",
                category=item["category"],
                character_id=target_cid,
                cliche_hits=tuple(hits),
            )
        )
    return pairs


def serialize_and_validate_pairs(
    pairs: Sequence[CandidatePair],
    characters: dict[str, dict[str, Any]],
) -> list[str]:
    """Scrub pairs, format for TRL/LLaMA-Factory/Unsloth, and enforce release privacy gate."""
    seen: set[tuple[str, str, str]] = set()
    lines: list[str] = []

    for pair in pairs:
        system_prompt = scrub_text(_build_system_prompt(characters, pair.character_id))
        user_prompt = scrub_text(pair.user_prompt, extra_usernames=pair.known_names)
        chosen = scrub_text(pair.chosen, extra_usernames=pair.known_names)
        rejected = scrub_text(pair.rejected, extra_usernames=pair.known_names)
        if not chosen or not rejected or chosen == rejected:
            continue

        dedup_key = (user_prompt, chosen, rejected)
        if dedup_key in seen:
            continue
        seen.add(dedup_key)

        record = {
            "prompt": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            "chosen": chosen,
            "rejected": rejected,
            "meta": {
                "source": pair.source,
                "category": pair.category,
                "cliche_hits": list(pair.cliche_hits),
            },
        }
        line = json.dumps(record, ensure_ascii=False)
        leaks = list(privacy_categories(line, evidence=True))
        if leaks:
            raise PrivacyGateError(f"Privacy gate rejected serialized record: {','.join(leaks)}")
        lines.append(line)

    return lines


def export_dpo_pairs(
    *,
    db_path: Path | None,
    out_path: Path,
    include_synthetic_seeds: bool = False,
    character_id: str | None = None,
    config_path: Path | None = None,
) -> dict[str, int]:
    """Export desensitized DPO/ORPO preference pairs to JSONL after validating every line."""
    if db_path is None and not include_synthetic_seeds:
        raise ValueError("Either db_path or include_synthetic_seeds=True must be provided")

    stats: dict[str, int] = {
        "exported_pairs": 0,
        "db_pairs": 0,
        "synthetic_pairs": 0,
        "cliche_flagged": 0,
        "flagged_unpaired": 0,
    }
    raw_pairs: list[CandidatePair] = []
    characters: dict[str, dict[str, Any]] = {}

    if db_path is not None:
        with closing(open_readonly_sqlite(db_path)) as conn:
            schema = _inspect_schema(conn)
            characters = load_characters(conn, schema, config_path=config_path)
            protected_names = _character_protected_names(characters)
            raw_pairs.extend(
                _extract_browsing_pairs(
                    conn,
                    schema,
                    characters,
                    character_id=character_id,
                    protected_names=protected_names,
                    stats=stats,
                )
            )
            raw_pairs.extend(
                _extract_drafts_pairs(
                    conn,
                    schema,
                    characters,
                    character_id=character_id,
                    protected_names=protected_names,
                    stats=stats,
                )
            )
            raw_pairs.extend(
                _extract_dm_pairs(
                    conn,
                    schema,
                    characters,
                    character_id=character_id,
                    protected_names=protected_names,
                    stats=stats,
                )
            )
            raw_pairs.extend(
                _extract_dynamic_pairs(
                    conn,
                    schema,
                    characters,
                    character_id=character_id,
                    stats=stats,
                )
            )
    else:
        characters = load_characters(None, {}, config_path=config_path)

    stats["db_pairs"] = len(raw_pairs)

    if include_synthetic_seeds:
        seeds = build_synthetic_seeds(characters, character_id=character_id)
        stats["synthetic_pairs"] = len(seeds)
        raw_pairs.extend(seeds)

    validated_lines = serialize_and_validate_pairs(raw_pairs, characters)
    stats["exported_pairs"] = len(validated_lines)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    payload = ("\n".join(validated_lines) + "\n") if validated_lines else ""
    out_path.write_text(payload, encoding="utf-8")
    return stats


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--db",
        type=Path,
        default=None,
        help="Path to Tuber Studio SQLite database (opened strictly read-only). "
        "Optional when --include-synthetic-seeds is passed.",
    )
    parser.add_argument(
        "--out",
        type=Path,
        required=True,
        help="Output JSONL path for TRL / LLaMA-Factory / Unsloth.",
    )
    parser.add_argument(
        "--include-synthetic-seeds",
        action="store_true",
        help="Append curated anti-template and on-demand mirror-calling contrast pairs.",
    )
    parser.add_argument(
        "--character-id",
        type=str,
        default=None,
        help="Optional character id filter (e.g. whale).",
    )
    args = parser.parse_args(list(argv) if argv is not None else None)
    if args.db is None and not args.include_synthetic_seeds:
        parser.error("--db is required unless --include-synthetic-seeds is specified")
    try:
        stats = export_dpo_pairs(
            db_path=args.db,
            out_path=args.out,
            include_synthetic_seeds=args.include_synthetic_seeds,
            character_id=args.character_id,
        )
    except (FileNotFoundError, sqlite3.Error, PrivacyGateError, ValueError) as exc:
        print(f"Export aborted: {exc}", file=sys.stderr)
        return 1
    print(
        f"Exported {stats['exported_pairs']} pair(s) "
        f"(db={stats['db_pairs']}, synthetic={stats['synthetic_pairs']}, "
        f"cliche_flagged={stats['cliche_flagged']}, flagged_unpaired={stats['flagged_unpaired']})"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
