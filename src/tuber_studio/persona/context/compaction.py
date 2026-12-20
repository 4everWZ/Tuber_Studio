"""Local Codex compaction port with bounded, source-preserving overflow recovery.

Adapted from openai/codex f021168bde5357009fceb0477835ad90bd54c17c:
core/src/compact.rs and utils/string/src/truncate.rs. Apache-2.0; see
third_party/openai-codex. Transport, storage and text-only item envelopes are local.
This is the public LOCAL summarization path, not OpenAI's opaque remote compactor.
"""

import asyncio
import copy
import random
from pathlib import Path

from ...core.errors import ContextWindowExceeded, IncompleteCompaction

PROMPTS = Path(__file__).resolve().parents[2] / "prompts"
SUMMARIZATION_PROMPT = (PROMPTS / "compact.md").read_text(encoding="utf-8").strip()
SUMMARY_PREFIX = (PROMPTS / "summary-prefix.md").read_text(encoding="utf-8").strip()
LEGACY_SUMMARY_PREFIX = (
    "Another language model started to solve this problem and produced a summary of its thinking process. "
    "You also have access to the state of the tools that were used by that language model. "
    "Use this to build on the work that has already been done and avoid duplicating work. "
    "Here is the summary produced by the other language model, use the information in this summary "
    "to assist with your own analysis:"
)
COMPACT_USER_MESSAGE_MAX_TOKENS = 20_000


def approx_token_count(text):
    # Deliberately retain the upstream algorithm for its 20K retention budget.
    # This is NOT used to measure the real model's prompt/window capacity.
    return (len(text.encode("utf-8")) + 3) // 4


def truncate_text(text, max_tokens):
    """Port plan_token_truncation: head/tail, UTF-8 boundaries, external marker."""
    raw = text.encode("utf-8")
    max_bytes = max_tokens * 4
    if len(raw) <= max_bytes:
        return text
    left, right = max_bytes // 2, max_bytes - max_bytes // 2
    prefix = raw[:left].decode("utf-8", errors="ignore")
    suffix = raw[len(raw) - right :].decode("utf-8", errors="ignore") if right else ""
    removed_tokens = (len(raw) - max_bytes + 3) // 4
    return prefix + f"…{removed_tokens} tokens truncated…" + suffix


def _legacy_summary_body(content):
    heading, separator, body = content.partition("\n")
    if separator and heading in (LEGACY_SUMMARY_PREFIX, "本次交流的前情摘要"):
        return body


def is_summary_message(message):
    return message["role"] == "user" and (
        message.get("kind") == "summary" or message["content"].startswith(SUMMARY_PREFIX + "\n")
        or _legacy_summary_body(message["content"]) is not None
    )


def collect_user_messages(items):
    return [
        item
        for item in items
        if item["role"] == "user" and item.get("kind", "viewer") == "viewer" and not is_summary_message(item)
    ]


def build_compacted_history(user_messages, summary_text, max_tokens=COMPACT_USER_MESSAGE_MAX_TOKENS):
    selected = []
    remaining = max_tokens
    if max_tokens > 0:
        for message in reversed(user_messages):
            if remaining == 0:
                break
            tokens = approx_token_count(message["content"])
            item = copy.deepcopy(message)
            if tokens > remaining:
                item["content"] = truncate_text(item["content"], remaining)
                item["source_complete"] = False
            selected.append(item)
            if tokens > remaining:
                break
            remaining = max(0, remaining - tokens)
        selected.reverse()
    return selected + [
        {
            "role": "user",
            "content": summary_text or "(no summary available)",
            "kind": "summary",
            "source_complete": True,
        }
    ]


def insert_initial_context_before_last_real_user_or_summary(history, initial_context):
    history = copy.deepcopy(history)
    summary_index = None
    insertion_index = None
    for index in range(len(history) - 1, -1, -1):
        item = history[index]
        if item["role"] == "user" and item.get("kind", "viewer") == "viewer" and not is_summary_message(item):
            insertion_index = index
            break
        if item["role"] == "user" and summary_index is None:
            summary_index = index
    if insertion_index is None:
        insertion_index = summary_index if summary_index is not None else len(history)
    return history[:insertion_index] + copy.deepcopy(initial_context) + history[insertion_index:]


def limits(config):
    window = config["context_tokens"]
    if config.get("context_source") == "model_card":
        return window * 9 // 10, window
    return (
        min(config.get("auto_compact_token_limit", window * 9 // 10), window * 9 // 10),
        window * config.get("effective_context_window_percent", 95) // 100,
    )


def needs_compaction(total_tokens, config, carried_prefix_tokens=0):
    automatic, usable = limits(config)
    scope = config.get("auto_compact_token_limit_scope", "total")
    counted = max(0, total_tokens - carried_prefix_tokens) if scope == "body_after_prefix" else total_tokens
    return counted >= automatic or total_tokens >= usable


def wire_messages(items):
    messages = []
    for item in items:
        content = item["content"]
        if item["role"] == "user" and (body := _legacy_summary_body(content)) is not None:
            content = SUMMARY_PREFIX + "\n" + body
        messages.append({"role": item["role"], "content": content})
    return messages


async def compact_history(
    history,
    prefix,
    initial_context,
    provider,
    *,
    max_retries=3,
    retry_base_seconds=0.2,
    summary_prompt=SUMMARIZATION_PROMPT,
    retained_user_tokens=COMPACT_USER_MESSAGE_MAX_TOKENS,
    operation=None,
    output_tokens=None,
):
    """Clone → append trigger → summarize → rebuild → reinject; commit is caller-owned.

    Split only at source boundaries. On an unsplittable input or an incomplete
    generation, leave the owner's original history intact.
    """
    original = copy.deepcopy(history)
    trigger = {"role": "user", "content": summary_prompt, "kind": "compact_trigger"}
    retries = 0
    summary = ""
    offset, end = 0, len(original)
    while offset < len(original):
        work = ([{"role": "user", "content": SUMMARY_PREFIX + "\n" + summary, "kind": "summary"}]
                if offset else [])
        work.extend(original[offset:end])
        work.append(trigger)
        rendered = prefix + insert_initial_context_before_last_real_user_or_summary(work, initial_context)
        try:
            messages = wire_messages(rendered)
            if operation:
                result = await operation.request(messages, output_tokens)
            else:
                result = await provider.summarize(messages)
            if not isinstance(result, str) or not result.strip():
                raise IncompleteCompaction("模型没有返回完整压缩摘要；原上下文保留")
            summary = result
            offset, end = end, len(original)
        except ContextWindowExceeded:
            if end - offset <= 1:
                raise
            end = (offset + end) // 2
        except (asyncio.CancelledError, IncompleteCompaction, PermissionError, ValueError):
            raise
        except Exception:
            if retries >= max_retries or operation and not operation.retries:
                raise
            if operation:
                operation.retries -= 1
            retries += 1
            # Codex async-utils/backoff.rs: 200ms * 2^(attempt-1), ±10% jitter,
            # floored to milliseconds. Retry count, not an invented delay cap, bounds it.
            delay_ms = int(retry_base_seconds * 1000 * 2 ** (retries - 1) * random.uniform(0.9, 1.1))
            await asyncio.sleep(delay_ms / 1000)
    if not isinstance(summary, str) or not summary.strip():
        raise IncompleteCompaction("模型没有返回完整压缩摘要；原上下文保留")
    replacement = build_compacted_history(
        collect_user_messages(original), SUMMARY_PREFIX + "\n" + summary, retained_user_tokens
    )
    # The caller persists only logical history, re-rendering canonical context at
    # this exact same insertion boundary on every request, including after restart.
    return replacement
