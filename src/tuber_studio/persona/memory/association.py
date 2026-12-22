"""Select a small, attributable subset of already authorized memories for one turn."""

import re
import unicodedata
from collections import Counter
from math import log1p
from typing import Literal

from pydantic import Field

from ...core.models import StrictModel


class RecallRequest(StrictModel):
    action: Literal["recall_public_memory"]
    query: str = Field(min_length=2, max_length=120, description="按当前线索回想一件事，只查询公开记忆，最多一次。")

    @classmethod
    def wire_schema(cls):
        schema = cls.model_json_schema()
        action = schema["properties"]["action"]
        action["enum"] = [action.pop("const")]
        return schema


def with_recall(schema):
    """Expose one read-only branch without weakening the ordinary decision schema."""
    body = dict(schema)
    definitions = body.pop("$defs", None)
    return {"title": schema.get("title", "Decision"), "type": "object",
            **({"$defs": definitions} if definitions else {}), "oneOf": [body, RecallRequest.wire_schema()]}


def work_cues(text="", video=None, segments=()):
    """Only use evidence actually supplied to this turn, never history, prompts or sibling floors."""
    video = video or {}
    # Routing handles can recur across unrelated works. Keep them in the actual
    # floor, never use the handle itself as a topic for automatic association.
    prose = re.sub(r"(?<!\w)@[^\s:：,，。！？]+", " ", str(text or "")[:2048])
    parts = [prose, str(video.get("title") or "")[:512]]
    for item in (video.get("segments") or segments or ())[:64]:
        if isinstance(item, dict):
            parts.append(str(item.get("text") or "")[:384])
    return "\n".join(parts)[:8192]


def message_cues(event):
    messages = event.get("open_messages") or ()
    return "\n".join([str(event.get("text") or "")] + [
        str(m.get("text") or "") for m in messages[-8:] if m.get("origin") == "viewer"
    ])[-4096:]


def _features(value):
    value = unicodedata.normalize("NFKC", value).casefold()
    result = set()
    for word in re.findall(r"[\u3400-\u9fff]+|[^\W_\u3400-\u9fff]+", value):
        if "\u3400" <= word[0] <= "\u9fff":
            for n in (2, 3):
                result.update(word[i:i+n] for i in range(len(word) - n + 1))
        elif len(word) >= 3 and not word.isdecimal():
            result.add(word)
    return result


def associate(items, cues, *, limit=3, characters=768, related=(), interests=(), emotion=None):
    """Rank before truncation. No fallback to recency when the evidence is weak."""
    query = _features(cues)
    if (not query and not related) or limit <= 0 or characters <= 0:
        return []
    candidates = []
    frequency = Counter()
    for item in items:
        body = _features(item["content"])
        tags = _features(" ".join(item.get("tags") or ()))
        common = query & (body | tags)
        if common or item.get("id") in related:
            frequency.update(common)
            candidates.append((item, body, tags, common))
    ranked = []
    for item, body, tags, common in candidates:
        if len(items) >= 5 and len(query) > 5:
            # A ubiquitous series title or source label is not a distinctive cue.
            common = {k for k in common if 2 * frequency[k] <= len(items)}
        # Narrow queries can identify a unique short topic. Longer material needs more overlap.
        brief_topic = len(query) <= 5 and any(frequency[k] == 1 for k in common)
        direct = item.get("id") in related
        if not direct and not brief_topic and not common & tags and not any(len(term) >= 3 for term in common) and len(common) < 2:
            continue
        weight = sum(log1p(len(items) / frequency[k]) for k in sorted(common))
        score = weight / (1 + log1p(len(body))) + bool(common & tags) + 2 * direct
        # Preferences can order relevant notes, never retrieve an unrelated one.
        if item.get("id") in interests:
            score += 0.25
        if emotion and emotion in (item.get("tags") or ()):
            score += 0.125
        ranked.append((score, item, body))
    result, seen = [], []
    for _, item, body in sorted(ranked, key=lambda row: -row[0]):
        size = len(item["content"])
        if size > characters or any(len(body & old) >= .8 * len(body | old) for old in seen):
            continue
        result.append(item)
        seen.append(body)
        characters -= size
        if len(result) >= min(3, limit):
            break
    return result
