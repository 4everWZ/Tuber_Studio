"""Assemble and measure the same reply envelope used by runtime generation."""

from ..core.identity import identity_messages, operating_account_facts
from ..core.turns import model_request_guard


async def prepare_reply_frame(
    runtime, context, provider, scope, character, event, relationship, mode, *,
    evidence, extra, daily_memory_enabled, remember_dependency, memory_scope, memory_audit,
    activity_summary, local_clock, generation_identity,
):
    shared = None
    instruction = None
    if mode == "direct_message" and memory_scope:
        shared = runtime.private_sharing.project_message(character, event)
    if shared:
        memory_audit["private_sharing"] = shared[1]
        remember_dependency()
    elif mode == "comment_draft":
        from ..operations.channels.mentions import MENTION_INSTRUCTION

        instruction = MENTION_INSTRUCTION
    elif mode == "direct_message" and event.get("share_reflection"):
        from ..operations.channels.dynamics.materials import REFLECTION_INSTRUCTION

        instruction = REFLECTION_INSTRUCTION

    def finalize(messages):
        if shared:
            messages.insert(-1, {"role": "user", "content": shared[0]})
        if instruction:
            messages.append({"role": "system", "content": instruction})
        return messages if mode == "operator_chat" else identity_messages(messages, generation_identity)

    async def count(messages):
        if counter := getattr(provider, "count_reply_tokens", None):
            return await counter(messages, event["event_id"], operation=mode in {"comment_draft", "direct_message"})
        return await provider.count_tokens(messages)

    def verify():
        runtime.validate_memory_delivery(memory_audit)
        if generation_identity != runtime.identity_snapshot(character, event.get("account_id")):
            raise ValueError("计量期间账号或角色已变化，请重新准备")

    with model_request_guard(verify):
        return await context.prepare(
            scope, character, event, relationship, mode, evidence=evidence, extra=extra,
            daily_memory_enabled=daily_memory_enabled, on_memory=remember_dependency,
            operating_account=(operating_account_facts(runtime.account.status())
                               if mode == "operator_chat" and hasattr(runtime, "account") else None),
            activity_state=activity_summary, local_clock=local_clock, finalize=finalize, count_tokens=count,
        )
