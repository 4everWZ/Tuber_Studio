"""Public topic selection. Pinning an interest grants no access to the source."""

import json
from collections import defaultdict

from ....core.models import content_hash
from ....persona.interests import InterestAction
from ....persona.memory import recall
from ....persona.memory.daily.scoring import extract_recall_keywords
from .dedup import (
    _source_keys,
    dedupe_watched_video_projections,
    filter_auto_dynamic_sources,
    recent_consumed_source_ids,
)
from .materials import dynamic_model_material, published_reply_resource


def current_context(sources):
    """Keep an occasion and a public life thread available even on a busy discovery day."""
    picked = {}
    for source in sources:
        kind = source.get("type")
        if kind in {"calendar_opportunity", "fictional_life_event"} and (
            kind not in picked or (source.get("observed_at") or 0) > (picked[kind].get("observed_at") or 0)
        ):
            picked[kind] = source
    return list(picked.values())


def balanced(sources, priority=(), limit=8):
    """One representative per resource, then per thread, before filling extra slots."""
    ranked = []
    resources, threads = defaultdict(int), defaultdict(int)
    for index, source in enumerate(sorted(sources, key=lambda s: (
        s["id"] not in priority, -float(s.get("observed_at") or 0), s["id"],
    ))):
        ref = source.get("reference") or {}
        resource = published_reply_resource(source) or (source.get("video") or {}).get("bvid") or source["id"]
        thread = (resource, ref.get("thread_id") or source["type"])
        ranked.append((threads[thread], resources[resource], index, source))
        resources[resource] += 1
        threads[thread] += 1
    return [row[-1] for row in sorted(ranked)[:limit]]


def _label(source):
    return ((source.get("video") or {}).get("title") or source.get("title") or source["text"])[:80]


def _idea_topic(row):
    points = (row.get("presentation") or {}).get("points") or ()
    for point in points:
        if (isinstance(point, dict) and isinstance(point.get("text"), str)
                and not point.get("source_ids") and point["text"].strip()):
            return point["text"].strip()[:80]
    # A standalone native draft has no source claims. Supply topic terms,
    # never its old wording as a sample or the internal evaluation reason.
    terms = []
    for term in sorted(extract_recall_keywords(row["content"]), key=lambda t: (-len(t), t)):
        if not any(term in other for other in terms):
            terms.append(term)
            if len(terms) == 6:
                break
    return "、".join(terms)[:80]


class InspirationMixin:
    def _interest_rows(self):
        return self.interests.list(self._character()["id"], self._source_account())

    def _candidate_pool(self, deferred, manual):
        groups = [row["source_ids"] or [d["id"] for d in json.loads(row.get("context_sources") or "[]")]
                  for row in deferred]
        deferred_ids = [sid for group in groups for sid in group]
        interests = self._interest_rows()
        active = [r["source_id"] for r in interests if r["state"] in {"following", "saved"}]
        priority = list(dict.fromkeys([*deferred_ids, *active[:8]]))
        sources = self._sources()
        if priority:
            sources.extend(s for s in self._sources(bound_ids=priority) if s["id"] in priority)
        if not manual:
            consumed = recent_consumed_source_ids(
                self.store, account_id=self._source_account(), character_id=self._character()["id"],
            )
            paused = {r["source_id"] for r in interests if r["state"] in {"shelved", "dropped"}}
            paused_keys = set(paused)
            for source in sources:
                if source["id"] in paused:
                    paused_keys.update(_source_keys(source))
            for sid in paused:
                paused_keys.update(_source_keys(sid))
            sources = filter_auto_dynamic_sources(
                [s for s in sources if not (_source_keys(s) & paused_keys)],
                consumed_ids=consumed,
            )
        sources = dedupe_watched_video_projections(sources, bound_ids=priority)
        matches = recall.match_public_sources(sources, recall.RecallQuery(), terms=[])
        candidates = [item[2] for item in matches.values()]
        # Keep space for current discoveries even with a full shelf of older interests.
        ordered = balanced(candidates, priority)
        current = balanced([s for s in candidates if s["id"] not in priority], limit=4)
        by_id = {s["id"]: s for s in candidates}
        # Never split the oldest eligible multi-source idea just to reserve
        # four slots for new material. It would otherwise wait indefinitely.
        complete = [group for group in groups if group and set(group) <= by_id.keys()]
        due = [by_id[sid] for group in complete for sid in group]
        preferred = list({s["id"]: s for s in [*due, *ordered]}.values())
        keep = max(4, len(complete[0])) if complete else 4
        context = current_context(candidates)
        return list({s["id"]: s for s in [*preferred[:keep], *context, *current, *preferred[keep:]]}.values())[:8]

    def _reconsideration(self, due, sources):
        """Carry only current public material or a short, unpublished standalone idea."""
        available = {source["id"] for source in sources}
        presented, waiting, ideas = [], [], []
        for row in due:
            ids = row["source_ids"]
            idea = {"source_ids": ids}
            if ids:
                eligible = set(ids) <= available
            else:
                dependencies = json.loads(row.get("context_sources") or "[]")
                eligible = (not row["sources"] and all(d["id"] in available for d in dependencies)
                            and self._valid_sources(row))
                if eligible:
                    idea["topic"] = _idea_topic(row)
                    eligible = bool(idea["topic"])
            if eligible:
                presented.append({"id": row["id"], "source_ids": ids})
                ideas.append(idea)
            else:
                waiting.append(row["id"])
        return {"presented": presented, "waiting": waiting, "ideas": ideas}

    def interest_list(self):
        char, account = self._character()["id"], self._source_account()
        rows = self._interest_rows()
        active = {r["source_id"]: r for r in rows}
        candidates = balanced(self._sources())
        ids = list(active)
        if ids:
            candidates.extend(s for s in self._sources(bound_ids=ids) if s["id"] in active)
        items = []
        for source in {item["id"]: item for item in candidates}.values():
            sid = source["id"]
            current = active.get(sid, {})
            items.append({
                "id": self.interests.key(char, account, sid), "source_id": sid,
                "topic": _label(source), "state": current.get("state", "candidate"),
                "version": current.get("version", 0), "updated_at": current.get("updated_at"),
                "source": dynamic_model_material(source),
            })
        return sorted(items, key=lambda item: -(item["updated_at"] or 0))

    def interest_action(self, identity, change):
        # Material readers may initialize their ledgers. Resolve first, then atomically
        # compare the active scope and version before recording this private pointer.
        current = next((row for row in self.interest_list() if identity == row["id"]), None)
        if not current:
            raise ValueError("素材已撤回或当前角色无权使用")
        with self.store.db as db:
            db.execute("BEGIN IMMEDIATE")
            char, account = self._character()["id"], self._source_account()
            if self.interests.key(char, account, current["source_id"]) != identity:
                raise ValueError("账号或角色已变化，请刷新")
            self.interests.apply(char, account, current["source_id"], change)
        return self.interest_list()

    def public_interest_materials(self, scope):
        char = self._character()
        if (self._source_account(), char["id"], char["version"]) != tuple(scope.key()):
            return []
        if not any(r["state"] in {"following", "saved"} for r in self._interest_rows()):
            return []
        # Only independently public footage/comments. Memory channels keep their own video grants.
        return [dict(id="interest:" + item["id"], topic=item["topic"], evidence=item["source"]["text"][:1000],
                     created_at=item["updated_at"], version=content_hash([item["version"], item["source"]]))
                for item in self.interest_list()
                if item["state"] in {"following", "saved"}
                and item["source"]["type"] in {"public_comment", "watched_video", "published_reply"}]

    def _keep_ideas(self, char, owner, selected, decision_id, action):
        if action not in {"collect", "merge", "shelve"}:
            return
        rows = {r["source_id"]: r for r in self.interests.list(char["id"], owner)}
        for source in selected:
            sid = source["id"]
            if source.get("type") == "closeout_event":
                if not sid.startswith("watch:"):
                    continue
                sid = "video:" + sid.removeprefix("watch:")
            row = rows.get(sid)
            if not row and action == "shelve":
                self.interests.apply(
                    char["id"], owner, sid, InterestAction(
                        action="save", expected_version=0, operation_id=f"dynamic:{decision_id}:seed",
                    ), autonomous=True,
                )
                self.interests.apply(
                    char["id"], owner, sid, InterestAction(
                        action="shelve", expected_version=1, operation_id=f"dynamic:{decision_id}",
                    ), autonomous=True,
                )
                continue
            self.interests.apply(
                char["id"], owner, sid, InterestAction(
                    action="shelve" if action == "shelve" else "save", expected_version=row["version"] if row else 0,
                    operation_id=f"dynamic:{decision_id}",
                ), autonomous=True,
            )
