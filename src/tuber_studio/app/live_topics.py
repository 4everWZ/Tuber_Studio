"""L4 projection of current, authorized public sources for live talk programmes."""

import re
import time

from ..operations.facade import latest_completed_video
from ..persona.memory.daily.models import contains_memory_credential
from ..persona.memory.projection import active_memory_scope, automatic_public_memory


def public_roast_topics(runtime):
    """Return the scope revision and the narrow public projection, never raw history tables."""
    if not getattr(runtime, "browsing", None):
        return None, []
    account_id, character_id, character_version = active_memory_scope(runtime)
    if not account_id or not character_id:
        return None, []
    scope = (str(account_id), character_id, character_version)
    memory = automatic_public_memory(runtime, scope, "live", limit=20)
    if not memory.enabled:
        return None, []
    scope_revision = (*scope, memory.revision)
    now = time.time()
    candidates = []
    watched = latest_completed_video(
        getattr(runtime, "browsing_repository", None), account_id=scope[0], character_id=scope[1], as_of=now,
    )
    if watched and re.fullmatch(r"BV[A-Za-z0-9]{10}", watched["bvid"]):
        title = watched["title"]
        evidence = " / ".join(watched.get("segments_preview") or []) or watched["summary"]
        if title and evidence and not any(contains_memory_credential(value) for value in (title, evidence)):
            candidates.append({
                "source_id": "watch:" + watched["bvid"], "source_bvid": watched["bvid"],
                "source_kind": "watched_video", "topic": title[:120], "title": title[:120],
                "summary": evidence[:160], "updated_at": watched["updated_at"],
            })

    for item in memory.items:
        content = item["content"].strip()
        if (item["character_id"] != character_id or item["scope"] != "public" or not item["active"]
                or item["updated_at"] > now or not content or contains_memory_credential(content)):
            continue
        candidates.append({
            "source_id": "memory:" + item["id"], "source_bvid": None, "source_kind": "public_memory",
            "topic": content[:120], "title": content[:80], "summary": content[:160],
            "updated_at": item["updated_at"],
        })
    return scope_revision, candidates
