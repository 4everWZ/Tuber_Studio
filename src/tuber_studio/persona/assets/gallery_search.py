"""Bounded FTS5 + lexical retrieval of local meme assets with repeat cooldown."""

from __future__ import annotations

import re
import sqlite3
import time
import unicodedata
from collections.abc import Iterable, Mapping
from itertools import islice
from typing import Any

from ..memory.fts_index import (
    detect_fts5_capabilities,
    tokenize_cjk_chars,
    tokenize_cjk_for_fts,
)
from .meme_dhash import dhash_matches
from .meme_labels import INTERACTION_LABEL_FIELDS

GALLERY_CHOICES = 12
EMOTIONS = {
    "idle": ("平常", "平静"),
    "cheerful": ("开心", "高兴", "快乐"),
    "angry": ("生气", "恼火"),
    "shy": ("害羞", "脸红"),
    "confused": ("困惑", "疑惑"),
    "excited": ("兴奋", "激动"),
}
WORDS = re.compile(r"[a-z0-9]{2,}|[\u3400-\u9fff]+")
OMIT = frozenset({"图片", "角色"})
MODEL_FIELDS = (
    "asset_id",
    "title",
    "emotions",
    "tags",
    "description",
    "caption_text",
    "usage_triggers",
    "meme_style",
    *sorted(INTERACTION_LABEL_FIELDS),
)
INTERACTION_FIELDS = tuple(sorted(INTERACTION_LABEL_FIELDS))


def _normalize(text: str) -> str:
    return unicodedata.normalize("NFKC", str(text or "")).casefold()


def _texts(value: Any):
    if isinstance(value, str):
        yield value[:1500]
    elif isinstance(value, (Mapping, list, tuple)):
        for child in value.values() if isinstance(value, Mapping) else value:
            yield from _texts(child)


def _terms(text: str, omit: set[str] | frozenset[str] = OMIT) -> set[str]:
    terms: set[str] = set()
    for token in WORDS.findall(text):
        if token[0].isascii():
            terms.add(token)
        else:
            terms.update(token[i : i + 2] for i in range(len(token) - 1))
    return terms - set(omit)


def _character_filter_terms(character: Mapping[str, Any] | None) -> tuple[set[str], set[str]]:
    if not isinstance(character, Mapping):
        return set(), set()
    exact: set[str] = set()
    terms: set[str] = set()
    for raw in (
        character.get("name"),
        character.get("display_name"),
        *(character.get("aliases") or ()),
    ):
        if isinstance(raw, str) and raw.strip():
            norm = _normalize(raw.strip())
            exact.add(norm)
            terms |= _terms(norm, omit=OMIT)
    return exact, terms


def _fts_quote(token: str) -> str:
    return '"' + token.replace('"', '""') + '"'


def _fts_field_text(raw: str) -> str:
    cleaned = _normalize(raw).strip()
    if not cleaned:
        return ""
    tokens = tokenize_cjk_for_fts(cleaned)
    chars = tokenize_cjk_chars(cleaned)
    parts = [part for part in (tokens, chars, " ".join(cleaned.split())) if part]
    return " ".join(parts)


def _description_with_interaction(asset: Mapping[str, Any]) -> str:
    return " ".join(str(asset.get(field) or "") for field in ("description", *INTERACTION_FIELDS))


def _build_gallery_match_query(query_text: str, omit: set[str] | frozenset[str] = OMIT) -> str:
    cleaned = _normalize(query_text).strip()
    if not cleaned:
        return ""
    raw_tokens = tokenize_cjk_for_fts(cleaned).split()
    tokens: list[str] = []
    seen: set[str] = set()
    for tok in raw_tokens:
        if tok in omit or tok in seen:
            continue
        seen.add(tok)
        tokens.append(tok)
        if len(tokens) >= 28:
            break
    if not tokens:
        chars = [ch for ch in tokenize_cjk_chars(cleaned).split() if ch not in omit][:8]
        tokens = chars
    if not tokens:
        return ""
    return " OR ".join(_fts_quote(tok) for tok in tokens)


class GalleryFtsIndex:
    """SQLite FTS5 index over `meme_gallery_fts` with graceful non-FTS fallback."""

    def __init__(self, store: Any) -> None:
        self.store = store
        self._caps = detect_fts5_capabilities(store.db)
        self.fts5_available = bool(self._caps.get("fts5"))
        self._ensure_table()

    def capabilities(self) -> dict[str, bool]:
        return dict(self._caps)

    def _ensure_table(self) -> None:
        if not self.fts5_available:
            return
        with self.store.db:
            self.store.db.execute(
                "CREATE VIRTUAL TABLE IF NOT EXISTS meme_gallery_fts "
                "USING fts5(asset_id UNINDEXED, title, caption_text, usage_triggers, tags, description, "
                "tokenize='unicode61')"
            )

    def upsert_asset(self, asset: Mapping[str, Any]) -> None:
        if not self.fts5_available:
            return
        asset_id = str(asset.get("asset_id") or "").strip()
        if not asset_id:
            return
        if (asset.get("access") or {}).get("private") or not asset.get("enabled", True):
            self.delete_asset(asset_id)
            return
        title = _fts_field_text(str(asset.get("title") or ""))
        caption = _fts_field_text(str(asset.get("caption_text") or ""))
        triggers = _fts_field_text(" ".join(str(t) for t in (asset.get("usage_triggers") or ())))
        tags = _fts_field_text(" ".join(str(t) for t in (asset.get("tags") or ())))
        desc = _fts_field_text(_description_with_interaction(asset))
        with self.store.db:
            self.store.db.execute("DELETE FROM meme_gallery_fts WHERE asset_id=?", (asset_id,))
            self.store.db.execute(
                "INSERT INTO meme_gallery_fts(asset_id, title, caption_text, usage_triggers, tags, description) "
                "VALUES(?,?,?,?,?,?)",
                (asset_id, title, caption, triggers, tags, desc),
            )

    def delete_asset(self, asset_id: str) -> None:
        if not self.fts5_available or not asset_id:
            return
        with self.store.db:
            self.store.db.execute("DELETE FROM meme_gallery_fts WHERE asset_id=?", (asset_id,))

    def sync_items(self, items: Iterable[Mapping[str, Any]]) -> None:
        if not self.fts5_available:
            return
        item_list = [item for item in items if isinstance(item, Mapping) and item.get("asset_id")
                     and not (item.get("access") or {}).get("private") and item.get("enabled", True)]
        if not item_list:
            return
        existing = {
            row["asset_id"]: row
            for row in self.store.all(
                "SELECT asset_id, title, caption_text, usage_triggers, tags, description FROM meme_gallery_fts"
            )
        }
        to_write: list[tuple[str, str, str, str, str, str]] = []
        for asset in item_list:
            aid = str(asset["asset_id"])
            row_vals = (
                aid,
                _fts_field_text(str(asset.get("title") or "")),
                _fts_field_text(str(asset.get("caption_text") or "")),
                _fts_field_text(" ".join(str(t) for t in (asset.get("usage_triggers") or ()))),
                _fts_field_text(" ".join(str(t) for t in (asset.get("tags") or ()))),
                _fts_field_text(_description_with_interaction(asset)),
            )
            cur = existing.get(aid)
            if cur is None or (
                cur["title"],
                cur["caption_text"],
                cur["usage_triggers"],
                cur["tags"],
                cur["description"],
            ) != row_vals[1:]:
                to_write.append(row_vals)
        if not to_write:
            return
        with self.store.db:
            for row_vals in to_write:
                self.store.db.execute("DELETE FROM meme_gallery_fts WHERE asset_id=?", (row_vals[0],))
                self.store.db.execute(
                    "INSERT INTO meme_gallery_fts(asset_id, title, caption_text, usage_triggers, tags, description) "
                    "VALUES(?,?,?,?,?,?)",
                    row_vals,
                )

    def query_bm25(
        self,
        query_text: str,
        *,
        omit: set[str] | frozenset[str] = OMIT,
        limit: int = 48,
    ) -> dict[str, float]:
        if not self.fts5_available:
            return {}
        expr = _build_gallery_match_query(query_text, omit=omit)
        if not expr:
            return {}
        try:
            rows = self.store.all(
                "SELECT asset_id, bm25(meme_gallery_fts, 0.0, 2.0, 2.5, 3.0, 2.0, 1.0) AS raw_bm25 "
                "FROM meme_gallery_fts WHERE meme_gallery_fts MATCH ? ORDER BY raw_bm25 ASC LIMIT ?",
                (expr, max(1, int(limit))),
            )
        except sqlite3.OperationalError:
            return {}
        return {str(row["asset_id"]): max(0.0, -float(row["raw_bm25"] or 0.0)) for row in rows}


def sync_gallery_fts_asset(store: Any, asset: Mapping[str, Any]) -> None:
    """Upsert a single asset into `meme_gallery_fts` when FTS5 is available."""
    if store is None or getattr(store, "db", None) is None:
        return
    GalleryFtsIndex(store).upsert_asset(asset)


def delete_gallery_fts_asset(store: Any, asset_id: str) -> None:
    """Remove a deleted asset from `meme_gallery_fts` when present."""
    if store is None or getattr(store, "db", None) is None:
        return
    if not store.one("SELECT 1 FROM sqlite_master WHERE type='table' AND name='meme_gallery_fts'"):
        return
    GalleryFtsIndex(store).delete_asset(asset_id)


def _cooldown_state(
    store: Any,
    *,
    session_key: str = "",
    channel: str = "",
    account_id: str = "",
    character_id: str = "",
    cooldown_turns: int = 3,
    cooldown_hours: float = 24.0,
    now: float | None = None,
) -> tuple[set[str], dict[str, int]]:
    if store is None or getattr(store, "db", None) is None:
        return set(), {}
    if not store.one("SELECT 1 FROM sqlite_master WHERE type='table' AND name='meme_usage_log'"):
        return set(), {}
    excluded: set[str] = set()
    clean_session = str(session_key or "").strip()
    identity_clauses, identity_args = "", []
    for field, value in (("account_id", account_id), ("character_id", character_id)):
        if value:
            identity_clauses += f" AND {field}=?"
            identity_args.append(value)
    if clean_session and cooldown_turns > 0:
        rows = store.all(
            "SELECT asset_id FROM meme_usage_log WHERE session_key=?" + identity_clauses + " "
            "ORDER BY used_at DESC, id DESC LIMIT ?",
            (clean_session, *identity_args, int(cooldown_turns)),
        )
        excluded = {str(row["asset_id"]) for row in rows if row.get("asset_id")}

    channel_counts: dict[str, int] = {}
    clean_channel = str(channel or "").strip()
    if clean_channel and cooldown_hours > 0:
        ref_now = time.time() if now is None else float(now)
        cutoff = ref_now - float(cooldown_hours) * 3600.0
        rows = store.all(
            "SELECT asset_id, COUNT(*) AS cnt FROM meme_usage_log "
            "WHERE channel=? AND used_at>=?" + identity_clauses + " GROUP BY asset_id",
            (clean_channel, cutoff, *identity_args),
        )
        channel_counts = {str(row["asset_id"]): int(row["cnt"] or 0) for row in rows if row.get("asset_id")}
    # The log tracks confirmed asset IDs. Apply the same pressure to exact copies and visual variants,
    # even when the original has since been disabled or deleted.
    if (excluded or channel_counts) and store.one("SELECT 1 FROM sqlite_master WHERE type='table' AND name='meme_assets'"):
        # A private duplicate must not affect the ranking of shared images in another conversation.
        visible = "SELECT asset_id,sha256,dhash FROM meme_assets"
        if store.one("SELECT 1 FROM sqlite_master WHERE type='table' AND name='meme_grants'"):
            visible += " WHERE asset_id NOT IN (SELECT asset_id FROM meme_grants WHERE audience<>'')"
        hashes = {row["asset_id"]: (row["sha256"], row["dhash"] or "") for row in store.all(visible)}
        recent = (excluded | channel_counts.keys()) & hashes.keys()
        expanded_excluded, expanded_counts = set(excluded), dict(channel_counts)
        for aid, (digest, dhash) in hashes.items():
            similar = {other for other in recent if aid == other or digest == hashes[other][0]
                       or dhash_matches(dhash, hashes[other][1])}
            if similar & excluded:
                expanded_excluded.add(aid)
            if similar:
                expanded_counts[aid] = sum(channel_counts.get(other, 0) for other in similar)
        excluded, channel_counts = expanded_excluded, expanded_counts
    return excluded, channel_counts


def _score(
    asset: Mapping[str, Any],
    body: tuple[str, set[str]],
    content: tuple[str, set[str]],
    *,
    omit: set[str] | frozenset[str] = OMIT,
    exact_names: set[str] | frozenset[str] = frozenset(),
    bm25_score: float = 0.0,
) -> float:
    tags = {_normalize(tag) for tag in asset.get("tags", ())}
    triggers = [_normalize(trig) for trig in asset.get("usage_triggers", ()) if isinstance(trig, str) and trig.strip()]
    title = _normalize(str(asset.get("title") or ""))
    caption_text = _normalize(str(asset.get("caption_text") or ""))
    description = _normalize(_description_with_interaction(asset))

    title_terms = _terms(title, omit=omit)
    caption_terms = _terms(caption_text, omit=omit)
    description_terms = _terms(description, omit=omit)
    trigger_term_sets = [_terms(trig, omit=omit) for trig in triggers]

    body_text, body_terms = body
    context_text, context_terms = content
    # Draft wording is the strongest match, then original context. Situational
    # usage_triggers, OCR caption_text, and tags outweigh generic descriptions.
    lexical = 0.0
    for weight, text, terms in ((2.0, body_text, body_terms), (1.0, context_text, context_terms)):
        trigger_score = 0.0
        for trig, trig_terms in zip(triggers, trigger_term_sets):
            if trig and trig in text:
                trigger_score += 6.0
            elif trig_terms:
                trigger_score += 2.0 * min(4, len(trig_terms & terms))
        caption_score = 0.0
        if caption_text:
            if caption_text in text:
                caption_score += 5.0
            if caption_terms:
                caption_score += 3.0 * min(5, len(caption_terms & terms))
        lexical += weight * (
            trigger_score
            + caption_score
            + 5.0 * sum(tag in text for tag in tags if tag not in omit and tag not in exact_names)
            + 4.0 * bool(title and title not in exact_names and title in text)
            + 2.0 * min(5, len(title_terms & terms))
            + min(5, len(description_terms & terms))
            + sum(any(word in text for word in EMOTIONS.get(emotion, ())) for emotion in asset.get("emotions", ()))
        )
    return lexical + (bm25_score * 3.0)


def shortlist(
    items: Iterable[Mapping[str, Any]],
    draft: str,
    context: Any,
    *,
    character: Mapping[str, Any] | None = None,
    store: Any = None,
    channel: str = "",
    session_key: str = "",
    account_id: str = "",
    character_id: str = "",
    cooldown_turns: int = 3,
    cooldown_hours: float = 24.0,
    now: float | None = None,
) -> list[dict[str, Any]]:
    exact_names, char_terms = _character_filter_terms(character)
    omit = OMIT | char_terms
    body_text = _normalize(str(draft or "")[:6000])
    content_text = _normalize("\n".join(islice(_texts(context), 48))[:8000])
    body = (body_text, _terms(body_text, omit=omit))
    content = (content_text, _terms(content_text, omit=omit))

    eligible = [
        dict(asset)
        for asset in items
        if asset.get("enabled", True) and not asset.get("missing", False)
    ]

    excluded_ids, channel_counts = _cooldown_state(
        store,
        session_key=session_key,
        channel=channel,
        account_id=account_id,
        character_id=character_id,
        cooldown_turns=cooldown_turns,
        cooldown_hours=cooldown_hours,
        now=now,
    )
    if excluded_ids:
        eligible = [asset for asset in eligible if asset.get("asset_id") not in excluded_ids]

    bm25_scores: dict[str, float] = {}
    if store is not None and getattr(store, "db", None) is not None and eligible:
        fts = GalleryFtsIndex(store)
        if fts.fts5_available:
            fts.sync_items(eligible)
            combined_query = f"{body_text}\n{content_text}".strip()
            bm25_scores = fts.query_bm25(combined_query, omit=omit, limit=max(GALLERY_CHOICES * 4, 48))

    ranked: list[tuple[dict[str, Any], float, int]] = []
    for asset in eligible:
        aid = str(asset.get("asset_id") or "")
        raw_score = _score(
            asset,
            body,
            content,
            omit=omit,
            exact_names=exact_names,
            bm25_score=bm25_scores.get(aid, 0.0),
        )
        repeat_cnt = channel_counts.get(aid, 0)
        decayed = raw_score * (0.45**repeat_cnt) if repeat_cnt > 0 else raw_score
        ranked.append((asset, decayed, repeat_cnt))

    ranked.sort(key=lambda match: (-match[1], match[2]))
    matches = [asset for asset, score, _ in ranked if score > 0]
    # Old entries can have only an English emotion label or a filename-like
    # title. Keep a small fallback pool and let the model also choose text.
    return matches[:GALLERY_CHOICES] or [asset for asset, _, _ in ranked[:4]]


def model_fields(asset: Mapping[str, Any]) -> dict[str, Any]:
    omit_when_empty = {"tags", "description", *INTERACTION_FIELDS}
    return {
        key: asset[key]
        for key in MODEL_FIELDS
        if key in asset and (key not in omit_when_empty or asset[key])
    }
