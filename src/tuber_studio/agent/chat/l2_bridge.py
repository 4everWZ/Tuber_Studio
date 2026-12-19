"""L2 adapters bridging persona self-model, context tree, and unified memory."""

from __future__ import annotations

from ...core.identity import owner_address_label
from ...persona import self_model as _persona_self_model
from ...persona.context import tree as _persona_context_tree
from ...persona.control_specs import effective_scene_mode
from ...persona.memory import recall as _persona_recall
from ...persona.memory import unified as _persona_unified
from ...persona.memory.relationships import DEFAULT_OWNER_TIER
from ...persona.runtime import normalize_scene_mode

DEFAULT_MEMORY_LIMIT = _persona_unified.DEFAULT_MEMORY_LIMIT


def build_owner_system_prefix(
    char: dict,
    request_id: str,
    user_text: str,
    *,
    account_facts=None,
    scene: str | None = None,
    scene_mode: str | None = None,
    store=None,
    task_intent: str | None = None,
) -> list[dict[str, str]]:
    """Build static owner-chat Layer 0 + Layer 1 role prefix via L2 self_model."""
    del request_id, user_text, account_facts
    raw_scene_mode = scene_mode
    if scene is None and raw_scene_mode is None and store is not None:
        raw_scene_mode = effective_scene_mode(store)
    resolved_scene_mode = normalize_scene_mode(raw_scene_mode, default="chat") if raw_scene_mode else None
    resolved_scene = scene if scene is not None else resolved_scene_mode

    builder = _persona_self_model.build_self_model_system_message
    kwargs: dict = {
        "channel": "owner_chat",
        "scene": resolved_scene,
        "task_intent": task_intent,
    }
    if resolved_scene_mode is not None:
        kwargs["scene_mode"] = resolved_scene_mode
    return [builder(char, **kwargs)]


def build_owner_chat_context(
    char: dict,
    event: dict,
    *,
    account_facts=None,
    memories: tuple | list = (),
    history: tuple | list = (),
    extra_context=None,
    memory_notes: tuple | list = (),
    activity_state: str = "",
    local_clock: str = "",
    visual_anchor_blocks: tuple | list = (),
    scene_mode: str | None = None,
    tier: str = DEFAULT_OWNER_TIER,
    affect_projection=None,
    actor_identity=None,
) -> list[dict]:
    """Assemble owner-chat prompt messages via L2 ContextTree with volatile fields in branch tail."""
    resolved_scene = normalize_scene_mode(scene_mode, default="chat") if scene_mode else "chat"
    build_base = _persona_context_tree.build_base_node
    create_tree = _persona_context_tree.create_context_tree
    fork_branch = _persona_context_tree.fork_owner_chat_branch
    render = _persona_context_tree.render_openai_messages
    base = build_base(
        char,
        channel="owner_chat",
        scene_mode=resolved_scene,
        tier=tier,
        memories=list(memories),
        memory_scope="owner",
        memories_in_user=True,
        visual_anchor_blocks=list(visual_anchor_blocks),
    )
    tree = create_tree(base)
    branch = fork_branch(
        tree,
        history=list(history),
        current_message=str(event.get("text") or ""),
        extra_context=extra_context,
        tier=tier,
        affect_projection=affect_projection,
        actor_identity=actor_identity or {"tier": "bound_owner", "owner_address": owner_address_label(char)},
        operating_account=account_facts,
        local_clock=local_clock,
        activity_state=activity_state,
        include_rule_anchor=False,
    )
    messages = list(render(tree, branch.node_id))
    if memory_notes:
        note_text = "相关记忆资料：" + "\n".join(str(note) for note in memory_notes)
        insert_idx = max(1, len(messages) - 2) if str(event.get("text") or "") else max(1, len(messages) - 1)
        messages.insert(insert_idx, {"role": "user", "content": note_text})
    return messages


def save_owner_memory(unified_store, *, content: str, character_id: str = "", tags=(), source: str = "chat") -> dict:
    """Save an owner-scoped memory via L2 unified.save_memory."""
    l2_save = _persona_unified.save_memory
    return l2_save(
        unified_store,
        content=content,
        scope="owner",
        character_id=character_id,
        tags=tuple(tags),
        source=source,
        allowed_scopes=("owner",),
    )


def update_owner_memory(
    unified_store,
    *,
    memory_id: str | None = None,
    match_query: str | None = None,
    content: str | None = None,
    tags=None,
    character_id: str = "",
) -> dict:
    """Update an existing owner-scoped memory via L2 unified.update_memory."""
    l2_update = _persona_unified.update_memory
    return l2_update(
        unified_store,
        memory_id=memory_id,
        match_query=match_query,
        content=content,
        tags=tags,
        scope="owner",
        character_id=character_id,
        allowed_scopes=("owner",),
    )


def delete_owner_memory(
    unified_store,
    *,
    memory_id: str | None = None,
    query: str | None = None,
    character_id: str = "",
) -> dict:
    """Delete an owner-scoped memory via L2 unified.delete_memory."""
    l2_delete = _persona_unified.delete_memory
    return l2_delete(
        unified_store,
        memory_id=memory_id,
        query=query,
        scope="owner",
        character_id=character_id,
        allowed_scopes=("owner",),
    )


def recall_owner_history(
    store,
    *,
    query: str = "",
    character_id: str = "",
    account_id: str = "",
    days: int = 14,
    limit: int = 8,
    resource: str | None = None,
    root_id: str | None = None,
) -> dict:
    """Recall owner-scoped conversation history via L2 recall.recall_history."""
    l2_recall = _persona_recall.recall_history
    return l2_recall(
        store,
        query=query,
        scope="owner",
        character_id=character_id,
        account_id=account_id,
        days=days,
        limit=limit,
        resource=resource,
        root_id=root_id,
    )
