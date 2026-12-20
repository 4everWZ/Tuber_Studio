"""Preference-gated automatic public memory reads and delivery checks."""

from dataclasses import dataclass, field

from ...core.models import content_hash
from .daily import MemoryChanged
from .saved_visibility import quarantined_saved_ids


@dataclass(frozen=True)
class PublicMemoryProjection:
    enabled: bool = False
    revision: int = 0
    items: tuple = ()
    audit: dict = field(default_factory=dict)


def active_memory_scope(runtime):
    if getattr(runtime, "browsing", None) and getattr(runtime, "memory_organizer", None):
        return runtime.memory_organizer.scope()
    character = getattr(runtime, "character", None) or {}
    return "", character.get("id"), character.get("version")


def automatic_public_memory(runtime, scope, channel, *, limit=15):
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
    items = tuple(saved.for_prompt("public", character_id=scope[1], limit=limit)) if saved else ()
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
    return PublicMemoryProjection(True, preference["revision"], items, audit)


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
        excluded = store.unavailable_ids("public")
        for identity, stamp in saved["items"].items():
            item = store.get(identity)
            if (not item or identity in excluded or not item["active"] or item["scope"] != "public"
                    or item["character_id"] not in ("", scope[1]) or content_hash(item) != stamp):
                raise MemoryChanged("生成使用的公开记忆已变更，请重试")
    daily.validate_organized(scope, audit["memory_channel"], audit.get("organized_memory", []))
