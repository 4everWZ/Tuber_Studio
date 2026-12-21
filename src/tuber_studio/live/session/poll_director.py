"""Autonomous live program state: poll preferences, event-driven triggers, pre-play validation, and commitments."""

from __future__ import annotations

import time
from typing import Any, Literal
from uuid import uuid4

from pydantic import Field

from ...core.models import StrictModel

MIN_POLL_TRIGGER_INTERVAL_SECONDS = 12.0
MAX_VOTE_SHIFT_TRIGGERS_PER_POLL = 3
MIN_PLAYABLE_REMAINING_SECONDS = 2.0
MIN_PREPLAY_REMAINING_SECONDS = 1.0
NEAR_DEADLINE_RATIO = 0.25
MAX_COMMITMENT_HISTORY = 16
MAX_VERIFIED_RECEIPTS = 64
POLL_CUE_PLATFORM = "live_poll"
VALID_FULFILLMENT_EVIDENCE_KINDS = frozenset(
    {
        "rundown_segment",
        "plugin_execution",
        "playback_receipt",
        "challenge_completed",
        "operator_manual",
        "min_votes_fallback",
    }
)


class ProgramTopic(StrictModel):
    topic: str = Field(min_length=1, max_length=100)
    angle: str = Field(default="", max_length=180)
    proposed_by: str = Field(default="character", max_length=40)
    started_at: float = Field(default_factory=time.time)


class ProgramChallenge(StrictModel):
    id: str = Field(default_factory=lambda: f"chg-{uuid4().hex[:8]}", min_length=1, max_length=48)
    title: str = Field(min_length=1, max_length=80)
    goal: str = Field(min_length=1, max_length=180)
    target_count: int = Field(default=1, ge=1, le=500)
    progress: int = Field(default=0, ge=0, le=500)
    duration_seconds: float | None = Field(default=None, ge=10.0, le=3600.0)
    commitment_text: str = Field(default="", max_length=160)
    status: Literal["active", "completed", "cancelled"] = "active"
    started_at: float = Field(default_factory=time.time)
    completed_at: float | None = None


class ProgramCommitment(StrictModel):
    id: str = Field(default_factory=lambda: f"cmt-{uuid4().hex[:8]}", min_length=1, max_length=48)
    poll_id: str = Field(min_length=1, max_length=120)
    topic: str = Field(min_length=1, max_length=100)
    winning_option: str = Field(min_length=1, max_length=80)
    commitment_text: str = Field(default="", max_length=160)
    status: Literal["pending", "fulfilled"] = "pending"
    settled_at: float = Field(default_factory=time.time)
    fulfilled_at: float | None = None
    reason: str = Field(default="", max_length=160)
    evidence_kind: str = Field(default="", max_length=48)
    evidence_ref: str = Field(default="", max_length=160)


def _match_option_to_goal(options: list[str], goal_texts: list[str]) -> tuple[str | None, str]:
    """Deterministically find an option aligned with the current session goal or plan steps."""
    joined_goals = [text.strip() for text in goal_texts if text and text.strip()]
    if not joined_goals:
        return None, ""
    for option in options:
        opt_clean = option.strip()
        if not opt_clean:
            continue
        opt_base = opt_clean.split(" ", 1)[0].casefold()
        for goal in joined_goals:
            goal_lower = goal.casefold()
            if opt_clean.casefold() in goal_lower or (len(opt_base) >= 2 and opt_base in goal_lower):
                return option, f"与本场目标「{goal[:60]}」一致"
    return None, ""


class LivePollDirector:
    """Coordinates poll preferences, bounded event-driven triggers, pre-play checks, and commitments."""

    def __init__(
        self,
        *,
        min_trigger_interval_seconds: float = MIN_POLL_TRIGGER_INTERVAL_SECONDS,
        max_vote_shift_triggers: int = MAX_VOTE_SHIFT_TRIGGERS_PER_POLL,
    ) -> None:
        self.min_trigger_interval_seconds = max(0.5, float(min_trigger_interval_seconds))
        self.max_vote_shift_triggers = max(1, int(max_vote_shift_triggers))
        self.active_topic: ProgramTopic | None = None
        self.active_challenge: ProgramChallenge | None = None
        self.commitments: list[ProgramCommitment] = []
        self._poll_state: dict[str, dict[str, Any]] = {}
        self._verified_receipts: dict[str, dict[str, Any]] = {}

    def reset(self) -> None:
        self.active_topic = None
        self.active_challenge = None
        self.commitments.clear()
        self._poll_state.clear()
        self._verified_receipts.clear()

    def set_topic(self, topic: str, *, angle: str = "", proposed_by: str = "character") -> ProgramTopic:
        item = ProgramTopic(topic=topic.strip(), angle=angle.strip(), proposed_by=proposed_by)
        self.active_topic = item
        return item

    def start_challenge(
        self,
        title: str,
        goal: str,
        *,
        target_count: int = 1,
        duration_seconds: float | None = None,
        commitment_text: str = "",
    ) -> ProgramChallenge:
        if self.active_challenge is not None and self.active_challenge.status == "active":
            raise ValueError("当前已有进行中的互动挑战，请先完成或结束")
        challenge = ProgramChallenge(
            title=title.strip(),
            goal=goal.strip(),
            target_count=int(target_count),
            duration_seconds=duration_seconds,
            commitment_text=commitment_text.strip(),
        )
        self.active_challenge = challenge
        return challenge

    def complete_challenge(self, *, status: Literal["completed", "cancelled"] = "completed") -> ProgramChallenge | None:
        if self.active_challenge is None:
            return None
        self.active_challenge = self.active_challenge.model_copy(
            update={"status": status, "completed_at": time.time()}
        )
        return self.active_challenge

    def pending_commitments(self) -> list[ProgramCommitment]:
        return [item for item in self.commitments if item.status == "pending"]

    def require_no_unfulfilled_commitment(self) -> None:
        pending = self.pending_commitments()
        if pending:
            latest = pending[-1]
            raise ValueError(
                f"上一轮投票承诺「{latest.winning_option}」尚未履行，不能通过重投作废"
            )

    def register_poll(
        self,
        poll_public: dict[str, Any],
        *,
        preferred_option: str | None = None,
        preference_reason: str | None = None,
        commitment_text: str | None = None,
        require_commitment: bool = False,
        proposer: str = "operator",
        now_mono: float | None = None,
    ) -> dict[str, Any]:
        poll_id = str(poll_public["id"])
        options = list(poll_public.get("options") or ())
        resolved_pref = preferred_option if preferred_option in options else None
        state = {
            "poll_id": poll_id,
            "topic": str(poll_public.get("topic") or ""),
            "options": options,
            "duration": float(poll_public.get("duration") or 60.0),
            "preferred_option": resolved_pref,
            "preference_reason": str(preference_reason or "").strip(),
            "commitment_text": str(commitment_text or "").strip(),
            "require_commitment": bool(require_commitment or bool(commitment_text)),
            "proposer": str(proposer or "operator"),
            "last_counts": dict.fromkeys(options, 0),
            "last_leader": None,
            "last_is_tied": False,
            "last_total_votes": 0,
            "last_trigger_at": 0.0,
            "near_deadline_triggered": False,
            "vote_shift_count": 0,
            "seq": 0,
            "registered_at_mono": float(time.monotonic() if now_mono is None else now_mono),
        }
        self._poll_state[poll_id] = state
        return state

    def _ensure_poll_state(self, poll: dict[str, Any], now_mono: float) -> dict[str, Any]:
        poll_id = str(poll["id"])
        existing = self._poll_state.get(poll_id)
        if existing is not None:
            return existing
        return self.register_poll(
            poll,
            preferred_option=poll.get("preferred_option"),
            preference_reason=poll.get("preference_reason"),
            commitment_text=poll.get("commitment_text"),
            require_commitment=bool(poll.get("require_commitment")),
            proposer=str(poll.get("proposer") or "operator"),
            now_mono=now_mono,
        )

    def on_poll_settled(
        self,
        result: dict[str, Any] | None,
        *,
        fulfilled: bool = False,
        reason: str = "",
    ) -> ProgramCommitment | None:
        if not isinstance(result, dict) or not result.get("id"):
            return None
        poll_id = str(result["id"])
        tracked = self._poll_state.pop(poll_id, None) or {}
        winner = result.get("winner")
        total_votes = int(result.get("total_votes") or 0)
        if not winner or total_votes <= 0:
            return None

        require_commitment = bool(
            tracked.get("require_commitment")
            or result.get("require_commitment")
            or tracked.get("commitment_text")
            or result.get("commitment_text")
            or (not fulfilled and reason)
        )
        if not require_commitment:
            return None

        for idx, existing in enumerate(self.commitments):
            if existing.poll_id == poll_id:
                if fulfilled and existing.status != "fulfilled":
                    updated = existing.model_copy(
                        update={"status": "fulfilled", "fulfilled_at": time.time(), "reason": reason or existing.reason}
                    )
                    self.commitments[idx] = updated
                    return updated
                return existing

        now_ts = time.time()
        commitment = ProgramCommitment(
            poll_id=poll_id,
            topic=str(result.get("topic") or tracked.get("topic") or "直播间投票"),
            winning_option=str(winner),
            commitment_text=str(tracked.get("commitment_text") or result.get("commitment_text") or "").strip(),
            status="fulfilled" if fulfilled else "pending",
            settled_at=now_ts,
            fulfilled_at=now_ts if fulfilled else None,
            reason=str(reason or ""),
        )
        self.commitments.append(commitment)
        if len(self.commitments) > MAX_COMMITMENT_HISTORY:
            self.commitments = self.commitments[-MAX_COMMITMENT_HISTORY:]
        return commitment

    def record_action_receipt(
        self,
        plugin_id: str,
        action: str,
        *,
        ref_id: str | None = None,
        label: str = "",
        summary: str = "",
        auto_fulfill: bool = True,
    ) -> dict[str, Any]:
        """Record a real executed plugin action receipt and fulfill any matching commitment."""
        receipt_id = str(ref_id or f"plugin:{plugin_id}:{action}:{uuid4().hex[:8]}")[:160]
        receipt = {
            "receipt_id": receipt_id,
            "kind": "plugin_execution",
            "plugin_id": str(plugin_id),
            "action": str(action),
            "label": str(label or plugin_id),
            "summary": str(summary or label or f"{plugin_id}.{action}"),
            "at": time.time(),
        }
        self._verified_receipts[receipt_id] = receipt
        if len(self._verified_receipts) > MAX_VERIFIED_RECEIPTS:
            self._verified_receipts.pop(next(iter(self._verified_receipts)))

        if auto_fulfill:
            haystack = f"{plugin_id} {action} {label} {summary}".casefold()
            for item in list(self.pending_commitments()):
                opt = item.winning_option.strip().casefold()
                opt_base = opt.split(" ", 1)[0]
                if (opt and opt in haystack) or (len(opt_base) >= 2 and opt_base in haystack):
                    self.fulfill_commitment(
                        commitment_id=item.id,
                        evidence_kind="plugin_execution",
                        evidence_ref=receipt_id,
                        note=f"已由插件 {label or plugin_id} 实际执行({action})兑现",
                    )
        return receipt

    def record_playback_receipt(
        self,
        job_id: str,
        *,
        event_type: str = "song",
        summary: str = "",
        auto_fulfill: bool = True,
    ) -> dict[str, Any]:
        """Record an overlay-confirmed completed playback receipt."""
        receipt_id = str(job_id).strip()[:160]
        receipt = {
            "receipt_id": receipt_id,
            "kind": "playback_receipt",
            "event_type": str(event_type),
            "summary": str(summary or ""),
            "at": time.time(),
        }
        self._verified_receipts[receipt_id] = receipt
        if len(self._verified_receipts) > MAX_VERIFIED_RECEIPTS:
            self._verified_receipts.pop(next(iter(self._verified_receipts)))
        if auto_fulfill and summary:
            haystack = f"{event_type} {summary}".casefold()
            for item in list(self.pending_commitments()):
                opt = item.winning_option.strip().casefold()
                opt_base = opt.split(" ", 1)[0]
                if (opt and opt in haystack) or (len(opt_base) >= 2 and opt_base in haystack):
                    self.fulfill_commitment(
                        commitment_id=item.id,
                        evidence_kind="playback_receipt",
                        evidence_ref=receipt_id,
                        note=f"已由完整播完回执({summary})兑现",
                    )
        return receipt

    def has_verified_receipt(self, ref_id: str, *, kind: str | None = None) -> bool:
        rec = self._verified_receipts.get(str(ref_id or "").strip())
        if rec is None:
            return False
        return kind is None or rec.get("kind") == kind

    def fulfill_commitment(
        self,
        *,
        commitment_id: str | None = None,
        poll_id: str | None = None,
        evidence_kind: str = "",
        evidence_ref: str = "",
        note: str = "",
    ) -> ProgramCommitment | None:
        clean_kind = str(evidence_kind or "").strip()
        clean_ref = str(evidence_ref or "").strip()[:160]
        if clean_kind not in VALID_FULFILLMENT_EVIDENCE_KINDS or not clean_ref:
            raise ValueError("兑现承诺必须绑定可核验的实际节目/插件结果或人工确认作用域")
        for idx in range(len(self.commitments) - 1, -1, -1):
            item = self.commitments[idx]
            if item.status != "pending":
                continue
            if commitment_id and item.id != commitment_id:
                continue
            if poll_id and item.poll_id != poll_id:
                continue
            updated = item.model_copy(
                update={
                    "status": "fulfilled",
                    "fulfilled_at": time.time(),
                    "reason": note.strip() or item.reason or f"已凭 {clean_kind} 兑现",
                    "evidence_kind": clean_kind,
                    "evidence_ref": clean_ref,
                }
            )
            self.commitments[idx] = updated
            return updated
        return None

    def build_preference_context(self, session: Any, poll: dict[str, Any]) -> dict[str, Any]:
        """Build character-agnostic poll preference context grounded in session goal & situation."""
        poll_id = str(poll.get("id") or "")
        tracked = self._poll_state.get(poll_id) or {}
        brief = getattr(getattr(session, "cognitive_brain", None), "brief", None)
        active_goal = str(getattr(brief, "active_goal", "") or "").strip()
        plan_steps = list(getattr(brief, "plan_steps", ()) or ())
        emotional_stance = str(getattr(brief, "emotional_stance", "") or "natural").strip()

        rundown = getattr(session, "rundown", None)
        rundown_seg = getattr(rundown, "active_segment", None) if rundown is not None else None
        seg_title = str((rundown_seg or {}).get("title") or "").strip()
        next_seg = rundown.state().get("next_segment") if rundown is not None and hasattr(rundown, "state") else None
        next_title = str((next_seg or {}).get("title") or "").strip()

        char = getattr(getattr(session, "runtime", None), "character", None) or {}
        char_name = str(char.get("display_name") or char.get("name") or "主播")
        cold = getattr(session, "cold_director", None)
        cold_tier = cold.current_tier() if cold is not None and hasattr(cold, "current_tier") else 0

        options = list(poll.get("options") or ())
        preferred_option = tracked.get("preferred_option") or poll.get("preferred_option")
        preference_reason = str(tracked.get("preference_reason") or poll.get("preference_reason") or "").strip()
        if not preferred_option:
            goal_sources = [active_goal, *plan_steps, next_title]
            preferred_option, derived_reason = _match_option_to_goal(options, goal_sources)
            if preferred_option and not preference_reason:
                preference_reason = derived_reason

        return {
            "poll_id": poll_id,
            "topic": str(poll.get("topic") or ""),
            "options": options,
            "counts": dict(poll.get("counts") or {}),
            "total_votes": int(poll.get("total_votes") or 0),
            "leader": poll.get("leader"),
            "leaders": list(poll.get("leaders") or ()),
            "is_tied": bool(poll.get("is_tied")),
            "margin": int(poll.get("margin") or 0),
            "remaining_seconds": float(poll.get("remaining_seconds") or 0.0),
            "preferred_option": preferred_option,
            "preference_reason": preference_reason,
            "session_goal": {
                "active_goal": active_goal,
                "plan_steps": plan_steps[:4],
                "current_segment": seg_title,
                "next_segment": next_title,
            },
            "character_situation": {
                "character_name": char_name,
                "emotional_stance": emotional_stance,
                "cold_tier": cold_tier,
                "overtime_active": bool(getattr(getattr(session, "overtime_theater", None), "active", False)),
            },
            "guidance": "投票偏好应来自本场目标和角色当下处境；按实际票数说话，不可编造票数或推翻结算结果。",
        }

    def evaluate_poll_trigger(
        self,
        session: Any,
        *,
        now_mono: float | None = None,
    ) -> dict[str, Any] | None:
        """Emit at most one bounded cue on vote shifts or near-deadline; never calls LLM per second."""
        if getattr(session, "state", None) != "live" or getattr(session, "muted", False):
            return None
        poll = session.activity_filter.public_poll()
        if poll is None:
            return None

        now_m = float(time.monotonic() if now_mono is None else now_mono)
        st = self._ensure_poll_state(poll, now_m)
        remaining = float(poll.get("remaining_seconds") or 0.0)
        duration = float(poll.get("duration") or st["duration"] or 60.0)
        counts = dict(poll.get("counts") or {})
        total = int(poll.get("total_votes") or 0)
        leader = poll.get("leader")
        is_tied = bool(poll.get("is_tied"))

        if remaining <= MIN_PLAYABLE_REMAINING_SECONDS:
            st["last_counts"] = counts
            st["last_leader"] = leader
            st["last_is_tied"] = is_tied
            st["last_total_votes"] = total
            return None

        near_window = min(15.0, max(5.0, duration * NEAR_DEADLINE_RATIO))
        cooldown_ready = st["last_trigger_at"] == 0.0 or (now_m - st["last_trigger_at"]) >= self.min_trigger_interval_seconds
        votes_grew = total > st["last_total_votes"]
        situation_changed = st["last_total_votes"] > 0 and (
            leader != st["last_leader"] or is_tied != st["last_is_tied"]
        )

        trigger_kind: str | None = None
        if votes_grew and situation_changed and st["vote_shift_count"] < self.max_vote_shift_triggers and cooldown_ready:
            trigger_kind = "lead_flip"
            st["vote_shift_count"] += 1
        elif not st["near_deadline_triggered"] and remaining <= near_window:
            trigger_kind = "near_deadline"
            st["near_deadline_triggered"] = True
        elif (
            votes_grew
            and total >= 2
            and st["vote_shift_count"] == 0
            and cooldown_ready
        ):
            trigger_kind = "vote_shift"
            st["vote_shift_count"] += 1

        st["last_counts"] = counts
        st["last_leader"] = leader
        st["last_is_tied"] = is_tied
        st["last_total_votes"] = total

        if trigger_kind is None:
            return None

        st["last_trigger_at"] = now_m
        st["seq"] += 1
        preference = self.build_preference_context(session, poll)
        return {
            "poll_id": str(poll["id"]),
            "topic": str(poll.get("topic") or ""),
            "trigger_kind": trigger_kind,
            "seq": st["seq"],
            "leader": leader,
            "leaders": list(poll.get("leaders") or ()),
            "is_tied": is_tied,
            "counts": counts,
            "total_votes": total,
            "remaining_seconds": remaining,
            "preference": preference,
        }

    @staticmethod
    def validate_poll_cue_freshness(session: Any, event: dict[str, Any]) -> tuple[bool, str]:
        """Re-check active poll remaining time and situation right before synthesis/playback."""
        meta = event.get("metadata") if isinstance(event, dict) else None
        if not isinstance(meta, dict):
            return True, ""
        cue = meta.get("_live_poll_cue")
        if not isinstance(cue, dict):
            return True, ""
        if getattr(session, "state", None) != "live":
            return False, "直播状态已变更，过期投票口播已丢弃"
        poll = session.activity_filter.public_poll()
        if poll is None or str(poll.get("id")) != str(cue.get("poll_id")):
            return False, "投票已结束或已变更，过期口播已丢弃"
        if float(poll.get("remaining_seconds") or 0.0) <= MIN_PREPLAY_REMAINING_SECONDS:
            return False, "投票剩余时间不足，过期口播已丢弃"
        if poll.get("leader") != cue.get("leader") or bool(poll.get("is_tied")) != bool(cue.get("is_tied")):
            return False, "投票局势已翻盘，过期口播已丢弃"
        return True, ""

    def snapshot(self, session: Any | None = None) -> dict[str, Any]:
        poll = session.activity_filter.public_poll() if session is not None else None
        return {
            "active_topic": self.active_topic.model_dump() if self.active_topic else None,
            "active_challenge": self.active_challenge.model_dump() if self.active_challenge else None,
            "pending_commitments": [item.model_dump() for item in self.pending_commitments()],
            "active_poll_preference": (
                self.build_preference_context(session, poll)
                if session is not None and poll is not None
                else None
            ),
        }
