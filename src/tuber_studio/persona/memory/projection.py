"""Preference-gated automatic public memory reads and delivery checks."""

from dataclasses import dataclass, field

from ...core.models import content_hash
from ...core.store import dump
from . import facts
from .association import associate
from .daily import MemoryChanged
from .saved_visibility import quarantined_saved_ids


@dataclass(frozen=True)
class PublicMemoryProjection:
    enabled: bool = False
    revision: int = 0
    items: tuple = ()
    audit: dict = field(default_factory=dict)
    same_work: frozenset = frozenset()

    @property
    def context_items(self):
        """Distinguish a topic association from a receipt or a shared experience."""
        return tuple({
            "scope": "public",
            "content": ("本作品的个人印象" if item["id"] in self.same_work else "其他公开笔记")
                       + "（共同参与者未核实，与当前发言人的交集未知）：" + item["content"],
        } for item in self.items)


def active_memory_scope(runtime):
    if getattr(runtime, "browsing", None) and getattr(runtime, "memory_organizer", None):
        return runtime.memory_organizer.scope()
    character = getattr(runtime, "character", None) or {}
    return "", character.get("id"), character.get("version")


def _interest_memories(runtime, saved, scope):
    shelf = getattr(getattr(runtime, "world_state", None), "interests", None)
    if not shelf or not scope[0]:
        return set()
    account, character, _ = scope
    works = {
        f"{account}:{character}:" + row["source_id"].removeprefix("watch:")
        for row in shelf.list(character, account)
        if row["state"] in {"following", "saved"} and row["source_id"].startswith("watch:")
    }
    if not works:
        return set()
    return {row["memory_id"] for row in saved.store.all(
        "SELECT memory_id FROM saved_evidence WHERE kind='watched_video' AND account_id=? "
        "AND source_key IN (SELECT value FROM json_each(?))", (account, dump(sorted(works))),
    )}


def automatic_public_memory(runtime, scope, channel, *, limit=15, cues=None, search=None, work=None, emotion=None):
    """Project only public saved items. Explicit lookups and recipient grants are separate paths."""
    daily = getattr(runtime, "daily_memory", None)
    if not daily or not scope or channel not in {"comment", "direct_message", "live", "fictional_life", "video"}:
        return PublicMemoryProjection()
    current = active_memory_scope(runtime)
    if current[1:] != scope[1:] or (current[0] and current[0] != scope[0]):
        return PublicMemoryProjection()
    preference = daily.preference(scope)
    if not preference["enabled"]:
        return PublicMemoryProjection()
    saved = getattr(runtime, "unified_memory", None)
    # Topic discovery can enumerate candidates. A conversation always supplies cues, even if empty.
    candidates = saved.for_prompt(
        "public", character_id=scope[1], account_id=scope[0], limit=limit if cues is None else saved.limit,
    ) if saved else []
    same = set()
    if work and cues is not None and saved:
        same = {row["memory_id"] for row in saved.store.all(
            "SELECT memory_id FROM saved_evidence WHERE kind='watched_video' AND source_key=? "
            "AND category='impression' AND account_id=?",
            (f"{scope[0]}:{scope[1]}:{work}", scope[0]),
        )}
    items = tuple(candidates if cues is None else associate(
        candidates, cues, limit=limit, related=same, emotion=emotion,
        interests=_interest_memories(runtime, saved, scope) if candidates else (),
    ))
    if search:
        # Keep the initial dependencies in the dispatch audit, including if the lookup misses.
        prior = {item["id"] for item in items}
        items += tuple(item for item in associate(candidates, search, limit=limit) if item["id"] not in prior)
    audit = {}
    if items:
        audit = {
            "memory_scope": scope,
            "memory_channel": channel,
            "memory_preference_revision": preference["revision"],
            "public_saved": {
                "active_account": current[0],
                "items": {item["id"]: content_hash(item) for item in items},
            },
        }
    return PublicMemoryProjection(True, preference["revision"], items, audit,
                                  frozenset(item["id"] for item in items if item["id"] in same))


def validate_memory_projection(runtime, audit, *, historical=False):
    if not audit or not (audit.get("organized_memory") or "memory_preference_revision" in audit or
                         audit.get("public_saved") or audit.get("handoff") is True):
        return
    scope_value = audit.get("memory_scope")
    if not isinstance(scope_value, (tuple, list)) or len(scope_value) != 3 or not audit.get("memory_channel"):
        raise MemoryChanged("生成使用的记忆缺少来源与用途绑定，请重新生成")
    scope = tuple(scope_value)
    saved = audit.get("public_saved") or {}
    # External inputs can carry a confirmed account before the workbench has an active discovery account.
    expected = (saved.get("active_account", scope[0]), *scope[1:])
    if active_memory_scope(runtime) != expected:
        raise ValueError("记忆所属账号或角色已切换，请重试")
    daily = runtime.daily_memory
    preference = daily.preference(scope)
    if not historical and (audit.get("organized_memory") or "memory_preference_revision" in audit) and (
        not preference["enabled"] or preference["revision"] != audit.get("memory_preference_revision", 0)
    ):
        raise MemoryChanged("生成使用的记忆设置已变更，请重试")
    if saved:
        store = runtime.unified_memory
        if set(saved["items"]) & quarantined_saved_ids(store.store):
            raise MemoryChanged("生成使用的记忆来源正在隔离核验，请重试")
    if saved and not historical:
        excluded = store.unavailable_ids("public") | facts.foreign_ids(store.store, scope[0])
        for identity, stamp in saved["items"].items():
            item = store.get(identity)
            if (not item or identity in excluded or not item["active"] or item["scope"] != "public"
                    or item["character_id"] not in ("", scope[1]) or content_hash(item) != stamp):
                raise MemoryChanged("生成使用的公开记忆已变更，请重试")
    daily.validate_organized(scope, audit["memory_channel"], audit.get("organized_memory", []))
