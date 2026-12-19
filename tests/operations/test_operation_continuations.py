"""Continuation preserves original feedback and backend identity across bounded work."""

import asyncio
import json
import time
from contextlib import nullcontext

import pytest

from tuber_studio.core.models import content_hash
from tuber_studio.operations.kernel.continuations import (
    ContinuationCheckpoint,
    ContinuationCoordinator,
    GenerationFeedback,
    continuation_messages,
)
from tuber_studio.operations.kernel.control import OperationsControl


@pytest.fixture
def coordinator(store):
    return ContinuationCoordinator(store, OperationsControl(store))


def binding():
    return {
        "account_id": "100",
        "character": {"id": "whale", "version": 1},
        "intent": "one-source",
        "target": {"recipient_uid": "200", "root": "11", "parent": "12"},
        "source": {"platform_id": "12", "content_sha256": "original-source"},
    }


def begin(coordinator, *, kind="validation_error", **kwargs):
    return coordinator.begin(
        "comments",
        "draft-1",
        binding(),
        {"kind": kind, "message": "specific feedback"},
        original_output="original answer",
        **kwargs,
    )


def test_reopening_indexes_full_history_including_non_resumable_steps(coordinator):
    row = begin(coordinator)
    db = coordinator.store.db
    # Older stores only indexed steps with a resume value.
    db.execute("DROP INDEX operation_steps_history")
    reopened = ContinuationCoordinator(coordinator.store, coordinator.operations)
    assert reopened.get(row["id"])["revisions"] == row["revisions"] != []
    plan = db.execute(
        "EXPLAIN QUERY PLAN SELECT id,output,context FROM operation_continuation_steps "
        "WHERE continuation_id=? ORDER BY id", (row["id"],),
    ).fetchall()
    assert any("SEARCH operation_continuation_steps" in step[3] for step in plan)
    assert not any("TEMP B-TREE" in step[3] for step in plan)


def pick(action, read=""):
    return {"action": action, "reason": "continue this task", "read": read}


async def test_bad_reference_during_platform_revision_stops_until_explicit_resume(coordinator):
    row = begin(coordinator)
    attempts = []

    async def decide(current):
        attempts.append(current)
        return pick("revise")

    async def revise(current, decision):
        if len(attempts) == 1:
            raise GenerationFeedback("引用e99不在本块", original_output={"evidence_ids": ["e99"]})
        messages = continuation_messages([{"role": "user", "content": "same source"}])
        packet = json.loads(messages[-1]["content"].split("：", 1)[1])
        assert packet["original_output"] == "original answer"
        assert packet["feedback"]["message"] == "引用e99不在本块"
        assert packet["revisions"][-1]["output"] == {"evidence_ids": ["e99"]}
        return {"text": "修订正文", "evidence_ids": ["real-cid:0"]}

    result = await coordinator.run(row["id"], decide=decide, revise=revise, guard=lambda: True)
    assert result.state == "checkpoint" and result.value is None and len(attempts) == 1
    saved = coordinator.get(row["id"])
    assert saved["recoveries"] == 1 and saved["binding"] == binding()
    assert saved["original_output"] == "original answer" and saved["owner"] is None
    assert saved["feedback"]["message"] == "引用e99不在本块"
    coordinator.resume(row["id"], binding=binding())
    result = await coordinator.run(row["id"], decide=decide, revise=revise, guard=lambda: True)
    assert result.state == "awaiting_review" and result.value["evidence_ids"] == ["real-cid:0"]
    assert len(attempts) == 2


@pytest.mark.parametrize("action,state", [("wait", "waiting"), ("abandon", "abandoned")])
async def test_agent_can_defer_or_abandon_without_a_rewrite(coordinator, action, state):
    row = begin(coordinator)

    async def decide(row):
        return pick(action)

    async def revise(*args):
        raise AssertionError("No body generation requested")

    result = await coordinator.run(row["id"], decide=decide, revise=revise, guard=lambda: True)
    assert result.state == state
    assert coordinator.get(row["id"])["current_output"] is None


async def test_style_keep_is_allowed_but_cannot_bypass_invalid_structure(coordinator):
    row = begin(coordinator, kind="style_diagnostic")

    async def decide(row):
        return pick("keep")

    async def revise(*args):
        raise AssertionError

    result = await coordinator.run(
        row["id"], decide=decide, revise=revise, guard=lambda: True, original_value="有意重复的角色正文"
    )
    assert result.state == "completed" and result.value == "有意重复的角色正文"
    other = coordinator.begin(
        "comments", "bad-shape", binding(), {"kind": "validation_error", "message": "missing source"}
    )
    result = await coordinator.run(
        other["id"], decide=decide, revise=revise, guard=lambda: True, original_value="source missing"
    )
    saved = coordinator.get(other["id"])
    assert result.state == "checkpoint" and saved["recoveries"] == 1
    assert saved["current_output"] is None


async def test_invalid_revision_keeps_checkpoint_and_explicit_resume_preserves_history(coordinator):
    coordinator.operations.configure({"max_recoveries": 2})
    row = begin(coordinator, parent_round_id="original-parent")

    async def decide(row):
        return pick("revise")

    async def revise(*args):
        raise GenerationFeedback("still invalid", original_output="still invalid raw")

    result = await coordinator.run(
        row["id"], decide=decide, revise=revise, guard=lambda: True, model_scope=nullcontext
    )
    assert result.state == "checkpoint"
    first = coordinator.get(row["id"])
    resumed = coordinator.resume(row["id"], binding=binding(), parent_round_id="new-authorized-parent")
    assert resumed["recoveries"] == 0 and resumed["total_recoveries"] == 1
    assert (
        resumed["revisions"][:-1] == first["revisions"]
        and resumed["parent_round_id"] == "new-authorized-parent"
    )

    async def valid(*args):
        return "valid complete text"

    assert (
        await coordinator.run(
            row["id"], decide=decide, revise=valid, guard=lambda: True, model_scope=nullcontext
        )
    ).value == "valid complete text"


async def test_budget_failure_and_real_material_read_are_explicit_without_losing_binding(coordinator):
    row = begin(coordinator)

    async def decide(row):
        return (
            pick("read_more", "visual")
            if not any(item["phase"] == "read" for item in row["revisions"])
            else pick("revise")
        )

    async def read_more(row):
        return {"frame_id": "real-frame", "cid": "10", "actual_time": 5, "source_version": "new-material"}

    async def revise(row, decision):
        assert any(
            step["context"] and step["context"].get("frame_id") == "real-frame" for step in row["revisions"]
        )
        raise ContinuationCheckpoint("parent model budget exhausted")

    result = await coordinator.run(
        row["id"], decide=decide, revise=revise, guard=lambda: True, read_more={"visual": read_more}
    )
    saved = coordinator.get(row["id"])
    assert result.state == "checkpoint" and saved["binding"] == binding()
    assert saved["feedback"]["kind"] == "capacity" and saved["can_resume"]


async def test_cancel_and_parallel_owner_cannot_start_a_second_generation(coordinator):
    row = begin(coordinator)
    entered, gate = asyncio.Event(), asyncio.Event()

    async def decide(row):
        entered.set()
        await gate.wait()
        return pick("wait")

    async def revise(*args):
        raise AssertionError

    task = asyncio.create_task(coordinator.run(row["id"], decide=decide, revise=revise, guard=lambda: True))
    await entered.wait()
    with pytest.raises(ValueError, match="执行者"):
        await coordinator.run(row["id"], decide=decide, revise=revise, guard=lambda: True)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert coordinator.get(row["id"])["state"] == "cancelled"
    assert coordinator.get(row["id"])["owner"] is None


async def test_unknown_write_is_checkpointed_without_model_or_resubmission(coordinator):
    row = begin(coordinator)
    coordinator._state(
        row["id"], "needs_reconciliation", feedback={"kind": "unknown_write", "message": "timeout"}
    )

    async def forbidden(*args):
        raise AssertionError("Unknown send cannot be revised or sent")

    result = await coordinator.run(row["id"], decide=forbidden, revise=forbidden, guard=lambda: True)
    assert result.state == "needs_reconciliation"
    with pytest.raises(ValueError, match="核对"):
        coordinator.resume(row["id"], binding=binding())
    with pytest.raises(ValueError, match="原始来源"):
        coordinator.begin(
            "comments", "draft-1", binding() | {"account_id": "other"}, {"kind": "validation_error"}
        )


async def test_expired_or_disabled_recovery_stops_before_model(coordinator):
    row = begin(coordinator, deadline=time.time() - 1)

    async def forbidden(*args):
        raise AssertionError

    assert (
        await coordinator.run(row["id"], decide=forbidden, revise=forbidden, guard=lambda: True)
    ).state == "checkpoint"
    coordinator.operations.configure({"max_recoveries": 0})
    other = coordinator.begin("comments", "disabled", binding(), {"kind": "validation_error"})
    assert (
        await coordinator.run(other["id"], decide=forbidden, revise=forbidden, guard=lambda: True)
    ).state == "checkpoint"
    assert coordinator.get(other["id"])["recoveries"] == 0
    assert content_hash({"b": 2, "a": 1}) == content_hash({"a": 1, "b": 2})


def test_default_continuation_has_no_cumulative_call_token_or_implicit_deadline_limit(coordinator):
    row = begin(coordinator)
    assert row["deadline"] is None
    for _ in range(40):
        coordinator.reserve_budget(row["id"], model_calls=1, input_tokens=100_000, output_tokens=8192)
    saved = coordinator.get(row["id"])
    assert saved["budget"] == {"model_calls": 40, "input_tokens": 4_000_000, "output_tokens": 327_680}
    assert saved["limits"] == {"max_model_calls": 0, "max_input_tokens": 0, "max_output_tokens": 0}


async def test_no_deadline_continuation_cancellation_releases_owner_and_heartbeat(coordinator):
    row = begin(coordinator)
    entered = asyncio.Event()

    async def initial(current):
        entered.set()
        await asyncio.Future()

    task = asyncio.create_task(coordinator.run(
        row["id"], initial=initial, decide=None, revise=None, guard=lambda: True
    ))
    await entered.wait()
    assert coordinator.get(row["id"])["owner"]
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    saved = coordinator.get(row["id"])
    assert saved["owner"] is None and saved["lease_until"] is None
    assert saved["state"] == "cancelled" and saved["can_resume"]


@pytest.mark.parametrize("maximum", [None, 8192, 65536])
def test_restart_retires_legacy_factory_totals_and_implicit_deadline_without_erasing_progress(coordinator, maximum):
    row = begin(coordinator)
    limits = {"max_model_calls": 32, "max_input_tokens": 1048576,
              "max_output_tokens": min(2097152, 32 * maximum) if maximum else 65536}
    if maximum:
        limits["generation_max_tokens"] = maximum
    coordinator.store.execute("UPDATE operation_continuation_budgets SET limits=?,budget=? WHERE id=?", (
        json.dumps(limits), json.dumps({"model_calls": 31, "input_tokens": 1_000_000, "output_tokens": 60000}), row["id"]
    ))
    coordinator.store.execute("UPDATE operation_continuations SET deadline=created_at+1800 WHERE id=?", (row["id"],))
    reopened = ContinuationCoordinator(coordinator.store, coordinator.operations)
    saved = reopened.get(row["id"])
    assert saved["deadline"] is None
    assert saved["original_output"] == "original answer"
    assert saved["budget"]["model_calls"] == 31
    reopened.reserve_budget(row["id"], model_calls=20, input_tokens=2_000_000, output_tokens=200000)
    assert reopened.get(row["id"])["budget"]["model_calls"] == 51
    if maximum:
        assert saved["limits"]["generation_max_tokens"] == maximum


def test_restart_keeps_explicit_non_factory_budget_and_deadline(coordinator):
    limits = {"max_model_calls": 2, "max_input_tokens": 3000, "max_output_tokens": 4096}
    deadline = time.time() + 60
    row = begin(coordinator, deadline=deadline, budget_limits=limits)
    reopened = ContinuationCoordinator(coordinator.store, coordinator.operations)
    saved = reopened.get(row["id"])
    assert saved["limits"] == limits and saved["deadline"] == deadline
