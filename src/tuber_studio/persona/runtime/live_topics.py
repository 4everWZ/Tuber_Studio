"""Ephemeral, room-local reactions to repeated discussion. No writes to speaker profiles."""

from __future__ import annotations

import unicodedata
from collections import OrderedDict, deque
from typing import NamedTuple

from .models import FSMRules

Room = tuple[str, str, str, str, str]


class _Mention(NamedTuple):
    at: float
    speaker: int
    source: int
    tokens: frozenset[int]


def _tokens(text: str) -> frozenset[int]:
    cleaned = "".join(c for c in unicodedata.normalize("NFKC", text[:256]).casefold() if c.isalnum())
    if len(set(cleaned)) < 4:
        return frozenset()
    return frozenset(hash(cleaned[i:i + 2]) for i in range(len(cleaned) - 1))


class LiveTopicMood:
    """Match a short burst of similar messages from multiple people, then decay with affect."""

    def __init__(self, rules: FSMRules) -> None:
        self._decay = rules.affect_decay
        self._rooms: OrderedDict[Room, deque[_Mention]] = OrderedDict()

    def clear(self) -> None:
        self._rooms.clear()

    def forget(self, account: str, character: str, platform: str, uid: str) -> None:
        for key, items in self._rooms.items():
            if key[1:4] == (account, character, platform):
                self._rooms[key] = deque((m for m in items if m.speaker != hash(uid)), maxlen=items.maxlen)

    def admit(self, key: Room, uid: str, source_id: str, text: str, now: float) -> None:
        if not uid or not source_id or not (tokens := _tokens(text)):
            return
        items = self._rooms.setdefault(key, deque(maxlen=96))
        if any(item.source == hash(source_id) for item in items):
            return
        items.append(_Mention(now, hash(uid), hash(source_id), tokens))
        self._rooms.move_to_end(key)
        if len(self._rooms) > 32:
            self._rooms.popitem(last=False)

    def cue(self, key: Room, now: float) -> str:
        items = self._rooms.get(key)
        if not items:
            return ""
        half_life = self._decay.half_life_seconds.annoyance
        while items and now - items[0].at > 3 * half_life:
            items.popleft()
        thresholds = self._decay.projection_thresholds
        highest = 0.0
        for index in range(len(items) - 1, 1, -1):
            latest = items[index]
            if latest.at > now:
                continue
            # Anchor on one actual message. A chain of loosely related topics cannot build fatigue.
            speakers = {latest.speaker}
            repeats = 0
            for pos in range(index - 1, -1, -1):
                prior = items[pos]
                if latest.at - prior.at > min(half_life, 180):
                    break
                if 2 * len(latest.tokens & prior.tokens) >= 0.65 * (len(latest.tokens) + len(prior.tokens)):
                    repeats += 1
                    speakers.add(prior.speaker)
            if len(speakers) < 2 or repeats < 2:
                continue
            level = min(1.0, repeats * 0.16) * 2 ** (-(now - latest.at) / half_life)
            highest = max(highest, level)
            if highest >= thresholds.annoyance_high:
                return "直播间里好几个人反复提同一个话题，你对这个话题已经相当不耐烦了。"
        if highest >= thresholds.annoyance_mild:
            return "直播间里好几个人提过同一个话题，你对这个话题开始有点烦了。"
        return ""
