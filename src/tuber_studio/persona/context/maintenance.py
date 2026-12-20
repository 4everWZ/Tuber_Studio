"""Coalesced, restartable maintenance of confirmed public discussion windows."""

import json

from ...core.errors import IncompleteCompaction
from ...core.text import reply_output_budget
from ...core.turns import model_request_guard
from ...infra.inference.providers import public_error
from .budget import measured
from .compaction import needs_compaction
from .delivery import comment_scope


async def maintain_window(manager, character, account_id, *, current, row=None):
    """Advance one dirty window. Never guess the audience of unbound or private histories."""
    if not account_id or not current():
        return {"state": "deferred"}
    row = row or manager.next_dirty_window(character, account_id)
    if not row:
        return {"state": "idle"}
    scope = comment_scope(row["mode"])
    if not scope or scope[0] != account_id or row["key"] != manager.key(row["mode"], character):
        return {"state": "unavailable"}

    def authorized():
        if not current():
            return False
        active = manager.existing(row["mode"], character)
        return active is not None and active["revision"] == row["revision"]

    def check():
        if not authorized():
            raise IncompleteCompaction("前台已接管或来源变化，保留待整理范围")

    try:
        with model_request_guard(check):
            check()
            history = manager.history_for_model(row["mode"], character, json.loads(row["history"]))
            if not history:
                manager._commit(row, "maintenance='unavailable'", ())
                return {"state": "unavailable"}
            provider = manager.provider
            if ensure := getattr(provider, "ensure_capacity", None):
                await ensure()
            check()
            config = manager.effective_llm_config()
            prefix, initial, _, suffix = manager.parts(
                character, {"event_id": "compact", "text": ""}, {}, "comment_draft"
            )
            tokens = measured(await provider.count_tokens(manager.render(prefix, initial, history, suffix=suffix)))
            check()
            output = reply_output_budget(config, "comment_draft")
            if not needs_compaction(tokens + output, config, row["carried_prefix_tokens"]):
                manager._commit(row, "maintenance='checked',input_tokens=?", (tokens,))
                return {"state": "checked", "input_tokens": tokens}
            await manager._compact(row, prefix, initial, suffix=suffix, output_tokens=output, commit_guard=authorized)
            return {"state": "compacted"}
    except Exception as exc:
        if not current():
            return {"state": "deferred"}
        latest = manager.existing(row["mode"], character)
        if latest and latest["revision"] == row["revision"]:
            manager._commit(row, "maintenance='failed',last_error=?", (public_error(exc),))
        return {"state": "conflict" if latest and latest["revision"] != row["revision"]
                and latest["maintenance"] == "dirty" else "failed",
                "reason": type(exc).__name__}
