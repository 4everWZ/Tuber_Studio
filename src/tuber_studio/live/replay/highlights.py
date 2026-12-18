"""Public reactions are measured on the program timeline, never on a draft's creation clock."""

import re
from collections import defaultdict

from ...core.plugins import PluginMeta


def _terms(text):
    text = re.sub(r"[^\w]", "", text.casefold())
    return {text[i : i + 2] for i in range(len(text) - 1)}


class RepeatedTopic:
    meta = PluginMeta(
        id="repeated_topic",
        domain="highlight_selector",
        name="复问与现场反应",
        description="按相近的公开弹幕串联铺垫、重复提问和实际播放的反应。",
    )

    def propose(self, events: list[dict], duration_ms: int) -> list[dict]:
        groups = []
        index = defaultdict(list)
        for event in events:
            if event["kind"] != "barrage":
                continue
            terms = _terms(event["text"])
            if not terms:
                continue
            at = event["at_ms"]
            candidates = {i for term in terms for i in index[term][-20:]}
            group = None
            for i in sorted(candidates, reverse=True):
                item = groups[i]
                if at - item["times"][-1] > 300_000:
                    continue
                shared = len(terms & item["terms"])
                if terms == item["terms"] or (
                    shared >= 2 and shared / min(len(terms), len(item["terms"])) >= 0.5
                ):
                    group = item
                    break
            if not group:
                for term in terms:
                    index[term].append(len(groups))
                group = {"times": [], "terms": terms, "text": event["text"]}
                groups.append(group)
            group["times"].append(at)
        result = []
        for group in groups:
            times = group["times"]
            if len(times) < 2:
                continue
            ranges = []
            for at in times:
                start = max(0, at - 4000)
                end = min(duration_ms, at + 12000)
                if end - start < 1000:
                    continue
                if ranges and start <= ranges[-1]["end_ms"]:
                    ranges[-1]["end_ms"] = end
                else:
                    ranges.append({"start_ms": start, "end_ms": end})
            if not ranges:
                continue
            reactions = [
                e
                for e in events
                if e["kind"] in {"speech", "emotion"}
                and any(r["start_ms"] <= e["at_ms"] < r["end_ms"] for r in ranges)
            ]
            moods = [e["emotion"] for e in reactions if e["kind"] == "emotion" and e["emotion"]]
            reason = f"相近弹幕 {len(times)} 次，已播回应 {sum(e['kind'] == 'speech' for e in reactions)} 段"
            if moods:
                reason += "，情绪 " + " → ".join(moods[:8])
            result.append(
                {
                    "start_ms": ranges[0]["start_ms"],
                    "end_ms": ranges[-1]["end_ms"],
                    "ranges": ranges if len(ranges) > 1 else [],
                    "title": group["text"][:60],
                    "reason": reason,
                }
            )
        return result
