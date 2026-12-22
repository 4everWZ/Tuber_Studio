"""Public branch-specific memory and bounded read-only requests for structured turns."""

from ...persona.memory.association import work_cues
from ...persona.memory.projection import automatic_public_memory


def project_work_memory(engine, row, character, bound):
    thread = bound.get("thread") or {}
    target, source = thread.get("target") or {}, thread.get("source") or {}
    video = bound.get("video_source") or {}
    root_id = (thread.get("addressing") or {}).get("source_root_comment_id") or target.get("root")
    memory = engine.browsing.runtime.daily_memory
    scope = (str(row.get("account_id") or ""), character["id"], character["version"])
    for key in ("unified_public_memories", "own_public_experiences", "_memory_audit"):
        bound.pop(key, None)
    cues = work_cues(source.get("text"), thread.get("video_context") or video, bound.get("evidence"))
    request = bound.pop("_recall_query", None)
    projection = automatic_public_memory(
        engine.browsing.runtime, scope, "comment", cues=cues, search=request,
        work=target.get("bvid") or video.get("bvid"),
        emotion=(thread.get("confirmed_relationship") or {}).get("current_emotion"),
    )
    if request:
        bound["memory_lookup"] = {"query": request}
    if not projection.enabled:
        return bound
    if projection.items:
        bound["unified_public_memories"] = [item["content"] for item in projection.context_items]
    if target.get("bvid") and (root_id or source.get("comment_id")):
        bound["own_public_experiences"] = memory.context(
            character, video_id=target["bvid"], thread_id=root_id, comment_id=source.get("comment_id")
        )
    memories = []
    if root_id and row.get("account_id"):
        resource_key = engine._channel("resource_key")
        memories = memory.recall_organized(
            scope,
            "comment",
            source.get("text") or "",
            resource=resource_key(target),
            thread=root_id,
            participant=source.get("author_uid"),
        )
        if memories:
            bound.setdefault("own_public_experiences", []).extend(
                {
                    "id": f"organized:{item['id']}",
                    "text": item["anecdote"],
                    "public_sources": item["source"]["references"],
                }
                for item in memories
            )
    if bound.get("own_public_experiences") or projection.items:
        bound["_memory_audit"] = projection.audit | {
            "memory_scope": scope,
            "memory_channel": "comment",
            "memory_preference_revision": projection.revision,
            "organized_memory": [memory.organized_reference(item) for item in memories],
        }
    return bound
