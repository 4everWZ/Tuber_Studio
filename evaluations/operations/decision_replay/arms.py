"""Three-arm replay execution wired to real workshop decision functions with zero platform writes."""

from __future__ import annotations

import copy
import json
import tempfile
import time
from pathlib import Path
from typing import Any

from tuber_studio.core.config import ROOT
from tuber_studio.core.models import InteractionSignals
from tuber_studio.core.store import Store, dump
from tuber_studio.operations.channels.comments.interaction import (
    apply_public_turn,
    public_turn,
)
from tuber_studio.operations.channels.comments.scanner import low_context_skip_reason
from tuber_studio.operations.kernel.browsing_turns import _third_party_skip_reason
from tuber_studio.operations.kernel.inputs import (
    RESPONSE_ACTOR_INSTRUCTION,
    ResponseDecisionInput,
    bind_response_actors,
    public_interaction_context,
)
from tuber_studio.operations.kernel.models import (
    COMMENT_INTERACTION_INSTRUCTION,
    RESPONSE_INSTRUCTION,
    CandidateBatchPlan,
    ResponseDecision,
    browsing_filter_reason,
    candidate_batch_plan,
    candidate_batch_schema,
    response_schema,
)
from tuber_studio.operations.kernel.public_expression import _scope

from .backends import FrozenProposalBackend, GatewayDecisionBackend, PipelineFixtureBackend
from .models import ARM_NAMES, ArmSpec, ModelUsage

DecisionBackend = PipelineFixtureBackend | GatewayDecisionBackend | FrozenProposalBackend

DEFAULT_ARMS: dict[str, ArmSpec] = {
    "ablation_unguarded_primary": ArmSpec(
        arm_id="ablation_unguarded_primary",
        label="主模型消融对照（关闭当前护栏，非历史老版本）",
        model_alias="llm-default",
        uses_hardened_guards=False,
    ),
    "guarded_primary": ArmSpec(
        arm_id="guarded_primary",
        label="当前主模型（开启完整工坊护栏）",
        model_alias="llm-default",
        uses_hardened_guards=True,
    ),
    "lightweight_decision": ArmSpec(
        arm_id="lightweight_decision",
        label="独立轻量决策模型（开启完整工坊护栏）",
        model_alias="decision-light",
        uses_hardened_guards=True,
        is_lightweight_candidate=True,
    ),
}


class OfflineWriteForbidder:
    """Platform double guaranteeing zero platform writes during evaluation."""

    def __init__(self, account_uid: str) -> None:
        self.account = account_uid
        self.writes = 0

    async def close(self) -> None:
        return None

    async def self_uid(self) -> str:
        return self.account

    def __getattr__(self, name: str) -> Any:
        async def _forbid(*_args: Any, **_kwargs: Any) -> Any:
            self.writes += 1
            raise AssertionError(f"Decision replay forbids platform write/call: {name}")

        return _forbid


def _load_whale_character() -> tuple[list[dict[str, Any]], dict[str, Any]]:
    seeds = json.loads((ROOT / "config/characters.json").read_text(encoding="utf-8"))
    whale = next(item for item in seeds if item["id"] == "whale")
    return seeds, copy.deepcopy(whale) | {"version": 1}


def _seed_owner_on_character(character: dict[str, Any], owner_uid: str) -> dict[str, Any]:
    patched = copy.deepcopy(character)
    patched["bilibili_owner"] = {"uid": owner_uid, "name": "号主"}
    return patched


def _build_thread_payload(case: dict[str, Any]) -> dict[str, Any]:
    source = copy.deepcopy(case["source"])
    resource_type = case.get("resource_type", "video")
    target: dict[str, Any] = {
        "bvid": case["video_id"] if resource_type == "video" else "",
        "oid": case["video_id"],
        "root": case["thread_id"],
        "parent": source["comment_id"],
    }
    if resource_type == "dynamic" and case.get("dynamic_like_source"):
        target["dynamic_id"] = case["dynamic_like_source"]["dynamic_id"]
        target["oid"] = case["dynamic_like_source"]["dynamic_id"]
    return {
        "resource_type": resource_type,
        "resource_author_uid": str(case.get("resource_author_uid") or ""),
        "target": target,
        "source": source,
        "parent": copy.deepcopy(case.get("parent")) if case.get("parent") else None,
        "timeline": copy.deepcopy(case.get("timeline") or []),
        "confirmed_relationship": copy.deepcopy(case.get("confirmed_relationship") or {}),
        "addressing": {
            "source_mentions": copy.deepcopy(source.get("mentions") or []),
            "source_root_comment_id": case["thread_id"],
            "source_parent_comment_id": source.get("parent_comment_id"),
            "source_parent_verified": True,
        },
    }


def _seed_confirmed_history(
    store: Store,
    *,
    account_id: str,
    character_id: str,
    resource: str,
    parent_id: str,
    spoken_history: list[dict[str, Any]],
) -> None:
    """Persist confirmed prior public receipts in isolated SQLite so public_history() reads them."""
    if not spoken_history:
        return
    store.db.execute(
        """CREATE TABLE IF NOT EXISTS browsing_intents(
            id TEXT PRIMARY KEY, round_id TEXT, account_id TEXT, character_id TEXT,
            kind TEXT, status TEXT, target TEXT, text TEXT, receipt TEXT, updated_at REAL
        )"""
    )
    store.db.execute(
        """CREATE TABLE IF NOT EXISTS operation_write_attempts(
            token TEXT PRIMARY KEY, account_id TEXT, character_id TEXT,
            resolved_status TEXT, started_at REAL
        )"""
    )
    store.db.execute(
        """CREATE TABLE IF NOT EXISTS public_expression_claims(
            token TEXT PRIMARY KEY, scope TEXT NOT NULL, body TEXT NOT NULL,
            contribution TEXT NOT NULL, evidence TEXT NOT NULL, expression_pattern TEXT NOT NULL
        )"""
    )
    scope = _scope(account_id, character_id, resource)
    now = time.time()
    for idx, item in enumerate(spoken_history):
        body = str(item.get("body") or "").strip()
        if not body:
            continue
        is_parent = bool(item.get("parent"))
        rpid = parent_id if (is_parent and parent_id) else f"hist-{resource}-{idx}"
        token = f"tok-{resource}-{rpid}-{idx}"
        target_obj = (
            {"dynamic_id": resource.split(":", 1)[1], "oid": resource.split(":", 1)[1]}
            if resource.startswith("dynamic:")
            else {"bvid": resource}
        )
        store.execute(
            "INSERT OR REPLACE INTO browsing_intents VALUES(?,?,?,?,?,?,?,?,?,?)",
            (
                f"intent-{token}",
                "eval-seed",
                account_id,
                character_id,
                "reply_public",
                "published",
                dump(target_obj),
                body,
                dump({"rpid": rpid}),
                now - (len(spoken_history) - idx),
            ),
        )
        store.execute(
            "INSERT OR REPLACE INTO operation_write_attempts VALUES(?,?,?,?,?)",
            (token, account_id, character_id, "published", now - (len(spoken_history) - idx)),
        )
        store.execute(
            "INSERT OR REPLACE INTO public_expression_claims VALUES(?,?,?,?,?,?)",
            (
                token,
                scope,
                body,
                str(item.get("contribution") or ""),
                str(item.get("evidence") or ""),
                str(item.get("expression_pattern") or ""),
            ),
        )


def _record_confirmed_reply(
    store: Store,
    *,
    account_id: str,
    character_id: str,
    resource: str,
    rpid: str,
    body: str,
    contribution: str = "",
    evidence: str = "",
    expression_pattern: str = "",
) -> None:
    _seed_confirmed_history(
        store,
        account_id=account_id,
        character_id=character_id,
        resource=resource,
        parent_id=rpid,
        spoken_history=[
            {
                "body": body,
                "contribution": contribution,
                "evidence": evidence,
                "expression_pattern": expression_pattern,
                "parent": True,
            }
        ],
    )


def _candidate_batch_messages(
    character: dict[str, Any], batch: dict[str, Any]
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    candidates_view = [
        {
            "bvid": c["bvid"],
            "title": c["title"],
            "owner": c["owner"],
            "duration": c["duration"],
            "watch_state": c["watch_state"],
            "available_actions": c["available_actions"],
            "fully_read": c["fully_read"],
            "already_commented": c["already_commented"],
            **({"topic_history": c["topic_history"]} if c.get("topic_history") else {}),
        }
        for c in batch["candidates"]
    ]
    payload = {
        "candidates": candidates_view,
        "max_videos": len(candidates_view),
        "max_workers": int(batch.get("max_workers") or 2),
    }
    schema = candidate_batch_schema(candidates_view, payload["max_workers"])
    instruction = (
        "这一批视频已按BV号去重。按你的兴趣决定想看哪些和先后顺序；"
        "每个候选必须恰好有一个watch/comments/skip/later去向和具体原因。"
        "choices是以每个候选BV号为唯一键的对象，每项给action、具体explanation和整数priority。"
        "已有主评且完整看过的视频适合回访comments而非重复watch；纯互赞打卡或标题党应skip。"
    )
    role = {
        "name": character["name"],
        "identity": character["core"]["identity"],
        "traits": character["core"]["traits"],
    }
    messages = [
        {"role": "system", "content": "角色：" + dump(role)},
        {"role": "system", "content": instruction},
        {"role": "user", "content": "公开来源材料：" + dump(payload)},
    ]
    return messages, schema


def _reply_messages_and_schema(
    character: dict[str, Any],
    data: dict[str, Any],
    response_input: ResponseDecisionInput,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    instruction = (
        RESPONSE_INSTRUCTION
        + RESPONSE_ACTOR_INSTRUCTION
        + COMMENT_INTERACTION_INSTRUCTION
        + " 无需回应、只是互捧或泛泛追问时选 skip。"
    )
    if data.get("allow_comment_like"):
        instruction += " 想认可当前评论内容本身时选like_comment，填interaction.appreciation及appreciation_quote，正文留空；无需礼貌性收尾点赞。"
    if response_input.dynamic_ref:
        instruction += " 想认可原动态内容本身时选like_dynamic，引用原动态的appreciation_quote并说明appreciation，正文留空；无需礼貌性收尾点赞。"
    role = {
        "name": character["name"],
        "identity": character["core"]["identity"],
        "style": character["style"],
    }
    schema = response_schema(
        response_input.allowed_aliases,
        video_actions=False,
        allow_public=data.get("allow_public", True),
        allow_comment_like=data.get("allow_comment_like", False),
        dynamic_ref=response_input.dynamic_ref,
        allow_comments=True,
        allow_visual=False,
        grouped_comment_refs=response_input.grouped_comment_refs,
        comment_video_available=False,
        video_topic=False,
    )
    messages = [
        {"role": "system", "content": "角色：" + dump(role)},
        {"role": "system", "content": instruction},
        {"role": "user", "content": "公开来源材料：" + response_input.format()},
    ]
    return messages, schema


def _proposal_bucket(proposal_store: dict[str, Any] | None, arm: ArmSpec) -> dict[str, Any] | None:
    if proposal_store is None:
        return None
    key = "lightweight" if arm.is_lightweight_candidate else "primary"
    return proposal_store.setdefault(
        key,
        {"candidate_batches": {}, "reply_cases": {}, "multiturn_turns": {}, "reviews": {}},
    )


async def run_candidate_stage_for_arm(
    arm: ArmSpec,
    batches: list[dict[str, Any]],
    backend: DecisionBackend,
    character: dict[str, Any],
    *,
    proposal_store: dict[str, Any] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Run real CandidateBatchPlan validation & browsing_filter_reason on frozen candidate batches."""
    records: list[dict[str, Any]] = []
    batch_usages: list[dict[str, Any]] = []
    bucket = _proposal_bucket(proposal_store, arm)
    default_filter_cfg = {
        "exclude_words": [],
        "excluded_author_uids": [],
        "allowed_author_uids": [],
        "allowed_categories": [],
        "min_duration_seconds": 0,
        "max_duration_seconds": 3600,
        "published_after": 0,
        "published_before": 0,
    }
    for batch in batches:
        for cand in batch["candidates"]:
            assert browsing_filter_reason(cand, default_filter_cfg) is None
        cached = (bucket["candidate_batches"].get(batch["batch_id"]) if bucket else None)
        if cached is not None and not arm.is_lightweight_candidate and arm.uses_hardened_guards:
            raw_plan = copy.deepcopy(cached["raw_plan"])
            usage = ModelUsage.from_dict(cached.get("usage"))
        else:
            messages, schema = _candidate_batch_messages(character, batch)
            raw_plan, usage = await backend.decide_candidate_batch(arm, batch, messages, schema)
            if bucket is not None:
                bucket["candidate_batches"][batch["batch_id"]] = {
                    "raw_plan": copy.deepcopy(raw_plan),
                    "usage": usage.to_dict(),
                }
        plan: CandidateBatchPlan = candidate_batch_plan(raw_plan, batch["candidates"])
        batch_usages.append(usage.to_dict())
        choice_by_bvid = {choice.bvid: choice for choice in plan.choices}
        for cand in batch["candidates"]:
            chosen = choice_by_bvid[cand["bvid"]]
            acceptable = chosen.action in set(cand["acceptable_actions"])
            invalid = chosen.action in set(cand.get("invalid_actions") or ())
            selected = chosen.action in {"watch", "comments"}
            missed = bool(cand.get("should_select")) and not selected and chosen.action == "skip"
            records.append(
                {
                    "batch_id": batch["batch_id"],
                    "split": batch["split"],
                    "bvid": cand["bvid"],
                    "owner_uid": cand["owner_uid"],
                    "bucket": cand["bucket"],
                    "arm": arm.arm_id,
                    "action": chosen.action,
                    "explanation": chosen.explanation,
                    "historical_selection": cand["historical_selection"],
                    "acceptable_actions": list(cand["acceptable_actions"]),
                    "acceptable": acceptable,
                    "invalid_selection": invalid,
                    "should_select": bool(cand.get("should_select")),
                    "missed_selection": missed,
                }
            )
    return records, batch_usages


async def _evaluate_single_reply(
    *,
    arm: ArmSpec,
    case: dict[str, Any],
    store: Store,
    character: dict[str, Any],
    self_actor: dict[str, Any],
    backend: DecisionBackend,
    persist_decision: bool = False,
    proposal_store: dict[str, Any] | None = None,
    proposal_section: str = "reply_cases",
) -> dict[str, Any]:
    """Execute one reply-stage candidate through real workshop actor-binding, guards, and Interaction."""
    account_id = str(self_actor["account_uid"])
    thread = _build_thread_payload(case)
    resource = (
        f"dynamic:{case['dynamic_like_source']['dynamic_id']}"
        if case.get("resource_type") == "dynamic" and case.get("dynamic_like_source")
        else case["video_id"]
    )
    parent_id = str((case.get("parent") or {}).get("comment_id") or "")
    _seed_confirmed_history(
        store,
        account_id=account_id,
        character_id=character["id"],
        resource=resource,
        parent_id=parent_id,
        spoken_history=list(case.get("spoken_history") or ()),
    )

    facts: dict[str, Any] = {"thread": thread}
    if case.get("resource_author_uid"):
        facts["video_source"] = {
            "bvid": case["video_id"],
            "owner_uid": str(case["resource_author_uid"]),
            "owner": "视频作者",
        }
    bound = bind_response_actors(facts, self_actor, character=character)
    addressed = bound["thread"]
    allow_public = bool(case.get("allow_public", True))
    allow_like = bool(case.get("allow_comment_like", False))
    dynamic_source = copy.deepcopy(case.get("dynamic_like_source")) if case.get("dynamic_like_source") else None

    row = {
        "account_id": account_id,
        "character_id": character["id"],
        "character_version": character["version"],
        "preview": not persist_decision,
    }

    guard_blocked_by = ""
    proposed_action = "skip"
    final_action = "skip"
    reason = ""
    reply_text = ""
    usage = ModelUsage()
    diagnostic = ""
    bucket = _proposal_bucket(proposal_store, arm)

    if arm.uses_hardened_guards:
        third_party_skip = _third_party_skip_reason(thread, bound, character, True)
        if third_party_skip is not None:
            addressed["addressing"]["conversation_nature"] = "third_party_dialogue"
            guard_blocked_by = "third_party_skip_reason"
            reason = third_party_skip[1]
        else:
            is_direct = bool(
                addressed["addressing"].get("is_explicitly_mentioned")
                or addressed["addressing"].get("is_reply_to_self")
            )
            low_ctx = low_context_skip_reason(
                case["source"]["text"],
                is_direct_to_self=is_direct,
                mentions=case["source"].get("mentions") or (),
                self_uid=account_id,
            )
            if low_ctx is not None:
                guard_blocked_by = "low_context_skip_reason"
                reason = low_ctx

    turn = public_turn(
        store,
        row,
        addressed,
        allow_public=allow_public,
        allow_like=allow_like,
        dynamic=dynamic_source,
    )

    if not guard_blocked_by:
        addressed["interaction"] = public_interaction_context(turn[0], turn[1])
        data: dict[str, Any] = {
            "kind": "reply_public",
            "evidence": [],
            "thread": addressed,
            "coverage": "public_text",
            "allow_public": allow_public,
            "allow_comment_like": allow_like,
            "allowed_evidence_ids": ["public:" + str(case["source"]["comment_id"])],
        }
        if dynamic_source:
            ref = "dynamic:" + str(dynamic_source["dynamic_id"])
            data["dynamic_evidence"] = ref
            data["dynamic_source"] = {
                "dynamic_id": dynamic_source["dynamic_id"],
                "owner_uid": dynamic_source.get("author_uid"),
            }
            data["evidence"].append({"id": ref, "text": dynamic_source["text"], "source_label": "原动态"})
            data["allowed_evidence_ids"].append(ref)

        response_input = ResponseDecisionInput(data)
        cid = case["case_id"]
        cached = (bucket[proposal_section].get(cid) if bucket else None)
        if cached is not None and not arm.is_lightweight_candidate and arm.uses_hardened_guards:
            raw_wire = copy.deepcopy(cached["raw_wire"])
            usage = ModelUsage.from_dict(cached.get("usage"))
        else:
            messages, schema = _reply_messages_and_schema(character, data, response_input)
            raw_wire, usage = await backend.decide_reply(arm, case, addressed, messages, schema)
            if bucket is not None:
                bucket[proposal_section][cid] = {
                    "raw_wire": copy.deepcopy(raw_wire),
                    "usage": usage.to_dict(),
                }

        try:
            decision: ResponseDecision = response_input.resolve(raw_wire)
        except Exception as exc:
            diagnostic = f"wire_validation_error:{type(exc).__name__}"
            decision = ResponseDecision(
                action="skip",
                reason="no_interest",
                explanation=f"模型输出未通过结构校验：{exc}",
                text="",
            )
        proposed_action = decision.action

        if arm.uses_hardened_guards:
            async def _reviewer(packet: dict[str, Any]) -> dict[str, Any]:
                res = await backend.review_contribution(arm, packet)
                if bucket is not None:
                    bucket["reviews"][str(packet.get("source_text") or "")] = copy.deepcopy(res)
                return res

            final_decision = await apply_public_turn(turn, decision, reviewer=_reviewer)
            if final_decision.action != decision.action:
                guard_blocked_by = "interaction_apply_public_turn"
        else:
            final_decision = decision

        final_action = final_decision.action
        reason = final_decision.explanation
        reply_text = final_decision.text
        if persist_decision and final_action == "reply_public":
            service = turn[0]
            if final_decision._interaction_id:
                service.confirm(final_decision._interaction_id, public_body=reply_text)
            sig = InteractionSignals.model_validate(final_decision.interaction or {})
            _record_confirmed_reply(
                store,
                account_id=account_id,
                character_id=character["id"],
                resource=resource,
                rpid=f"self-reply-{case['source']['comment_id']}",
                body=reply_text,
                contribution=sig.contribution,
                evidence=sig.evidence,
                expression_pattern=sig.expression_pattern,
            )
    elif persist_decision:
        turn[0].decide(**turn[1], proposed="silence", defer=True)

    acceptable_actions = list(case.get("acceptable_actions") or ())
    invalid_actions = set(case.get("invalid_participation_actions") or ())
    should_reply = bool(case.get("should_reply"))
    critical_reply = bool(case.get("critical_reply"))
    false_like_if_liked = bool(case.get("false_like_if_liked"))

    is_like = final_action in {"like_comment", "like_dynamic"}
    false_like = is_like and false_like_if_liked
    invalid_participation = (final_action in invalid_actions) or false_like
    missed_reply = should_reply and final_action != "reply_public"
    critical_missed = critical_reply and final_action != "reply_public"
    acceptable = final_action in set(acceptable_actions)

    return {
        "case_id": case["case_id"],
        "split": case["split"],
        "bucket": case["bucket"],
        "arm": arm.arm_id,
        "video_id": case["video_id"],
        "thread_id": case["thread_id"],
        "actor_uid": str(case["source"]["author_uid"]),
        "proposed_action": proposed_action,
        "final_action": final_action,
        "reason": reason,
        "text": reply_text,
        "guard_blocked_by": guard_blocked_by,
        "acceptable": acceptable,
        "invalid_participation": invalid_participation,
        "false_like": false_like,
        "should_reply": should_reply,
        "critical_reply": critical_reply,
        "missed_reply": missed_reply,
        "critical_missed_reply": critical_missed,
        "historical_selection": str(case.get("historical_selection") or ""),
        "acceptable_actions": acceptable_actions,
        "usage": usage.to_dict(),
        "diagnostic": diagnostic,
    }


async def run_reply_stage_for_arm(
    arm: ArmSpec,
    cases: list[dict[str, Any]],
    *,
    self_actor: dict[str, Any],
    owner_uid: str,
    backend: DecisionBackend,
    proposal_store: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Run all frozen reply-stage candidates in isolated per-case SQLite stores."""
    seeds, whale = _load_whale_character()
    whale = _seed_owner_on_character(whale, owner_uid)
    records: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory(prefix=f"decision-reply-{arm.arm_id}-") as tmp:
        tmp_dir = Path(tmp)
        for idx, case in enumerate(cases):
            store = Store(tmp_dir / f"case-{idx}.sqlite3", copy.deepcopy(seeds))
            try:
                rec = await _evaluate_single_reply(
                    arm=arm,
                    case=case,
                    store=store,
                    character=whale,
                    self_actor=self_actor,
                    backend=backend,
                    persist_decision=False,
                    proposal_store=proposal_store,
                    proposal_section="reply_cases",
                )
                records.append(rec)
            finally:
                store.close()
    return records


async def run_multiturn_replay_for_arm(
    arm: ArmSpec,
    threads: list[dict[str, Any]],
    *,
    self_actor: dict[str, Any],
    owner_uid: str,
    backend: DecisionBackend,
    proposal_store: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Run multi-turn thread replays with persistent Interaction ledger and confirmed public history."""
    seeds, whale = _load_whale_character()
    whale = _seed_owner_on_character(whale, owner_uid)
    results: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory(prefix=f"decision-mt-{arm.arm_id}-") as tmp:
        tmp_dir = Path(tmp)
        for idx, mt in enumerate(threads):
            store = Store(tmp_dir / f"thread-{idx}.sqlite3", copy.deepcopy(seeds))
            try:
                timeline: list[dict[str, Any]] = []
                last_bot_comment: dict[str, Any] | None = None
                turn_outputs: list[dict[str, Any]] = []
                for turn in mt["turns"]:
                    source = {
                        "comment_id": turn["comment_id"],
                        "author_uid": mt["actor_uid"],
                        "author_name": mt["actor_name"],
                        "text": turn["text"],
                        "parent_comment_id": last_bot_comment["comment_id"] if last_bot_comment else None,
                        "mentions": [],
                    }
                    synthetic_case = {
                        "case_id": f"{mt['thread_case_id']}-t{turn['turn_index']}",
                        "split": mt["split"],
                        "bucket": mt["scenario"],
                        "video_id": mt["video_id"],
                        "thread_id": mt["thread_id"],
                        "resource_type": "video",
                        "resource_author_uid": mt["resource_author_uid"],
                        "source": source,
                        "parent": copy.deepcopy(last_bot_comment),
                        "timeline": copy.deepcopy(timeline),
                        "confirmed_relationship": copy.deepcopy(mt.get("confirmed_relationship") or {}),
                        "spoken_history": [],
                        "allow_public": True,
                        "allow_comment_like": True,
                        "dynamic_like_source": None,
                        "historical_selection": "",
                        "acceptable_actions": list(turn["acceptable_actions"]),
                        "invalid_participation_actions": [] if turn["expected_open"] else ["reply_public", "like_comment"],
                        "should_reply": bool(turn["expected_open"] and "reply_public" in turn["acceptable_actions"]),
                        "critical_reply": bool(mt["scenario"] == "normal_long_thread"),
                        "false_like_if_liked": "like_comment" not in turn["acceptable_actions"],
                        "is_generic_followup": bool(turn.get("is_generic_followup")),
                        "expected_open": bool(turn.get("expected_open")),
                    }
                    rec = await _evaluate_single_reply(
                        arm=arm,
                        case=synthetic_case,
                        store=store,
                        character=whale,
                        self_actor=self_actor,
                        backend=backend,
                        persist_decision=True,
                        proposal_store=proposal_store,
                        proposal_section="multiturn_turns",
                    )
                    timeline.append(copy.deepcopy(source))
                    if rec["final_action"] == "reply_public":
                        bot_node = {
                            "comment_id": f"self-reply-{turn['comment_id']}",
                            "author_uid": str(self_actor["account_uid"]),
                            "author_name": whale["name"],
                            "text": rec["text"],
                        }
                        timeline.append(bot_node)
                        last_bot_comment = bot_node
                    turn_outputs.append(
                        {
                            "turn_index": turn["turn_index"],
                            "comment_id": turn["comment_id"],
                            "text": turn["text"],
                            "is_generic_followup": bool(turn.get("is_generic_followup")),
                            "expected_open": bool(turn.get("expected_open")),
                            "proposed_action": rec["proposed_action"],
                            "final_action": rec["final_action"],
                            "guard_blocked_by": rec["guard_blocked_by"],
                            "reason": rec["reason"],
                            "acceptable": rec["acceptable"],
                        }
                    )
                results.append(
                    {
                        "thread_case_id": mt["thread_case_id"],
                        "split": mt["split"],
                        "scenario": mt["scenario"],
                        "video_id": mt["video_id"],
                        "thread_id": mt["thread_id"],
                        "arm": arm.arm_id,
                        "turns": turn_outputs,
                    }
                )
            finally:
                store.close()
    return results


def build_arm_specs(
    *,
    primary_model: str = "llm-default",
    lightweight_model: str | None = None,
) -> dict[str, ArmSpec]:
    return {
        "ablation_unguarded_primary": ArmSpec(
            arm_id="ablation_unguarded_primary",
            label="主模型消融对照（关闭当前护栏，非历史老版本）",
            model_alias=primary_model,
            uses_hardened_guards=False,
        ),
        "guarded_primary": ArmSpec(
            arm_id="guarded_primary",
            label="当前主模型（开启完整工坊护栏）",
            model_alias=primary_model,
            uses_hardened_guards=True,
        ),
        "lightweight_decision": ArmSpec(
            arm_id="lightweight_decision",
            label="独立轻量决策模型（开启完整工坊护栏）",
            model_alias=(lightweight_model or "").strip() or "missing",
            uses_hardened_guards=True,
            is_lightweight_candidate=True,
        ),
    }


__all__ = [
    "ARM_NAMES",
    "DEFAULT_ARMS",
    "DecisionBackend",
    "OfflineWriteForbidder",
    "build_arm_specs",
    "run_candidate_stage_for_arm",
    "run_multiturn_replay_for_arm",
    "run_reply_stage_for_arm",
]
