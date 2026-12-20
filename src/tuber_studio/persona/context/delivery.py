"""Verify delivered operation history against stable sources and platform receipts."""

import json
import re

from .compaction import is_summary_message

DELIVERY_SCOPES = ("comments:", "dm:")


def comment_scope(scope):
    if not isinstance(scope, str) or not scope.startswith("comments:"):
        return None
    try:
        parts = json.loads(scope.removeprefix("comments:"))
    except (TypeError, ValueError):
        return None
    return tuple(parts) if isinstance(parts, list) and len(parts) == 4 and all(
        isinstance(value, str) for value in parts
    ) else None


def reply_receipt(value):
    try:
        value = json.loads(value) if isinstance(value, str) else value
    except (TypeError, ValueError):
        return None
    if isinstance(value, dict) and value.get("code", 0) == 0 and re.fullmatch(
        r"[1-9][0-9]{0,19}", str(value.get("rpid", ""))
    ):
        return value
    return None


def comment_delivery(store, scope, character, event_id, text=None, *, legacy=False):
    service = getattr(store, "operation_receipts", None)
    return service.comment(scope, character, event_id, text, legacy=legacy) if service else None


def dm_delivery(store, scope, character, event_id, text=None):
    service = getattr(store, "operation_receipts", None)
    return service.direct_message(scope, character, event_id, text) if service else None


def operation_delivery(store, scope, character, event_id, text=None, *, legacy=False):
    if scope.startswith("dm:"):
        return dm_delivery(store, scope, character, event_id, text)
    return comment_delivery(store, scope, character, event_id, text, legacy=legacy)


def _verified_summary(store, scope, character, item):
    """Every carried assistant event still needs its own matching receipt."""
    provenance = item.get("delivery_provenance")
    if not isinstance(provenance, dict) or provenance.get("scope") != scope:
        return False
    sources, originals = provenance.get("sources"), item.get("originals")
    if (provenance.get("version") != 1 or not isinstance(sources, list) or not isinstance(originals, list)
            or not originals or not all(isinstance(ref, dict) and isinstance(ref.get("source"), str)
                                        for ref in originals)):
        return False
    required = {ref["source"] for ref in originals if ref.get("role") == "assistant"}
    if not all(isinstance(source, dict) and isinstance(source.get("event_id"), str) for source in sources):
        return False
    return (len(required) == len(sources) and required == {source["event_id"] for source in sources}
            and all(operation_delivery(store, scope, character, source["event_id"]) == source for source in sources))


def delivered_history(store, scope, character, history, *, legacy=False):
    if not scope.startswith(DELIVERY_SCOPES):
        return history
    result = []
    for item in history:
        if item.get("role") == "assistant":
            if operation_delivery(store, scope, character, item.get("source_event_id"), item["content"], legacy=legacy):
                result.append(item)
        elif is_summary_message(item):
            if _verified_summary(store, scope, character, item):
                result.append(item)
        else:
            result.append(item)
    return result


def memory_source_allowed(store, row, *, account_id=None):
    if row.get("role") != "assistant" or not row.get("scope", "").startswith(DELIVERY_SCOPES):
        return True
    parts = comment_scope(row["scope"])
    if account_id is not None and (not parts or parts[0] != str(account_id)):
        return False
    return operation_delivery(store, row["scope"],
        {"id": row["character_id"], "version": row["character_version"]},
        row["event_id"], row["text"]) is not None
