"""Content comparisons for public replies. Never infer the identity of a speaker from prose."""

import re
import unicodedata
from difflib import SequenceMatcher


def words(text):
    text = re.sub(r"@[^\s，。！？：:、]+", "", str(text or ""))
    return re.sub(r"[\W_]", "", unicodedata.normalize("NFKC", text).casefold())


def _shingles(value):
    return {value[i : i + 2] for i in range(len(value) - 1)}


def same_point(current, previous):
    a, b = words(current), words(previous)
    if not a or not b:
        return False
    if a == b:
        return True
    if min(len(a), len(b)) < 5:
        return False
    x, y = _shingles(a), _shingles(b)
    overlap = len(x & y)
    return overlap >= 4 and (
        2 * overlap / (len(x) + len(y)) >= 0.67
        or (overlap / min(len(x), len(y)) >= 0.88 and min(len(a), len(b)) >= 0.7 * max(len(a), len(b)))
    )


def _opening(text):
    """One bounded clause, excluding salutations and short generic fragments."""
    lead = words(re.split(r"[，,。！？；：\n!?;:]", text[:100], maxsplit=1)[0])
    return lead if 7 <= len(lead) <= 32 and len(set(lead)) >= 6 else ""


def _same_opening(a, b):
    if not a or not b:
        return False
    if a == b:
        return True
    short, long = sorted((a, b), key=len)
    if len(long) - len(short) < 2 or len(short) / len(long) < 0.62:
        return False
    if not (a[:2] == b[:2] and a[-2:] == b[-2:]):
        return False
    # A few inserted modifiers can disguise the same line. Avoid treating a new
    # measurement or a one-character correction as an interchangeable modifier.
    if re.findall(r"\d+", short) != re.findall(r"\d+", long):
        return False
    remaining = iter(long)
    return all(char in remaining for char in short)


def repeated_expression(body, signals, history):
    """Use confirmed propositions and structure independently from the actor's thread."""
    pattern = signals.expression_pattern
    fallback = not (signals.contribution or signals.novelty or signals.question or signals.pending or signals.resolved)
    opening = _opening(body) if fallback else ""
    for previous in history:
        if not isinstance(previous, dict):
            continue
        prior = previous.get("body", "")
        if same_point(body, prior):
            return "同一内容下已有相同表达"
        old_point = previous.get("contribution")
        # References establish provenance. Switching the cited floor alone adds no new point.
        if old_point and same_point(signals.contribution, old_point):
            return "其他讨论中已表达过这个观点"
        if opening and _same_opening(opening, _opening(prior)):
            return "复用了已发回应的开场且没有新补充"
        if pattern and same_point(pattern, previous.get("expression_pattern")):
            if not signals.contribution or signals.novelty is not True:
                return "近期已用过相同的表达结构"
        if signals.novelty is not True and min(len(body), len(prior)) >= 24:
            # Match repeated openers and sign-offs independently of a different middle.
            a, b = words(body), words(prior)
            if (
                min(len(a), len(b)) >= 20
                and SequenceMatcher(None, a[:12], b[:12]).ratio() >= 0.72
                and SequenceMatcher(None, a[-12:], b[-12:]).ratio() >= 0.72
            ):
                return "开头和收尾与已发回应重复"
    return ""
