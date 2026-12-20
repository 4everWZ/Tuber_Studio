"""Projection provenance. Originals and authorization stay with the caller."""

import json

from ...core.errors import IncompleteCompaction
from ...core.models import content_hash
from .compaction import is_summary_message


def source_key(turn):
    """A source is a complete dialogue turn or the complete native call batch."""
    return next((item.get("_source_id") or item.get("call_id") for item in turn
                 if item.get("_source_id") or item.get("call_id")), None)


def source_kind(turn):
    """Describe the evidence available here. Only an owning domain can verify an external action."""
    if any(item.get("type") == "function_call" for item in turn):
        return "tool_trace"
    return next((item["_source_kind"] for item in turn if item.get("_source_kind") in
                 ("fictional_life", "hypothesis", "joke", "correction", "commitment")), "dialogue")


def select_turns(turns):
    """Drop replayed copies only. Equal words from different events remain distinct."""
    seen, kept, ranges = {}, [], []
    for index, turn in enumerate(turns):
        source = source_key(turn)
        if source:
            version = content_hash(turn)
            if source in seen:
                if seen[source] != version:
                    raise IncompleteCompaction("同一来源存在多个修订，请按当前原文重新准备")
                if ranges and ranges[-1]["end"] == index:
                    ranges[-1]["end"] += 1
                else:
                    ranges.append({"start": index, "end": index + 1,
                                   "action": "omit", "reason": "duplicate_source"})
                continue
            seen[source] = version
        kept.append(turn)
    return kept, ranges


def source_ranges(turns, covered):
    """Compact position spans refer directly to the owning transcript, never to a prior summary."""
    result = []
    for index, turn in enumerate(turns):
        action = "summarize" if index < covered else "retain"
        reason = "history_budget" if index < covered else "original"
        source = source_key(turn)
        revision = next((item["_source_revision"] for item in turn if item.get("_source_revision")), None)
        revision, kind = revision or content_hash(turn), source_kind(turn)
        if result and result[-1]["action"] == action and result[-1]["source_kind"] == kind:
            result[-1].update(end=index + 1, last=source, last_revision=revision)
        else:
            result.append(dict(start=index, end=index + 1, action=action, reason=reason, first=source, last=source,
                               source_kind=kind, first_revision=revision, last_revision=revision))
    return result


def read_turn(turns, source_id, *, validate, revision=None, offset=0, size=2048):
    """Read an exact authorized source by ID with a revision-bound continuation."""
    validate()
    if (not source_id or type(offset) is not int or offset < 0 or type(size) is not int
            or not 0 < size <= 8192 or (offset and not revision)):
        raise ValueError("需要来源编号、有效读取范围及续读修订")
    current, _ = select_turns(turns() if callable(turns) else turns)
    for index, turn in enumerate(current):
        if source_key(turn) != source_id:
            continue
        stamp = content_hash(turn)
        if revision and stamp != revision:
            break
        text = json.dumps(turn, ensure_ascii=False)
        if offset >= len(text):
            break
        validate()
        return {"available": True, "source_id": source_id, "revision": stamp, "position": index,
                "source_kind": source_kind(turn), "end": min(offset + size, len(text)), "length": len(text),
                "offset": offset, "text": text[offset:offset + size],
                "next_offset": offset + size if offset + size < len(text) else None,
                "previous": source_key(current[index - 1]) if index else None,
                "next": source_key(current[index + 1]) if index + 1 < len(current) else None}
    return {"available": False}


def original_ids(history):
    """Retain the original source chain across repeated local compactions."""
    refs = {}
    for item in history:
        if is_summary_message(item):
            for ref in item.get("originals", []):
                refs[(ref["source"], ref["role"])] = ref
        elif source := item.get("source_event_id"):
            key = (source, item["role"])
            # A retained excerpt must not replace its original revision after re-compaction.
            refs.setdefault(key, {"source": source, "role": item["role"], "revision": content_hash(item["content"]),
                                  "kind": item.get("memory_kind") or item.get("kind", "dialogue")})
    return list(refs.values())


def summarized_inputs(history):
    """Retained excerpts are already covered by their own summary on the next pass."""
    covered = {(ref["source"], ref["role"]) for item in history if is_summary_message(item)
               for ref in item.get("originals", [])}
    return [item for item in history if (item.get("source_event_id"), item["role"]) not in covered]
