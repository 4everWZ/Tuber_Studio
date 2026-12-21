"""Read-only structural audit for dynamic expression intent, entry points, and transitions.

Classifies wait causes, originating entry points, canonical resource composition
(merging same-BV `watched_video` / `closeout_event` / `public_observation` projections),
cadence eligibility timing, and wait->post transitions strictly from persisted SQLite
structures. Never infers subjective intent from generic post reason templates, never
uses forbidden-word lists, and never judges an unknown entry point as a reversal.
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections import Counter
from contextlib import closing
from pathlib import Path
from typing import Any

from tuber_studio.core.models import content_hash
from tuber_studio.core.store import Store
from tuber_studio.infra.platforms.bilibili.urls import COMMENT_ID, VIDEO_ID
from tuber_studio.operations.channels.dynamics import DEFAULT_POLICY
from tuber_studio.operations.channels.dynamics.materials import published_reply_resource, source_links

_BV_RE = re.compile(r"\b(BV[0-9A-Za-z]{10})\b")

DEFAULT_WINDOW_TIMEZONE = "Asia/Taipei"
DEFAULT_NEAR_ELIGIBILITY_SECONDS = 300.0
DEFAULT_SHORT_TRANSITION_SECONDS = 300.0
GENERIC_POST_REASONS = frozenset({"分享近期经历与互动", "分享当下随想与观察"})

_SYSTEM_PREGATE_EXACT = frozenset({
    "尚未达到角色动态最小发布间隔",
    "角色已达到24小时动态发布上限",
    "尚未达到动态最小发布间隔",
    "已有待发动态，暂不拟稿",
    "直播队列繁忙，延后动态评估",
    "运营已停止，取消动态评估",
    "人物版本或公开来源已变化，取消动态评估",
    "暂缓动态评估",
})
_SYSTEM_PREGATE_PREFIXES = (
    "当前处于动态夜间静默时段",
    "渠道每小时发送额度已占满",
    "渠道24 小时发送额度已占满",
    "账号每小时发送额度已占满",
    "账号24 小时发送额度已占满",
)
_SYSTEM_DEDUP_EXACT = frozenset({
    "近期已有相同正文，跳过重复分享",
    "所选素材近期已有动态或待发稿，跳过重复分享",
})


def _loads(raw: Any, default: Any) -> Any:
    if raw is None:
        return default
    if not isinstance(raw, str):
        return raw if isinstance(raw, type(default)) else default
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return default
    return parsed if isinstance(parsed, type(default)) else default


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    return bool(conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone())


def _extract_bvid(source: dict[str, Any]) -> str:
    for candidate in (
        source.get("bvid"),
        (source.get("video") or {}).get("bvid"),
        (source.get("reference") or {}).get("resource"),
        str(source.get("id") or "").removeprefix("video:").removeprefix("watch:"),
    ):
        value = str(candidate or "").strip()
        if VIDEO_ID.fullmatch(value):
            return value
    for candidate in (*source_links(source), source.get("source_url") or ""):
        if match := _BV_RE.search(str(candidate or "")):
            return match.group(1)
    return ""


def _unpack_sources(sources: list[Any] | tuple[Any, ...]) -> list[dict[str, Any]]:
    expanded: list[dict[str, Any]] = []
    for item in sources or ():
        if isinstance(item, str):
            expanded.append({"id": item, "type": "unknown"})
        elif isinstance(item, dict):
            if item.get("type") == "operations_closeout" and isinstance(item.get("events"), list):
                expanded.extend(e for e in item["events"] if isinstance(e, dict))
            else:
                expanded.append(item)
    return expanded


def canonical_source_ref(source: str | dict[str, Any]) -> dict[str, Any]:
    """Normalize a source item to its underlying canonical resource identity."""
    src = {"id": source, "type": ""} if isinstance(source, str) else dict(source or {})
    sid = str(src.get("id") or "").strip()
    stype = str(src.get("type") or src.get("kind") or "").strip()
    obs_kind = str(src.get("observation_kind") or "").strip()
    event_kind = str(src.get("event_kind") or "").strip()
    ref = src.get("reference") if isinstance(src.get("reference"), dict) else {}
    orig = src.get("original_comment") if isinstance(src.get("original_comment"), dict) else {}
    version = str(src.get("material_version") or "").strip() or None
    bvid = _extract_bvid(src)

    cid = str(ref.get("comment_id") or orig.get("id") or "").strip()
    if not COMMENT_ID.fullmatch(cid):
        cid = ""
    if not cid and sid.startswith("confirmed_like:"):
        tail_cid = sid.partition(":")[2].rpartition(":")[2]
        if COMMENT_ID.fullmatch(tail_cid):
            cid = tail_cid

    base = {"source_id": sid, "observation_kind": obs_kind, "event_kind": event_kind, "material_version": version}
    if cid and (
        stype in {"public_comment", "published_reply"}
        or (stype == "public_observation" and obs_kind == "own_post_followup")
        or (stype == "closeout_event" and event_kind in {"public_comment", "public_reply", "confirmed_like"})
        or sid.startswith(("comment:", "confirmed_like:"))
    ):
        res = str(ref.get("resource") or published_reply_resource(src) or bvid or "").strip()
        if not res and sid.startswith("confirmed_like:"):
            res = sid.removeprefix("confirmed_like:").rpartition(":")[0]
        return base | {
            "source_type": stype or "public_comment", "modality": "comment",
            "canonical_key": f"comment:{res}:{cid}" if res else f"comment:{cid}",
            "bvid": bvid or None, "comment_id": cid,
        }

    if stype == "published_reply" and COMMENT_ID.fullmatch(str(src.get("receipt_id") or "")):
        res = str(ref.get("resource") or published_reply_resource(src) or bvid or "").strip()
        rid = str(src["receipt_id"])
        return base | {
            "source_type": stype, "modality": "comment",
            "canonical_key": f"reply:{res}:{rid}" if res else f"reply:{rid}",
            "bvid": bvid or None, "comment_id": rid,
        }

    is_video = (
        stype in {"watched_video", "video_watch"}
        or (stype == "closeout_event" and event_kind == "watched_video")
        or (stype == "public_observation" and (
            obs_kind == "watched_video_highlight" or (bool(bvid) and not cid and obs_kind != "own_post_followup")
        ))
        or sid.startswith(("video:", "watch:"))
    )
    if is_video and bvid:
        return base | {
            "source_type": stype or ("closeout_event" if sid.startswith("watch:") else "watched_video"),
            "modality": "video", "canonical_key": f"video:{bvid}", "bvid": bvid, "comment_id": None,
        }

    if stype == "public_incident":
        pub_refs = [r for r in (src.get("public_sources") or ()) if isinstance(r, dict)]
        if len(pub_refs) == 1 and pub_refs[0].get("bvid") and COMMENT_ID.fullmatch(str(pub_refs[0].get("comment_id") or "")):
            return base | {
                "source_type": stype, "modality": "comment",
                "canonical_key": f"comment:{pub_refs[0]['bvid']}:{pub_refs[0]['comment_id']}",
                "bvid": str(pub_refs[0]["bvid"]), "comment_id": str(pub_refs[0]["comment_id"]),
            }

    return base | {
        "source_type": stype or "other", "modality": "other",
        "canonical_key": sid or f"anonymous:{content_hash(src)[:12]}",
        "bvid": bvid or None, "comment_id": None,
    }


def analyze_source_composition(sources: list[Any] | tuple[Any, ...]) -> dict[str, Any]:
    """Classify sources by canonical resources and flag same-BV public_observation/watched_video overlaps."""
    refs = [canonical_source_ref(item) for item in _unpack_sources(sources)]
    by_key: dict[str, list[dict[str, Any]]] = {}
    versions: dict[str, str] = {}
    for ref in refs:
        by_key.setdefault(ref["canonical_key"], []).append(ref)
        if ref["material_version"]:
            versions[ref["canonical_key"]] = ref["material_version"]

    videos = sorted({r["bvid"] for r in refs if r["modality"] == "video" and r["bvid"]})
    non_videos = sorted({r["canonical_key"] for r in refs if r["modality"] != "video"})
    canonical = sorted(by_key)

    overlaps, has_obs_watch = [], False
    for key, group in sorted(by_key.items()):
        sids = sorted({g["source_id"] for g in group if g["source_id"]})
        stypes = sorted({g["source_type"] for g in group if g["source_type"]})
        if len(sids) > 1 or len(stypes) > 1:
            is_ow = "public_observation" in stypes and bool({"watched_video", "video_watch", "closeout_event"} & set(stypes))
            has_obs_watch |= is_ow
            overlaps.append({
                "canonical_key": key, "bvid": group[0]["bvid"], "source_ids": sids, "source_types": stypes,
                "observation_kinds": sorted({g["observation_kind"] for g in group if g["observation_kind"]}),
                "public_observation_watched_video_overlap": is_ow,
            })

    v_cnt, nv_cnt, total = len(videos), len(non_videos), len(canonical)
    if v_cnt == 0:
        video_bucket = material_bucket = "zero_video"
    elif v_cnt == 1 and nv_cnt == 0:
        video_bucket = material_bucket = "single_video"
    else:
        video_bucket = "single_video" if v_cnt == 1 else "multi_video"
        material_bucket = "multi_material"

    return {
        "raw_source_count": len(refs),
        "raw_source_ids": [r["source_id"] for r in refs if r["source_id"]],
        "raw_source_types": sorted({r["source_type"] for r in refs if r["source_type"]}),
        "canonical_resources": canonical,
        "distinct_resource_count": total,
        "distinct_video_resources": videos,
        "distinct_video_count": v_cnt,
        "distinct_non_video_resources": non_videos,
        "distinct_non_video_count": nv_cnt,
        "duplicate_resource_overlaps": overlaps,
        "has_public_observation_watched_video_overlap": has_obs_watch,
        "material_bucket": material_bucket,
        "video_bucket": video_bucket,
        "is_standalone": total == 0,
        "is_multi_material": total >= 2,
        "material_versions": versions,
        "structure_fingerprint": content_hash({"canonical_resources": canonical, "material_versions": versions}),
    }


def _is_system_pregate(reason: str) -> bool:
    text = str(reason or "").strip()
    return bool(text) and (text in _SYSTEM_PREGATE_EXACT or text.startswith(_SYSTEM_PREGATE_PREFIXES))


def identify_entry_point(
    decision: dict[str, Any],
    *,
    post: dict[str, Any] | None = None,
    continuation: dict[str, Any] | None = None,
    closeout: dict[str, Any] | None = None,
) -> tuple[str, list[str]]:
    """Identify originating entry point strictly from persisted structure; never guess."""
    sources = _loads(decision.get("sources"), [])
    source_ids = _loads(decision.get("source_ids"), [])
    all_sources = [*sources, *(_loads(post.get("sources"), []) if post else [])]
    pres = _loads(post.get("presentation"), {}) if post else {}
    binding = _loads(continuation.get("binding"), {}) if continuation else {}
    entity_id = str((continuation or {}).get("entity_id") or "")

    ev: list[str] = []
    if closeout and post and closeout.get("dynamic_id") == post.get("id"):
        ev.append("operation_schedule_closeouts.dynamic_id")
    if any(isinstance(s, dict) and (s.get("type") in {"operations_closeout", "closeout_event"} or s.get("closeout_id")) for s in all_sources):
        ev.append("sources.operations_closeout_or_closeout_event")
    if any(isinstance(sid, str) and sid.startswith("operations-closeout:") for sid in source_ids):
        ev.append("source_ids.operations_closeout_prefix")
    if entity_id.startswith("operations-closeout:"):
        ev.append("continuation.entity_id.operations_closeout")
    if ev:
        return "schedule_closeout", ev

    if any(isinstance(s, dict) and s.get("type") == "operator_topic" for s in all_sources):
        ev.append("sources.operator_topic")
    if any(isinstance(sid, str) and sid.startswith("operator-topic:") for sid in source_ids):
        ev.append("source_ids.operator_topic_prefix")
    if entity_id.startswith("operator-topic:"):
        ev.append("continuation.entity_id.operator_topic")
    if ev:
        return "operator_topic", ev

    if decision.get("manual") is None:
        return "unknown", ["decision.manual_is_null"]
    manual = bool(decision["manual"])

    if (
        manual and continuation is None and post is not None and len(source_ids) == 1
        and isinstance(source_ids[0], str) and source_ids[0].startswith("obs:")
        and pres.get("image_choice") == "text_only"
    ):
        return "observation_promote", ["decision.manual=1", "continuation.absent", "source_ids.single_obs", "post.presentation.image_choice=text_only"]

    if continuation is not None and isinstance(binding, dict) and "manual" in binding:
        b_manual = bool(binding["manual"])
        if b_manual and manual:
            return "manual_evaluate", ["decision.manual=1", "continuation.binding.manual=true"]
        if not b_manual and not manual:
            return "auto_evaluate", ["decision.manual=0", "continuation.binding.manual=false"]
        return "unknown", ["manual_flag_mismatch_between_decision_and_continuation"]

    if (
        not manual and continuation is None and decision.get("action") == "wait" and decision.get("post_id") is None
        and not sources and _is_system_pregate(str(decision.get("reason") or ""))
        and decision.get("evaluation_account_id") is not None
    ):
        return "auto_evaluate", ["decision.manual=0", "continuation.absent", "decision.system_pregate_wait"]

    return "unknown", ["missing_verifiable_entry_marker"]


def _cadence_snapshot_before(
    conn: sqlite3.Connection,
    *,
    character_id: str,
    account_id: str,
    policy: dict[str, Any],
    at_ts: float,
    exclude_post_id: int | None = None,
) -> dict[str, Any]:
    cutoff = at_ts - 86400.0
    min_interval = int(policy.get("min_post_interval_seconds", DEFAULT_POLICY["min_post_interval_seconds"]))
    max_per_day = int(policy.get("max_posts_per_day", DEFAULT_POLICY["max_posts_per_day"]))
    horizon = at_ts - max(86400.0, float(min_interval))

    rows = [dict(r) for r in conn.execute(
        "SELECT id,account_id,receipt,send_payload,attempted_at,status,published_at,created_at FROM dynamic_posts "
        "WHERE character_id=? AND duplicate_of IS NULL AND (attempted_at>? OR published_at>? OR status='publishing') ORDER BY id",
        (character_id, horizon, horizon),
    ).fetchall()]
    rows.sort(key=lambda r: r["status"] != "published")
    deliveries, attempts, mapped = {}, {}, {}

    for row in rows:
        if exclude_post_id is not None and row["id"] == exclude_post_id:
            continue
        at, pub = row["attempted_at"], row["published_at"]
        eff = at or pub or row["created_at"]
        if eff is None or float(eff) >= at_ts:
            continue
        token = str(_loads(row["send_payload"], {}).get("token") or "")
        remote = str(_loads(row["receipt"], {}).get("dynamic_id") or "")
        key = ("receipt", remote) if remote.isascii() and remote.isdecimal() and remote.strip("0") else ("token", token or row["id"])
        if token:
            key = mapped.setdefault(token, key)
        if row["status"] == "published" and pub and float(pub) < at_ts and key[0] == "receipt":
            deliveries.setdefault(key, row)
            at = at or pub
        if at and float(at) < at_ts:
            attempts.setdefault(key, float(at))

    if _table_exists(conn, "operation_write_attempts"):
        for w in conn.execute(
            "SELECT account_id,character_id,token,started_at,resolved_status FROM operation_write_attempts "
            "WHERE channel='dynamics' AND (character_id=? OR account_id=?) AND started_at<? "
            "AND (started_at>? OR resolved_status='sending')",
            (character_id, account_id, at_ts, horizon),
        ).fetchall():
            if w["character_id"] == character_id:
                key = mapped.get(w["token"], ("token", w["token"]))
                attempts.setdefault(key, float(w["started_at"]))
                if w["resolved_status"] == "sending" and attempts[key] <= cutoff:
                    attempts[key] = at_ts

    recent = [r for r in deliveries.values() if float(r["published_at"]) > cutoff]
    ordered = sorted((ts for ts in attempts.values() if ts > cutoff), reverse=True)
    last_attempt = max(attempts.values(), default=0.0)
    interval_due = (last_attempt + min_interval) if (last_attempt and min_interval) else None
    daily_due = (ordered[max_per_day - 1] + 86400.0) if (max_per_day and len(ordered) >= max_per_day) else None
    eligible_at = max((t for t in (interval_due, daily_due) if t is not None), default=None)

    blocks = []
    if interval_due is not None and interval_due > at_ts:
        blocks.append(("尚未达到角色动态最小发布间隔", interval_due))
    if daily_due is not None and daily_due > at_ts:
        blocks.append(("角色已达到24小时动态发布上限", daily_due))
    reason, reconsider_at = max(blocks, key=lambda pair: pair[1], default=(None, None))
    return {
        "as_of": at_ts, "delivered_24h": len(recent), "attempts_24h": len(ordered),
        "last_attempt": last_attempt or None,
        "last_delivery": max((float(r["published_at"]) for r in recent), default=None),
        "interval_due_at": interval_due, "daily_due_at": daily_due, "eligible_at": eligible_at,
        "seconds_from_eligible": (at_ts - eligible_at) if eligible_at is not None else None,
        "blocked_reason": reason, "reconsider_at": reconsider_at,
    }


def classify_decision_record(
    decision: dict[str, Any],
    *,
    post: dict[str, Any] | None = None,
    continuation: dict[str, Any] | None = None,
    closeout: dict[str, Any] | None = None,
    cadence_before: dict[str, Any] | None = None,
    near_eligibility_seconds: float = DEFAULT_NEAR_ELIGIBILITY_SECONDS,
) -> dict[str, Any]:
    """Classify one dynamic decision strictly from persisted structural records."""
    action = str(decision.get("action") or "")
    reason = str(decision.get("reason") or "").strip()
    created_at = float(decision.get("created_at") or 0.0)
    entry_point, entry_evidence = identify_entry_point(decision, post=post, continuation=continuation, closeout=closeout)

    selected_comp = analyze_source_composition(
        _loads(post.get("sources"), []) if post is not None else _loads(decision.get("sources"), [])
    )
    binding = _loads(continuation.get("binding"), {}) if continuation else {}
    ctx = binding.get("context") if isinstance(binding, dict) and isinstance(binding.get("context"), dict) else {}
    candidate_comp = analyze_source_composition(ctx["sources"]) if isinstance(ctx.get("sources"), list) else None

    cont_state = str((continuation or {}).get("state") or "")
    cont_out = _loads((continuation or {}).get("current_output"), {}) if continuation else {}
    cont_orig = _loads((continuation or {}).get("original_output"), {}) if continuation else {}
    reason_is_generic = action == "post" and reason in GENERIC_POST_REASONS
    wait_subtype, intent_ev = None, []

    if action == "post":
        intent_category = "post_standalone" if selected_comp["is_standalone"] else "post_grounded"
        intent_ev.append("selected_sources_empty" if selected_comp["is_standalone"] else f"selected_canonical_resources={selected_comp['distinct_resource_count']}")
        if reason_is_generic:
            intent_ev.append("post_reason_is_generic_template_not_used_for_intent")
    elif action in {"collect", "merge", "shelve"}:
        intent_category = f"inspiration_{action}"
        intent_ev.append(f"decision.action={action}")
    elif action == "error":
        intent_category = "error"
        intent_ev.append("decision.action=error")
    elif action == "wait":
        if continuation is not None and cont_state in {"checkpoint", "waiting", "abandoned"}:
            intent_category, wait_subtype = "checkpoint_wait", cont_state
            intent_ev.append(f"continuation.state={cont_state}")
        elif reason in _SYSTEM_DEDUP_EXACT:
            intent_category, wait_subtype = "system_dedup_wait", "post_generation_dedup"
            intent_ev.append("system_dedup_guard_reason")
        elif continuation is None and _is_system_pregate(reason):
            intent_category = "system_quota_interval_wait"
            wait_subtype = (
                "min_interval" if "间隔" in reason
                else "quota_limit" if ("上限" in reason or "额度" in reason)
                else "quiet_window" if "静默" in reason
                else "live_busy" if "直播" in reason
                else "system_gate"
            )
            intent_ev.extend(["continuation.absent", f"system_pregate={wait_subtype}"])
        elif continuation is not None and (
            cont_state == "deferred" or cont_out.get("action") in {"skip", "wait"} or cont_orig.get("action") in {"skip", "wait"}
        ):
            intent_category, wait_subtype = "subjective_wait", "model_declined"
            intent_ev.append("model_invoked_via_continuation")
        else:
            intent_category, wait_subtype = "unknown_wait", "insufficient_structural_evidence"
            intent_ev.append("no_continuation_and_no_known_system_gate")
    else:
        intent_category = "unknown"
        intent_ev.append(f"unrecognized_action={action}")

    sec_from_elig = cadence_before.get("seconds_from_eligible") if isinstance(cadence_before, dict) else None
    near_elig = sec_from_elig is not None and 0.0 <= float(sec_from_elig) <= float(near_eligibility_seconds)
    points = _loads(decision.get("points"), []) or ((_loads(post.get("presentation"), {}) or {}).get("points") or [] if post else [])

    return {
        "decision_id": decision.get("id"), "post_id": decision.get("post_id"),
        "account_id": str(decision.get("evaluation_account_id") or (post or {}).get("account_id") or ""),
        "character_id": str(decision.get("character_id") or ""), "created_at": created_at,
        "action": action, "decision_status": decision.get("status"), "post_status": post.get("status") if post else None,
        "entry_point": entry_point, "entry_evidence": entry_evidence,
        "intent_category": intent_category, "wait_subtype": wait_subtype, "intent_evidence": intent_ev,
        "reason_is_generic_template": reason_is_generic,
        "has_continuation": continuation is not None, "continuation_state": cont_state or None,
        "bound_point_count": len(points) if isinstance(points, list) else 0,
        "selected_composition": selected_comp, "candidate_composition": candidate_comp,
        "material_bucket": (
            selected_comp["material_bucket"] if action in {"post", "collect", "merge", "shelve"}
            else candidate_comp["material_bucket"] if candidate_comp is not None else "unknown"
        ),
        "cadence_before": cadence_before, "seconds_from_eligible": sec_from_elig,
        "before_eligibility_window": sec_from_elig is not None and float(sec_from_elig) < 0.0,
        "near_eligibility_window": near_elig,
        "single_video_near_recovery": (
            action == "post" and entry_point == "auto_evaluate"
            and selected_comp["material_bucket"] == "single_video" and near_elig
        ),
    }


def _evidence_diff(prior: dict[str, Any], current: dict[str, Any]) -> dict[str, Any]:
    p_comp = prior.get("candidate_composition")
    c_sel = current.get("selected_composition") or {}
    c_comp = current.get("candidate_composition") or (c_sel if c_sel.get("raw_source_count") else None)
    if p_comp is None or c_comp is None:
        return {"comparable": False, "same_candidate_structure": None, "added_canonical_resources": [],
                "updated_material_versions": [], "has_real_new_evidence": False}
    added = sorted((set(c_comp["canonical_resources"]) | set(c_sel.get("canonical_resources") or ())) - set(p_comp["canonical_resources"]))
    p_vers = dict(p_comp.get("material_versions") or {})
    c_vers = dict(c_comp.get("material_versions") or {}) | dict(c_sel.get("material_versions") or {})
    updated = sorted(k for k, v in c_vers.items() if k in p_vers and p_vers[k] != v)
    has_new = bool(added or updated)
    return {
        "comparable": True,
        "same_candidate_structure": (not has_new and p_comp["structure_fingerprint"] == c_comp["structure_fingerprint"]),
        "added_canonical_resources": added, "updated_material_versions": updated, "has_real_new_evidence": has_new,
    }


def analyze_decision_transitions(
    records: list[dict[str, Any]],
    *,
    short_window_seconds: float = DEFAULT_SHORT_TRANSITION_SECONDS,
) -> list[dict[str, Any]]:
    """Audit wait->post transitions. Unknown entry point is never judged as a reversal."""
    ordered = sorted(records, key=lambda r: (r["created_at"], r["decision_id"] or 0))
    transitions: list[dict[str, Any]] = []
    last_wait: dict[tuple[str, str], dict[str, Any]] = {}

    for rec in ordered:
        scope = (rec["account_id"], rec["character_id"])
        if rec["action"] == "wait":
            last_wait[scope] = rec
            continue
        if rec["action"] != "post" or scope not in last_wait:
            continue
        prior = last_wait[scope]
        elapsed = round(rec["created_at"] - prior["created_at"], 3)
        diff = _evidence_diff(prior, rec)

        if prior["entry_point"] == "unknown" or rec["entry_point"] == "unknown":
            verdict, is_reversal = "indeterminate_unknown_entry", False
        elif prior["entry_point"] != rec["entry_point"]:
            verdict, is_reversal = "different_entry_point", False
        elif prior["intent_category"] in {"system_quota_interval_wait", "checkpoint_wait"}:
            verdict, is_reversal = "after_system_gate_wait", False
        elif diff["has_real_new_evidence"]:
            verdict, is_reversal = "reopened_with_new_evidence", False
        elif prior["intent_category"] == "subjective_wait" and diff["same_candidate_structure"] is True:
            verdict, is_reversal = "same_entry_same_structure_flip", True
        else:
            verdict, is_reversal = "indeterminate_missing_evidence_snapshot", False

        transitions.append({
            "prior_decision_id": prior["decision_id"], "next_decision_id": rec["decision_id"],
            "elapsed_seconds": elapsed, "within_short_window": elapsed <= short_window_seconds,
            "prior_entry_point": prior["entry_point"], "next_entry_point": rec["entry_point"],
            "prior_intent_category": prior["intent_category"], "next_intent_category": rec["intent_category"],
            "evidence_diff": diff, "reversal_verdict": verdict, "is_reversal": is_reversal,
        })
    return transitions


def analyze_database(
    database_or_store: Path | Store,
    *,
    policy: dict[str, Any] | None = None,
    window_start: float | None = None,
    window_end: float | None = None,
    near_eligibility_seconds: float = DEFAULT_NEAR_ELIGIBILITY_SECONDS,
    short_transition_seconds: float = DEFAULT_SHORT_TRANSITION_SECONDS,
) -> dict[str, Any]:
    """Read-only structural audit of dynamic decisions, continuations, cadence, and transitions."""
    if isinstance(database_or_store, Path):
        with closing(sqlite3.connect(database_or_store.resolve(strict=True).as_uri() + "?mode=ro", uri=True)) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA query_only=ON")
            return _analyze_conn(conn, policy=policy, window_start=window_start, window_end=window_end,
                                 near_eligibility_seconds=near_eligibility_seconds, short_transition_seconds=short_transition_seconds)
    return _analyze_conn(database_or_store.db, policy=policy, window_start=window_start, window_end=window_end,
                         near_eligibility_seconds=near_eligibility_seconds, short_transition_seconds=short_transition_seconds)


def _analyze_conn(
    conn: sqlite3.Connection, *, policy: dict[str, Any] | None, window_start: float | None, window_end: float | None,
    near_eligibility_seconds: float, short_transition_seconds: float,
) -> dict[str, Any]:
    eff_policy = dict(DEFAULT_POLICY)
    if _table_exists(conn, "kv") and (row := conn.execute("SELECT value FROM kv WHERE key='dynamic_policy'").fetchone()):
        eff_policy.update(_loads(row["value"], {}))
    if policy:
        eff_policy.update(policy)

    clauses, params = [], []
    if window_start is not None:
        clauses.append("created_at >= ?")
        params.append(float(window_start))
    if window_end is not None:
        clauses.append("created_at < ?")
        params.append(float(window_end))
    where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    decisions = [dict(r) for r in conn.execute(f"SELECT * FROM dynamic_decisions {where} ORDER BY created_at, id", tuple(params)).fetchall()]
    posts = {r["id"]: dict(r) for r in conn.execute("SELECT * FROM dynamic_posts").fetchall()} if _table_exists(conn, "dynamic_posts") else {}
    conts = {r["id"]: dict(r) for r in conn.execute("SELECT * FROM operation_continuations").fetchall()} if _table_exists(conn, "operation_continuations") else {}
    closeouts = {
        r["dynamic_id"]: dict(r)
        for r in conn.execute("SELECT * FROM operation_schedule_closeouts WHERE dynamic_id IS NOT NULL").fetchall()
    } if _table_exists(conn, "operation_schedule_closeouts") else {}

    records = []
    for dec in decisions:
        post = posts.get(dec.get("post_id")) if dec.get("post_id") else None
        cont = conts.get(dec.get("generation_continuation_id")) if dec.get("generation_continuation_id") else None
        account_id = str(dec.get("evaluation_account_id") or (post or {}).get("account_id") or "")
        cadence = _cadence_snapshot_before(
            conn, character_id=str(dec.get("character_id") or ""), account_id=account_id, policy=eff_policy,
            at_ts=float(dec.get("created_at") or 0.0), exclude_post_id=post["id"] if post else None,
        )
        records.append(classify_decision_record(
            dec, post=post, continuation=cont, closeout=closeouts.get(post["id"]) if post else None,
            cadence_before=cadence, near_eligibility_seconds=near_eligibility_seconds,
        ))

    transitions = analyze_decision_transitions(records, short_window_seconds=short_transition_seconds)
    acc_writes = conn.execute("SELECT COUNT(*) AS n FROM account_writes").fetchone()["n"] if _table_exists(conn, "account_writes") else 0
    dyn_writes = (
        conn.execute("SELECT COUNT(*) AS n FROM operation_write_attempts WHERE channel='dynamics'").fetchone()["n"]
        if _table_exists(conn, "operation_write_attempts") else 0
    )
    return {
        "policy": {k: eff_policy[k] for k in ("min_post_interval_seconds", "max_posts_per_day", "evaluate_interval_seconds", "quiet_window_enabled")},
        "summary": {
            "decision_count": len(records),
            "by_intent_category": dict(sorted(Counter(r["intent_category"] for r in records).items())),
            "by_entry_point": dict(sorted(Counter(r["entry_point"] for r in records).items())),
            "by_material_bucket": dict(sorted(Counter(r["material_bucket"] for r in records).items())),
            "by_reversal_verdict": dict(sorted(Counter(t["reversal_verdict"] for t in transitions).items())),
            "duplicate_obs_watch_overlap_count": sum(
                bool(r["selected_composition"]["has_public_observation_watched_video_overlap"])
                or bool((r["candidate_composition"] or {}).get("has_public_observation_watched_video_overlap"))
                for r in records
            ),
            "single_video_near_recovery_count": sum(bool(r["single_video_near_recovery"]) for r in records),
            "generic_post_reason_count": sum(bool(r["reason_is_generic_template"]) for r in records),
            "reversal_count": sum(bool(t["is_reversal"]) for t in transitions),
            "account_writes": int(acc_writes), "dynamic_write_attempts": int(dyn_writes),
        },
        "decisions": records, "transitions": transitions,
    }


__all__ = [
    "DEFAULT_NEAR_ELIGIBILITY_SECONDS",
    "DEFAULT_SHORT_TRANSITION_SECONDS",
    "DEFAULT_WINDOW_TIMEZONE",
    "GENERIC_POST_REASONS",
    "analyze_database",
    "analyze_decision_transitions",
    "analyze_source_composition",
    "canonical_source_ref",
    "classify_decision_record",
    "identify_entry_point",
]
