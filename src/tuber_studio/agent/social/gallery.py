"""Resolve a private gallery grant against a verified social thread, never a caller-supplied peer."""

from .media import audience
from .threads import require_scope


def upload_targets(service):
    for conversation in service.conversations(service.scope_key()):
        if conversation.scope != "direct":
            continue
        try:
            thread, account = service.conversation(conversation.id)
            require_scope(thread, account)
        except ValueError:
            continue
        yield f"{conversation.channel} · {conversation.name}", audience(thread, service.runtime.character["id"])
