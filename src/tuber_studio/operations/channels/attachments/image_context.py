"""Bound model inputs independently of the pinned source evidence."""

from ....core.store import dump


def _trim_utf8(text: str, max_bytes: int) -> str:
    if len(text.encode("utf-8")) <= max_bytes:
        return text
    if max_bytes <= 24:
        return text.encode("utf-8")[: max(0, max_bytes)].decode("utf-8", errors="ignore")
    marker = "\n…(已压缩)…\n"
    usable = max(16, max_bytes - len(marker.encode("utf-8")))
    head_bytes = usable * 2 // 3
    tail_bytes = usable - head_bytes
    raw = text.encode("utf-8")
    head = raw[:head_bytes].decode("utf-8", errors="ignore")
    tail = raw[-tail_bytes:].decode("utf-8", errors="ignore") if tail_bytes > 0 else ""
    return head + marker + tail


def _compact_list_entries(items: list, max_items: int, max_text_bytes: int) -> list:
    if not items:
        return []
    if len(items) > max_items and max_items >= 2:
        head_n = max(1, max_items // 2)
        tail_n = max(1, max_items - head_n)
        sampled = list(items[:head_n]) + list(items[-tail_n:])
    else:
        sampled = list(items[:max_items])
    out = []
    for item in sampled:
        if isinstance(item, str):
            out.append(_trim_utf8(item, max_text_bytes))
        elif isinstance(item, dict):
            shrunk = {}
            for k, v in item.items():
                if isinstance(v, str):
                    shrunk[k] = _trim_utf8(v, max_text_bytes)
                elif isinstance(v, list) and len(dump(v).encode()) > max_text_bytes:
                    shrunk[k] = _compact_list_entries(v, max(2, max_items // 2), max(120, max_text_bytes // 2))
                else:
                    shrunk[k] = v
            out.append(shrunk)
        else:
            out.append(item)
    return out


def _compact_context_value(context, budget_bytes: int):
    if len(dump(context).encode()) <= budget_bytes:
        return context
    if isinstance(context, str):
        return _trim_utf8(context, max(128, budget_bytes - 32))
    if isinstance(context, list):
        max_items = min(len(context), 40)
        text_cap = 1024
        for _ in range(8):
            compacted = _compact_list_entries(context, max_items, text_cap)
            if len(dump(compacted).encode()) <= budget_bytes:
                return compacted
            max_items = max(2, max_items // 2)
            text_cap = max(80, text_cap // 2)
        return _compact_list_entries(context, 2, 80)
    if isinstance(context, dict):
        result = dict(context)
        max_items = 40
        text_cap = 2048
        for _ in range(10):
            candidate = {}
            for key, value in result.items():
                if isinstance(value, str) and len(value.encode("utf-8")) > text_cap:
                    candidate[key] = _trim_utf8(value, text_cap)
                elif isinstance(value, list) and len(dump(value).encode()) > text_cap * 2:
                    candidate[key] = _compact_list_entries(value, max_items, text_cap)
                elif isinstance(value, dict) and len(dump(value).encode()) > text_cap * 2:
                    candidate[key] = _compact_context_value(value, text_cap * 2)
                else:
                    candidate[key] = value
            if len(dump(candidate).encode()) <= budget_bytes:
                return candidate
            max_items = max(2, max_items // 2)
            text_cap = max(80, text_cap // 2)
        # Final bounded summary preserving top scalar keys
        summary = {}
        for key, value in result.items():
            if isinstance(value, (str, int, float, bool)) or value is None:
                summary[key] = _trim_utf8(value, 200) if isinstance(value, str) else value
            elif isinstance(value, list):
                summary[key] = _compact_list_entries(value, 2, 120)
            if len(dump(summary).encode()) > budget_bytes:
                break
        return summary
    return context
