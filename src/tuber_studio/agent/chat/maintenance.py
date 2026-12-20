"""Optional authorized source for idle context work. No private transcript is duplicated."""

from ...core.errors import IncompleteCompaction
from ...core.identity import without_model_identity
from ...core.turns import model_request_guard
from ..owner_model import chat_model_provider
from ..tasks.history import history_preference
from .front_dialogue import _thin_system_messages, dialogue_output_tokens, dialogue_turns


class OwnerTranscript:
    def __init__(self, context):
        self.context = context

    def pending(self, character):
        ctx = self.context
        if ctx.pending or ctx.private_owner != ctx.runtime.tasks.identity.principal:
            return None
        row = ctx.runtime.context.dirty_transcript(ctx.scope(character), character)
        if row and getattr(chat_model_provider(ctx.runtime), "uses_model_card", False):
            return row
        return None

    async def maintain(self, character, row, *, current):
        ctx = self.context
        runtime = ctx.runtime
        manager = runtime.context
        account = ctx.account()
        scope = ctx.scope(character)
        provider = chat_model_provider(runtime)
        policy = history_preference(runtime)

        def unchanged():
            return (
                current() and not ctx.pending and runtime.character == character and ctx.account() == account
                and ctx.scope(character) == scope and ctx.private_owner == runtime.tasks.identity.principal
                and provider is chat_model_provider(runtime) and history_preference(runtime) == policy
                and (manager.dirty_transcript(scope, character) or {}).get("revision") == row["revision"]
            )

        def read():
            return ctx.assistant_history(character, account, full_turns=True, include_source_ids=True)

        def check():
            if not unchanged() or read() != history:
                raise IncompleteCompaction("前台接管或私聊来源已变化")

        try:
            if not unchanged():
                return {"state": "deferred"}
            history = read() if policy["history_enabled"] else []
            turns = dialogue_turns(history)
            if len(turns) < 2:
                manager.finish_transcript_check(row, unavailable=not turns)
                return {"state": "checked" if turns else "unavailable"}
            # The latest exchange stays raw. A future dialogue revalidates the
            # prefix with its actual memory, directive, tools and new question.
            prefix = _thin_system_messages(character, "", "", include_directive=False)
            with without_model_identity(), model_request_guard(check):
                await manager.prepare_transcript(
                    scope, character, prefix, turns[:-1], provider=provider,
                    output_tokens=dialogue_output_tokens(provider), maintenance_row=row,
                )
            latest = manager.existing(scope, character)
            return {"state": "compacted" if latest["compact_count"] > row["compact_count"] else "checked"}
        except Exception as error:
            if not unchanged():
                return {"state": "deferred"}
            manager.finish_transcript_check(row, error=error)
            return {"state": "failed", "reason": type(error).__name__}
