"""Content comparisons for public replies. Never infer the identity of a speaker from prose."""

import re
import unicodedata
from difflib import SequenceMatcher


def words(text):
    text = re.sub(r"@[^\s，。！？：:、]+", "", str(text or ""))
    return re.sub(r"[\W_]", "", unicodedata.normalize("NFKC", text).casefold())


def _shingles(value):
    return {value[i : i + 2] for i in range(len(value) - 1)}


def _numbers(text):
    return set(re.findall(r"\d+(?:\.\d+)?", unicodedata.normalize("NFKC", text)))


def grounded_reading(body, point, evidence):
    """The reading must appear in the caption, its own point and the cited source."""
    readings = _numbers(body) & _numbers(point)
    return bool(readings and readings <= _numbers(evidence))


def reported_measurements(body, signals):
    """A cited correction needs a new reading in both the body and the proposed point."""
    if signals.novelty and signals.evidence.strip() and signals.contribution.strip():
        return _numbers(body) & _numbers(signals.contribution)
    return set()


def same_point(current, previous, *, measurements=None):
    a, b = words(current), words(previous)
    if not a or not b:
        return False
    if a == b:
        return True
    if min(len(a), len(b)) < 5:
        return False
    if measurements and measurements - _numbers(previous):
        return False
    x, y = _shingles(a), _shingles(b)
    overlap = len(x & y)
    return overlap >= 4 and (
        2 * overlap / (len(x) + len(y)) >= 0.67
        or (overlap / min(len(x), len(y)) >= 0.88 and min(len(a), len(b)) >= 0.7 * max(len(a), len(b)))
    )


def reuses_fragments(current, previous, *, measurements=None, contribution=""):
    """Catch several short phrases reshuffled around reactions, even in a different order."""
    a, b = words(current), words(previous)
    if min(len(a), len(b)) < 12:
        return False
    common = _shingles(a) & _shingles(b)
    if len(common) < 7:
        return False
    # Keep new measurements and substantial original stretches, including a new punchline.
    if measurements and measurements - _numbers(previous):
        return False
    known = set(b)
    fresh = 0
    longest = 0
    phrases = set()
    start = None
    for i, char in enumerate(a):
        fresh = 0 if char in known else fresh + 1
        longest = max(longest, fresh)
        if a[i:i + 2] in common:
            if start is None:
                start = i
        elif start is not None:
            phrases.add(a[start:i + 1])
            start = None
    # A single quotation or a shared technical term is insufficient. Count each span once.
    if len(phrases) < 4:
        return False
    if longest < 6 and sum(map(len, phrases)) / len(a) >= 0.3:
        return True
    # A long aside may pad a recap. Only reconsider it when the proposed
    # contribution itself repeats several of the same source fragments.
    if not contribution:
        return False
    point = _shingles(words(contribution))
    if len(point & common) < 4:
        return False
    # Look for a concrete new phrase in both the summary and the actual answer.
    # Ignore incidental bigrams formed at the boundary of two recycled terms.
    shared_new = {pair for pair in point & _shingles(a) if known.isdisjoint(pair)}
    return len(shared_new) < 2


def ambiguous_overlap(body, source, contribution):
    """Detect shared material worth semantic review without deciding equivalence."""
    original = _shingles(words(source))
    if len(original) < 8:
        return False
    body_terms = _shingles(words(body))
    point_terms = _shingles(words(contribution))
    return bool(point_terms and len(body_terms & original) >= 4 and len(point_terms & original) >= 2)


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


def _same_public_words(text, prior):
    # Whitespace, punctuation and presentation do not add a point. Keep numeric
    # distinctions that word normalization alone erases, e.g. 1.2 versus 12.
    normalized = words(text)
    return bool(normalized and normalized == words(prior) and _numbers(text) == _numbers(prior))


def repeated_expression(body, signals, history, *, unresolved=False):
    """Use confirmed propositions and structure independently from the actor's thread."""
    pattern = signals.expression_pattern
    measurements = None if unresolved else reported_measurements(body, signals)
    fallback = not (signals.contribution or signals.novelty or signals.question or signals.pending or signals.resolved)
    opening = _opening(body) if fallback else ""
    for previous in history:
        if not isinstance(previous, dict):
            continue
        prior = previous.get("body", "")
        if previous.get("cross_resource"):
            # A separate conversation can need the same answer, and there can be
            # a real follow-up to a familiar topic. Compare the actual point here.
            if signals.question or signals.pending or signals.resolved or signals.emotion_changed:
                continue
            if body.strip() == prior.strip() or _same_public_words(body, prior):
                return "其他公开场合已有相同表达"
            if measurements and measurements - _numbers(prior):
                continue
            old_point = previous.get("contribution")
            if signals.contribution and old_point and same_point(
                signals.contribution, old_point, measurements=measurements
            ):
                return "其他公开场合已表达过这个观点"
            # Legacy receipts can lack a point. Require both a matching point
            # and a similar body, never reject on body similarity alone.
            if (_same_public_words(signals.contribution, prior) or _same_public_words(body, old_point)) and same_point(
                body, prior, measurements=measurements
            ):
                return "其他公开场合已表达过这个观点"
            continue
        if same_point(body, prior, measurements=measurements):
            return "同一内容下已有相同表达"
        if reuses_fragments(body, prior, measurements=measurements):
            return "复述了已发回应的多个片段"
        old_point = previous.get("contribution")
        # References establish provenance. Switching the cited floor alone adds no new point.
        if old_point and same_point(signals.contribution, old_point, measurements=measurements):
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
