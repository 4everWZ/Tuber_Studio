"""Daily operations digest aggregation, dual-track highlights, and HeartbeatEvent formatting."""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from ...core.observations import ObservationItem
from ...persona.assets.illustration_policy import illustration_policy
from ...persona.assets.visual_director import VisualDirector
from ...persona.memory.observations import (
    ObservationLedger,
    SaliencyGate,
    observation_policy,
)
from .bus import HeartbeatEvent
from .state import HeartbeatStateStore, sanitize_pulse_text

_Q_HINT_KINDS = frozenset({"own_post_followup", "watched_video_highlight"})


def _has_table(store: Any, table: str) -> bool:
    try:
        return store.one("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)) is not None
    except Exception:
        return False


def _has_column(store: Any, table: str, column: str) -> bool:
    try:
        return any(row[1] == column for row in store.db.execute(f"PRAGMA table_info({table})"))
    except Exception:
        return False


def _count_window(
    store: Any,
    table: str,
    *,
    where: str,
    ts_expr: str,
    start: float,
    end: float,
    account_id: str,
    params: tuple[Any, ...] = (),
) -> int:
    if not _has_table(store, table):
        return 0
    clauses = [where, f"COALESCE({ts_expr}, 0) >= ?", f"COALESCE({ts_expr}, 0) < ?"]
    query_params: list[Any] = [*params, float(start), float(end)]
    if account_id and _has_column(store, table, "account_id"):
        clauses.append("account_id = ?")
        query_params.append(account_id)
    row = store.one(f"SELECT COUNT(*) AS n FROM {table} WHERE {' AND '.join(clauses)}", tuple(query_params))
    return int(row["n"]) if row else 0


def _stats_24h_summary(store: Any, account_id: str, now: float) -> tuple[dict[str, int] | None, dict[str, Any] | None]:
    if not _has_table(store, "account_stat_snapshots"):
        return None, None
    acct_clause = "account_id = ? AND " if account_id else ""
    acct_args: tuple[Any, ...] = (account_id,) if account_id else ()
    latest = store.one(
        f"SELECT id, captured_at, follower, following, archive_views, total_likes "
        f"FROM account_stat_snapshots WHERE {acct_clause}captured_at <= ? "
        "ORDER BY captured_at DESC, id DESC LIMIT 1",
        (*acct_args, float(now)),
    )
    if latest is None:
        return None, None
    baseline = store.one(
        f"SELECT id, captured_at, follower, following, archive_views, total_likes "
        f"FROM account_stat_snapshots WHERE {acct_clause}captured_at <= ? "
        "ORDER BY captured_at DESC, id DESC LIMIT 1",
        (*acct_args, float(now) - 86400.0),
    )
    if baseline is None:
        baseline = store.one(
            f"SELECT id, captured_at, follower, following, archive_views, total_likes "
            f"FROM account_stat_snapshots WHERE {acct_clause}captured_at >= ? AND captured_at < ? "
            "ORDER BY captured_at ASC, id ASC LIMIT 1",
            (*acct_args, float(now) - 172800.0, float(latest["captured_at"]) - 1.0),
        )
    snapshot_now = {
        "follower": int(latest["follower"] or 0),
        "total_likes": latest["total_likes"],
        "archive_views": latest["archive_views"],
    }
    if baseline is None or baseline["id"] == latest["id"]:
        return None, snapshot_now
    delta: dict[str, int] = {"follower_delta": int(latest["follower"] or 0) - int(baseline["follower"] or 0)}
    if latest["total_likes"] is not None and baseline["total_likes"] is not None:
        delta["total_likes_delta"] = int(latest["total_likes"]) - int(baseline["total_likes"])
    if latest["archive_views"] is not None and baseline["archive_views"] is not None:
        delta["archive_views_delta"] = int(latest["archive_views"]) - int(baseline["archive_views"])
    return delta, snapshot_now


def ensure_daily_digest_table(store: Any) -> None:
    """Create the `daily_digest_records` SQLite table if absent."""
    if store is None or getattr(store, "db", None) is None:
        return
    with store.db:
        store.db.execute(
            """
            CREATE TABLE IF NOT EXISTS daily_digest_records(
                account_id TEXT NOT NULL,
                character_id TEXT NOT NULL,
                day_key TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                visual_job_id TEXT,
                visual_artifact_id TEXT,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL,
                PRIMARY KEY(account_id, character_id, day_key)
            )
            """
        )


def _decode_digest_record(row: dict[str, Any]) -> dict[str, Any]:
    try:
        payload = json.loads(row.get("payload_json") or "{}")
        if not isinstance(payload, dict):
            payload = {}
    except (TypeError, ValueError):
        payload = {}
    return {
        "account_id": str(row.get("account_id") or ""),
        "character_id": str(row.get("character_id") or ""),
        "day_key": str(row.get("day_key") or ""),
        "payload": payload,
        "visual_job_id": row.get("visual_job_id"),
        "visual_artifact_id": row.get("visual_artifact_id"),
        "created_at": float(row.get("created_at") or 0.0),
        "updated_at": float(row.get("updated_at") or 0.0),
    }


def persist_daily_digest(
    store: Any,
    *,
    account_id: str,
    character_id: str,
    day_key: str | None = None,
    payload: dict[str, Any],
    visual_job_id: str | None = None,
    visual_artifact_id: str | None = None,
    now: float | None = None,
) -> dict[str, Any] | None:
    """Persist a daily digest snapshot idempotently per `(account_id, character_id, day_key)`."""
    if store is None or getattr(store, "db", None) is None:
        return None
    ensure_daily_digest_table(store)
    resolved_day = str(day_key or payload.get("day_key") or "").strip()
    if not resolved_day:
        raise ValueError("day_key is required to persist daily digest")
    resolved_job_id = visual_job_id if visual_job_id is not None else payload.get("visual_job_id")
    resolved_artifact_id = (
        visual_artifact_id if visual_artifact_id is not None else payload.get("visual_artifact_id")
    )
    ts = time.time() if now is None else float(now)
    payload_json = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    with store.db:
        store.db.execute(
            "INSERT INTO daily_digest_records("
            "account_id, character_id, day_key, payload_json, visual_job_id, visual_artifact_id, created_at, updated_at"
            ") VALUES(?,?,?,?,?,?,?,?) "
            "ON CONFLICT(account_id, character_id, day_key) DO NOTHING",
            (
                str(account_id or ""),
                str(character_id or ""),
                resolved_day,
                payload_json,
                resolved_job_id,
                resolved_artifact_id,
                ts,
                ts,
            ),
        )
    return get_daily_digest(store, account_id=account_id, character_id=character_id, day_key=resolved_day)


def get_daily_digest(
    store: Any,
    *,
    account_id: str,
    character_id: str,
    day_key: str,
) -> dict[str, Any] | None:
    """Fetch a persisted daily digest record by `(account_id, character_id, day_key)`."""
    if store is None or getattr(store, "db", None) is None:
        return None
    ensure_daily_digest_table(store)
    row = store.one(
        "SELECT * FROM daily_digest_records WHERE account_id=? AND character_id=? AND day_key=?",
        (str(account_id or ""), str(character_id or ""), str(day_key)),
    )
    return _decode_digest_record(row) if row is not None else None


def list_daily_digest_history(
    store: Any,
    *,
    account_id: str | None = None,
    character_id: str = "",
    limit: int = 30,
) -> list[dict[str, Any]]:
    """List persisted daily digest records ordered newest-first."""
    if store is None or getattr(store, "db", None) is None:
        return []
    ensure_daily_digest_table(store)
    clauses: list[str] = []
    params: list[Any] = []
    if account_id is not None:
        clauses.append("account_id=?")
        params.append(str(account_id))
    if character_id:
        clauses.append("character_id=?")
        params.append(str(character_id))
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    bounded = max(1, min(int(limit), 100))
    rows = store.all(
        f"SELECT * FROM daily_digest_records {where} ORDER BY day_key DESC, updated_at DESC LIMIT ?",
        (*params, bounded),
    )
    return [_decode_digest_record(row) for row in rows]


def _normalize_highlight(item: ObservationItem | dict[str, Any]) -> dict[str, Any]:
    raw = item.model_dump() if isinstance(item, ObservationItem) else dict(item)
    return {
        "id": str(raw.get("id") or ""),
        "source_plugin_id": str(raw.get("source_plugin_id") or ""),
        "kind": str(raw.get("kind") or ""),
        "scope": str(raw.get("scope") or "owner"),
        "fictional": bool(raw.get("fictional", False)),
        "title": str(raw.get("title") or ""),
        "plain_fact": str(raw.get("plain_fact") or ""),
        "evidence": dict(raw.get("evidence") or {}),
        "self_relevance": float(raw.get("self_relevance") or 0.0),
        "novelty": float(raw.get("novelty") or 0.0),
        "surface_policy": str(raw.get("surface_policy") or "silent_store"),
        "dedup_key": str(raw.get("dedup_key") or ""),
        "occurred_at": float(raw.get("occurred_at") or 0.0),
        "observed_at": float(raw.get("observed_at") or 0.0),
        "tags": list(raw.get("tags") or ()),
    }


def _select_window_highlights(
    store: Any,
    *,
    character_id: str,
    account_id: str,
    since: float,
    now: float,
    limit: int = 5,
) -> list[dict[str, Any]]:
    if store is None or getattr(store, "db", None) is None:
        return []
    rows = ObservationLedger(store).query_owner(
        character_id=character_id,
        account_id=account_id,
        include_fictional=False,
        since=since,
        limit=100,
    )
    in_window = [row for row in rows if float(row.get("observed_at") or 0.0) <= float(now) + 1.0]
    selected = SaliencyGate.select_digest_highlights(in_window, limit=limit)
    return [_normalize_highlight(item) for item in selected]


def _build_illustration_candidate(
    highlights: list[dict[str, Any]],
    *,
    illustration_enabled: bool,
) -> dict[str, Any]:
    if not illustration_enabled:
        return {
            "eligible": False,
            "reason": "daily_digest_illustration_disabled",
            "preferred_variant": "mature",
            "prompt_hint": "",
        }
    if not highlights:
        return {
            "eligible": False,
            "reason": "no_real_highlights",
            "preferred_variant": "mature",
            "prompt_hint": "",
        }
    top = highlights[0]
    ev = top.get("evidence") or {}
    use_q = top.get("kind") in _Q_HINT_KINDS or ev.get("preferred_visual_hint") == "chibi_reaction"
    hint = f"{top.get('title', '')}：{str(top.get('plain_fact') or '')[:120]}".strip("：")
    return {
        "eligible": True,
        "reason": "highlights_available",
        "preferred_variant": "q" if use_q else "mature",
        "prompt_hint": hint[:200],
    }


def _build_narrative_brief(
    *,
    day_key: str,
    yesterday_key: str,
    delivered: dict[str, int],
    stats_delta: dict[str, int] | None,
    stats_snapshot: dict[str, Any] | None,
    fault_count: int,
    highlights: list[dict[str, Any]],
    brief_generator: Callable[[dict[str, Any]], str] | None = None,
) -> str:
    context = {
        "day_key": day_key,
        "yesterday_key": yesterday_key,
        "delivered": delivered,
        "stats_delta": stats_delta,
        "stats_snapshot": stats_snapshot,
        "fault_count": fault_count,
        "highlights": highlights,
    }
    if callable(brief_generator):
        try:
            custom = sanitize_pulse_text(str(brief_generator(context) or ""), owner_label="你")
            if custom and "巡检" not in custom:
                return custom[:600]
        except Exception:
            pass

    sentences: list[str] = []
    total_delivered = sum(int(v or 0) for v in delivered.values())
    if total_delivered > 0:
        bits = [
            label
            for count, label in (
                (delivered["replies"], f"回了 {delivered['replies']} 条评论"),
                (delivered["dms"], f"聊了 {delivered['dms']} 封私信"),
                (delivered["dynamics"], f"发了 {delivered['dynamics']} 条动态"),
                (delivered["likes"], f"顺手点了 {delivered['likes']} 个赞"),
                (delivered["coins"], f"投了 {delivered['coins']} 枚硬币"),
            )
            if count > 0
        ]
        sentences.append(f"昨天（{yesterday_key}）我在工坊这边" + "、".join(bits) + "。")
    else:
        sentences.append(f"昨天（{yesterday_key}）平台这边比较安静，没有新的对外发送。")

    if stats_delta is not None:
        delta_bits = [f"粉丝 {stats_delta['follower_delta']:+d}"]
        if "total_likes_delta" in stats_delta:
            delta_bits.append(f"获赞 {stats_delta['total_likes_delta']:+d}")
        if "archive_views_delta" in stats_delta:
            delta_bits.append(f"播放 {stats_delta['archive_views_delta']:+d}")
        sentences.append("近 24 小时账号这边变化是" + "、".join(delta_bits) + "。")
    elif stats_snapshot is not None:
        sentences.append(f"目前账号有 {stats_snapshot['follower']} 位关注者。")

    if highlights:
        top = highlights[0]
        fact = str(top.get("plain_fact") or top.get("title") or "").strip()
        if len(highlights) >= 2:
            second = highlights[1]
            sentences.append(
                f"最让我在意的是「{top.get('title', '')}」——{fact[:120]}"
                f"另外也记下了「{second.get('title', '')}」。"
            )
        else:
            sentences.append(f"另外我记下了「{top.get('title', '')}」——{fact[:140]}")
    else:
        sentences.append("手头暂时没有额外记下的新鲜动静。")

    if fault_count > 0:
        sentences.append(f"有 {fault_count} 项运行提醒需要你抽空看一眼。")
    else:
        sentences.append("今天整体运转挺稳当的，有新点子随时叫我。")
    return " ".join(sentences)[:600]


def maybe_enqueue_digest_illustration(
    runtime: Any,
    store: Any,
    *,
    account_id: str,
    char_id: str,
    digest_event: HeartbeatEvent | None,
) -> str | None:
    """Non-blocking hook to plan and enqueue a `daily_digest` illustration via VisualDirector."""
    if runtime is None or digest_event is None or store is None:
        return None
    payload = digest_event.payload if isinstance(digest_event.payload, dict) else {}
    cand = payload.get("illustration_candidate") or {}
    if not cand.get("eligible"):
        return None
    op_images = getattr(runtime, "operation_images", None)
    if op_images is None or not callable(getattr(op_images, "decide", None)):
        return None
    try:
        pol = illustration_policy(store)
        director = VisualDirector(
            embodiment=getattr(runtime, "embodiment", None),
            catalog=getattr(op_images, "catalog", None),
            store=store,
            plugins=getattr(runtime, "plugins", None),
        )
        if director.resolve_image_backend() is None:
            return None
        day_key = str(payload.get("day_key") or "").strip()
        if not day_key:
            return None
        brief = str(payload.get("narrative_brief") or cand.get("prompt_hint") or "").strip()
        plan = director.plan(
            channel_id="daily_digest",
            character_id=char_id,
            draft=brief,
            autonomous=True,
            context={"day_key": day_key, "highlights": payload.get("highlights") or []},
            account_id=account_id,
            use_memes=bool(pol.use_memes),
            generate_images=bool(pol.generate_images),
            preferred_role="illustration",
            preferred_variant=cand.get("preferred_variant") if cand.get("preferred_variant") in ("q", "mature") else None,
            preferred_prompt=str(cand.get("prompt_hint") or brief),
        )
        if not plan.slots or plan.slots[0].source_kind == "text_only":
            return None
        job = op_images.decide(
            {
                "account_id": str(account_id or "studio"),
                "character_id": char_id,
                "channel": "daily_digest",
                "source_id": f"daily_digest:{day_key}",
            },
            request_key=f"daily_digest:{account_id}:{char_id}:{day_key}",
            context={"day_key": day_key, "highlights": payload.get("highlights") or []},
            draft=brief,
        )
        job_id = str(job.get("job_id") or "") or None
        if job_id:
            digest_event.payload["visual_job_id"] = job_id
            if job.get("artifact_id"):
                digest_event.payload["visual_artifact_id"] = job["artifact_id"]
        return job_id
    except Exception:
        return None


def build_daily_digest_event(
    store: Any,
    state_store: HeartbeatStateStore,
    *,
    tz_name: str,
    daily_digest_enabled: bool,
    daily_digest_time: str,
    account_id: str,
    char_id: str,
    persisted_state: dict[str, Any],
    eval_res: dict[str, Any],
    now: float,
    force_brief: bool,
    check_dedup: bool = True,
    brief_generator: Callable[[dict[str, Any]], str] | None = None,
    runtime: Any = None,
) -> HeartbeatEvent | None:
    """Build a once-per-day operations digest HeartbeatEvent when at/after `daily_digest_time`."""
    if not daily_digest_enabled or not daily_digest_time:
        return None
    try:
        zone = ZoneInfo(tz_name)
    except Exception:
        zone = ZoneInfo("Asia/Taipei")
    local_dt = datetime.fromtimestamp(float(now), zone)
    day_key = local_dt.date().isoformat()
    hh, mm = (int(part) for part in daily_digest_time.split(":"))
    if (local_dt.hour, local_dt.minute) < (hh, mm):
        return None
    dedup_key = f"daily_digest:{account_id}:{day_key}"
    if check_dedup and state_store.is_dedup_active(char_id, account_id, dedup_key, now=now):
        return None

    today_start = datetime(local_dt.year, local_dt.month, local_dt.day, tzinfo=zone)
    yesterday_dt = today_start - timedelta(days=1)
    y_start = yesterday_dt.timestamp()
    y_end = today_start.timestamp()
    yesterday_key = yesterday_dt.date().isoformat()

    replies = _count_window(
        store,
        "browsing_intents",
        where="status='published' AND kind IN ('top_level','reply_public','comment')",
        ts_expr="updated_at",
        start=y_start,
        end=y_end,
        account_id=account_id,
    ) + _count_window(
        store,
        "drafts",
        where="status='published'",
        ts_expr="updated_at",
        start=y_start,
        end=y_end,
        account_id=account_id,
    )
    dms = _count_window(
        store,
        "dm_drafts",
        where="status='published'",
        ts_expr="updated_at",
        start=y_start,
        end=y_end,
        account_id=account_id,
    )
    dynamics = _count_window(
        store,
        "dynamic_posts",
        where="status='published'",
        ts_expr="COALESCE(published_at, updated_at)",
        start=y_start,
        end=y_end,
        account_id=account_id,
    )
    likes = _count_window(
        store,
        "browsing_intents",
        where="status='published' AND kind IN ('comment_like','video_like','dynamic_like')",
        ts_expr="updated_at",
        start=y_start,
        end=y_end,
        account_id=account_id,
    )
    coins = _count_window(
        store,
        "browsing_intents",
        where="status='published' AND kind IN ('video_coin','coin')",
        ts_expr="updated_at",
        start=y_start,
        end=y_end,
        account_id=account_id,
    )
    stats_delta, stats_snapshot = _stats_24h_summary(store, account_id, now)
    active_faults = set(persisted_state.get("active_faults") or {}) | {k for k, _ in eval_res["fault_events"]}
    recent_fault_pulses = _count_window(
        store,
        "agent_heartbeat_pulses",
        where="severity='urgent'",
        ts_expr="created_at",
        start=float(now) - 86400.0,
        end=float(now) + 1.0,
        account_id=account_id,
    )
    fault_count = len(active_faults) + len(eval_res["attention_events"]) + recent_fault_pulses
    highlights = _select_window_highlights(
        store,
        character_id=char_id,
        account_id=account_id,
        since=y_start,
        now=now,
        limit=5,
    )
    public_candidates = [h for h in highlights if h.get("scope") == "public" and not h.get("fictional")]
    obs_policy = observation_policy(store)
    illustration_candidate = _build_illustration_candidate(
        highlights,
        illustration_enabled=bool(obs_policy.daily_digest_illustration_enabled),
    )

    total_delivered = replies + dms + dynamics + likes + coins
    has_digest_worthy_highlight = any(h.get("surface_policy") != "silent_store" for h in highlights)
    if (
        total_delivered == 0
        and stats_delta is None
        and stats_snapshot is None
        and fault_count == 0
        and not has_digest_worthy_highlight
        and not force_brief
    ):
        return None

    delivered = {
        "replies": replies,
        "dms": dms,
        "dynamics": dynamics,
        "likes": likes,
        "coins": coins,
    }
    faults = {
        "active": sorted(active_faults),
        "recent_urgent_pulses": recent_fault_pulses,
        "total": fault_count,
    }
    narrative_brief = _build_narrative_brief(
        day_key=day_key,
        yesterday_key=yesterday_key,
        delivered=delivered,
        stats_delta=stats_delta,
        stats_snapshot=stats_snapshot,
        fault_count=fault_count,
        highlights=highlights,
        brief_generator=brief_generator,
    )

    event = HeartbeatEvent(
        kind="daily_digest",
        source="daily_digest",
        dedup_key=dedup_key,
        severity="info",
        title=f"{yesterday_key} 运营日报",
        summary=narrative_brief,
        payload={
            "day_key": day_key,
            "yesterday_key": yesterday_key,
            "delivered": delivered,
            "stats_delta": stats_delta,
            "stats_snapshot": stats_snapshot,
            "faults": faults,
            "highlights": highlights,
            "public_candidates": public_candidates,
            "narrative_brief": narrative_brief,
            "illustration_candidate": illustration_candidate,
            "visual_job_id": None,
            "visual_artifact_id": None,
        },
        created_at=now,
    )
    if runtime is not None and check_dedup:
        maybe_enqueue_digest_illustration(
            runtime,
            store,
            account_id=account_id,
            char_id=char_id,
            digest_event=event,
        )
    return event


def build_daily_digest_view(
    store: Any,
    state_store: HeartbeatStateStore,
    *,
    tz_name: str,
    daily_digest_enabled: bool,
    daily_digest_time: str,
    account_id: str,
    char_id: str,
    persisted_state: dict[str, Any],
    eval_res: dict[str, Any],
    latest_pulse: dict[str, Any] | None,
    now: float,
    brief_generator: Callable[[dict[str, Any]], str] | None = None,
) -> dict[str, Any]:
    """Build a read-only daily operations digest view without mutating dedup state."""
    try:
        zone = ZoneInfo(tz_name)
    except Exception:
        zone = ZoneInfo("Asia/Taipei")
        tz_name = "Asia/Taipei"
    day_key = datetime.fromtimestamp(float(now), zone).date().isoformat()
    digest_event = build_daily_digest_event(
        store,
        state_store,
        tz_name=tz_name,
        daily_digest_enabled=True,
        daily_digest_time="00:00",
        account_id=account_id,
        char_id=char_id,
        persisted_state=persisted_state,
        eval_res=eval_res,
        now=now,
        force_brief=True,
        check_dedup=False,
        brief_generator=brief_generator,
    )
    payload = dict(digest_event.payload) if digest_event is not None else {}
    persisted = get_daily_digest(store, account_id=account_id, character_id=char_id, day_key=day_key)
    dedup_key = f"daily_digest:{account_id}:{day_key}"
    return {
        "enabled": daily_digest_enabled,
        "daily_digest_enabled": daily_digest_enabled,
        "daily_digest_time": daily_digest_time,
        "timezone": tz_name,
        "character_id": char_id,
        "account_id": account_id,
        "day_key": payload.get("day_key", day_key),
        "yesterday_key": payload.get("yesterday_key"),
        "title": digest_event.title if digest_event is not None else f"{day_key} 运营日报",
        "summary": digest_event.summary if digest_event is not None else "",
        "narrative_brief": payload.get("narrative_brief") or (digest_event.summary if digest_event is not None else ""),
        "delivered": payload.get("delivered") or {"replies": 0, "dms": 0, "dynamics": 0, "likes": 0, "coins": 0},
        "stats_delta": payload.get("stats_delta"),
        "stats_snapshot": payload.get("stats_snapshot"),
        "faults": payload.get("faults") or {"active": [], "recent_urgent_pulses": 0, "total": 0},
        "highlights": payload.get("highlights") or [],
        "public_candidates": payload.get("public_candidates") or [],
        "illustration_candidate": payload.get("illustration_candidate") or {
            "eligible": False,
            "reason": "no_real_highlights",
            "preferred_variant": "mature",
            "prompt_hint": "",
        },
        "visual_job_id": persisted.get("visual_job_id") if persisted else None,
        "visual_artifact_id": persisted.get("visual_artifact_id") if persisted else None,
        "emitted_today": state_store.is_dedup_active(char_id, account_id, dedup_key, now=now),
        "latest_pulse": latest_pulse,
    }
