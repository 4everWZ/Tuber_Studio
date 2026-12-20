"""Read-only operations pulse & public video candidate selection helpers."""

from __future__ import annotations

import json


def _raw_browsing(target):
    return getattr(target, "browsing", target)


def _decode_target_json(raw) -> dict:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw:
        return json.loads(raw)
    return {}


def _table_exists(store, table: str) -> bool:
    if store is None:
        return False
    return (
        store.one("SELECT 1 FROM sqlite_master WHERE type IN ('table','view') AND name=?", (table,))
        is not None
    )


def _extract_video_candidate(row: dict, *, source_kind: str) -> dict | None:
    material = _decode_target_json(row.get("material"))
    payload = _decode_target_json(row.get("payload"))
    meta = material.get("metadata") if isinstance(material.get("metadata"), dict) else {}
    if not meta and isinstance(payload.get("metadata"), dict):
        meta = payload["metadata"]
    bvid = str(row.get("bvid") or meta.get("bvid") or "").strip()
    if not bvid:
        return None
    title = str(meta.get("title") or payload.get("title") or bvid).strip()
    owner = str(meta.get("owner") or payload.get("owner") or "").strip()
    owner_uid = str(meta.get("owner_uid") or payload.get("owner_uid") or "").strip()
    duration = float(meta.get("duration") or payload.get("duration") or 0.0)
    tags = [str(t).strip() for t in (meta.get("tags") or payload.get("tags") or ()) if str(t).strip()][:10]
    excerpts: list[str] = []
    for part in material.get("parts") or ():
        if not isinstance(part, dict):
            continue
        for seg in (part.get("segments") or ())[:6]:
            if isinstance(seg, dict) and seg.get("text"):
                excerpts.append(" ".join(str(seg["text"]).split())[:180])
            if len(excerpts) >= 6:
                break
        if len(excerpts) >= 6:
            break
    summary = str(meta.get("description") or payload.get("explanation") or "").strip()[:300]
    if not summary and excerpts:
        summary = " / ".join(excerpts[:3])[:300]
    sources_meta = payload.get("sources") if isinstance(payload.get("sources"), list) else []
    popular = any(isinstance(s, dict) and s.get("source") in {"popular", "recommend", "search"} for s in sources_meta)
    return {
        "bvid": bvid,
        "title": title,
        "owner": owner,
        "owner_uid": owner_uid,
        "duration": duration,
        "tags": tags,
        "url": f"https://www.bilibili.com/video/{bvid}",
        "summary": summary,
        "segments_preview": excerpts,
        "popular": popular,
        "read_state": str(row.get("read_state") or row.get("status") or ("watched" if row.get("decisions") is not None else "")),
        "source_kind": source_kind,
        "scope": "public",
        "updated_at": float(row.get("updated_at") or row.get("created_at") or 0.0),
    }


def latest_completed_video(
    repository, *, account_id: str, character_id: str, as_of: float,
) -> dict | None:
    """Select one watched public source. Never fall back to discovery or another account."""
    if not account_id or not character_id or repository is None:
        return None
    history = getattr(repository.store, "watch_history", None)
    rows = history.progress(account_id=account_id, character_id=character_id,
                            complete=True, as_of=as_of, limit=1) if history else []
    if not rows:
        return None
    progress = rows[0]
    material = progress["material"]
    candidate = _extract_video_candidate(dict(progress, material=material), source_kind="watched_video")
    if not candidate or not candidate["summary"]:
        return None
    return candidate


def select_video_candidates(
    browsing,
    *,
    store=None,
    limit: int = 8,
    query: str | None = None,
) -> list[dict]:
    """Return strictly public watched/discovered Bilibili video candidates for content production."""
    raw = _raw_browsing(browsing) if browsing is not None else None
    db_store = store or getattr(raw, "store", None)
    if db_store is None:
        return []
    account_id = ""
    character_id = ""
    if raw is not None and hasattr(raw, "discovery"):
        scope = raw.discovery.history_scope()
        account_id, character_id = str(scope[0] or ""), str(scope[1] or "")
    candidates: dict[str, dict] = {}
    needle = " ".join((query or "").split()).casefold()

    if _table_exists(db_store, "browsing_video_progress"):
        clauses, params = [], []
        if account_id:
            clauses.append("account_id=?")
            params.append(account_id)
        if character_id:
            clauses.append("character_id=?")
            params.append(character_id)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = db_store.all(
            f"SELECT bvid, material, decisions, updated_at FROM browsing_video_progress {where} "
            "ORDER BY updated_at DESC LIMIT 40",
            tuple(params),
        )
        for row in rows:
            item = _extract_video_candidate(row, source_kind="watched_video")
            if item is not None:
                candidates.setdefault(item["bvid"], item)

    if _table_exists(db_store, "browsing_tasks"):
        rows = db_store.all(
            "SELECT bvid, status, payload, updated_at, created_at FROM browsing_tasks "
            "WHERE bvid IS NOT NULL AND status IN ('selected','viewed_without_comment','evidence_ready','comments_checked') "
            "ORDER BY updated_at DESC LIMIT 40"
        )
        for row in rows:
            item = _extract_video_candidate(row, source_kind="discovered_video")
            if item is not None and item["bvid"] not in candidates:
                candidates[item["bvid"]] = item

    ordered = list(candidates.values())
    if needle:
        ordered = [
            item
            for item in ordered
            if needle in f"{item['bvid']} {item['title']} {' '.join(item['tags'])} {item['summary']}".casefold()
        ]
    ordered.sort(key=lambda item: (bool(item["popular"]), item["updated_at"]), reverse=True)
    return ordered[: max(1, min(int(limit), 30))]


def heartbeat_pulse_snapshot(browsing, *, store=None, hot_limit: int = 6) -> dict:
    """Collect read-only local health & hot-topic signals across Discovery, Inbox, DM, and Dynamics."""
    raw = _raw_browsing(browsing) if browsing is not None else None
    db_store = store or getattr(raw, "store", None)
    if raw is None:
        return {
            "account_id": "",
            "character_id": "",
            "control_state": "off",
            "automatic_ready": False,
            "account_error": None,
            "credentials_configured": False,
            "discovery": {"state": "off", "enabled": False, "error": None, "attention": []},
            "inbox": {
                "state": "off",
                "enabled": False,
                "pending_events": 0,
                "dm_enabled": False,
                "dm_error": None,
                "dm_pending": 0,
                "dm_pending_ids": [],
                "dm_latest_created_at": 0.0,
            },
            "dynamics": {
                "enabled": False,
                "auto_publish": False,
                "pending_review": 0,
                "pending_ids": [],
                "pending_latest_created_at": 0.0,
                "uncertain": 0,
                "error": None,
            },
            "writes": {"uncertain_count": 0, "uncertain_ids": []},
            "liveness": {"last_progress_at": 0.0, "actionable_backlog": 0},
            "hot_topics": select_video_candidates(None, store=db_store, limit=hot_limit),
        }

    ops_policy = raw.operations.policy() if hasattr(raw, "operations") else {}
    discovery_obj = getattr(raw, "discovery", None)
    scoped_account = str(discovery_obj.history_scope()[0] or "") if discovery_obj is not None else ""
    account_id = str(getattr(raw, "account", None) or ops_policy.get("account_id") or scoped_account or "")
    character_id = str((getattr(getattr(raw, "runtime", None), "character", None) or {}).get("id") or "")
    control_state = raw.control_state(ops_policy) if hasattr(raw, "control_state") else "off"
    disc_state = discovery_obj.state if discovery_obj is not None else "off"
    disc_enabled = bool(getattr(discovery_obj, "enabled", False))
    disc_error = getattr(raw, "last_error", None) or getattr(discovery_obj, "error", None)
    disc_attention = getattr(discovery_obj, "attention", None)
    read_gate = getattr(raw, "read_gate", None)
    disc_cooldown = None
    if read_gate is not None:
        gate_info = read_gate.status(account_id).get("discovery_backoff") or {}
        disc_cooldown = gate_info.get("until")

    inbox_info = raw.inbox_status() if hasattr(raw, "inbox_status") else {"enabled": False, "state": "off", "pending_events": 0, "dm_enabled": False}
    messages_svc = getattr(raw, "messages", None)
    dm_error = None  # Private delivery incidents are pushed by the originating task.
    dm_pending = 0
    dm_pending_ids: list[str] = []
    dm_latest_created_at = 0.0
    if db_store is not None and _table_exists(db_store, "dm_actionable_drafts"):
        dm_rows = db_store.all(
            "SELECT id, created_at FROM dm_actionable_drafts d WHERE account_id=? AND character_id=? "
            "AND status IN ('pending_review','queued','publish_uncertain') "
            "AND NOT EXISTS(SELECT 1 FROM operation_send_queue q "
            "WHERE q.channel='messages' AND q.source_id=CAST(d.id AS TEXT)) "
            "ORDER BY created_at DESC, id DESC", (account_id, character_id),
        )
        dm_pending = len(dm_rows)
        dm_pending_ids = [str(row["id"]) for row in dm_rows]
        if dm_rows:
            dm_latest_created_at = max(float(row["created_at"] or 0.0) for row in dm_rows)

    dynamics_svc = getattr(raw, "dynamics", None)
    dyn_policy = dynamics_svc.policy() if dynamics_svc is not None and hasattr(dynamics_svc, "policy") else {}
    dyn_error = getattr(dynamics_svc, "error", None)
    dyn_pending = dyn_uncertain = 0
    dyn_pending_ids: list[str] = []
    dyn_pending_latest_created_at = 0.0
    if db_store is not None and _table_exists(db_store, "dynamic_posts"):
        p_rows = db_store.all(
            "SELECT id, created_at FROM dynamic_posts "
            "WHERE account_id=? AND character_id=? AND status IN ('pending_review','approved') "
            "ORDER BY created_at DESC, id DESC", (account_id, character_id),
        )
        u_row = db_store.one(
            "SELECT COUNT(*) AS n FROM dynamic_posts WHERE account_id=? AND character_id=? AND status='publish_uncertain'",
            (account_id, character_id),
        )
        dyn_pending = len(p_rows)
        dyn_pending_ids = [str(row["id"]) for row in p_rows]
        if p_rows:
            dyn_pending_latest_created_at = max(float(row["created_at"] or 0.0) for row in p_rows)
        dyn_uncertain = int(u_row["n"]) if u_row else 0

    uncertain_writes = 0
    uncertain_ids: list[str] = []
    if db_store is not None and _table_exists(db_store, "operation_write_attempts"):
        u_rows = db_store.all(
            "SELECT token FROM operation_write_attempts WHERE account_id=? AND resolved_status='uncertain' "
            "ORDER BY started_at DESC, token DESC", (account_id,),
        )
        uncertain_writes = len(u_rows)
        uncertain_ids = [str(row["token"]) for row in u_rows]

    acct_svc = getattr(raw, "bilibili_account", None)
    creds_ok = bool(getattr(acct_svc, "credentials_configured", False))
    acct_status = acct_svc.status() if (acct_svc is not None and callable(getattr(acct_svc, "status", None))) else {}
    acct_error: str | None = None
    if isinstance(acct_status, dict):
        raw_err = acct_status.get("error")
        if isinstance(raw_err, str) and raw_err.strip():
            acct_error = raw_err.strip()
        elif acct_status.get("state") in {"expired", "restricted", "error"}:
            acct_error = f"B站账号状态异常：{acct_status['state']}"
    if not acct_error and acct_svc is not None:
        raw_attr = getattr(acct_svc, "account_error", None) or getattr(acct_svc, "error", None)
        if isinstance(raw_attr, str) and raw_attr.strip():
            acct_error = raw_attr.strip()
    last_progress_candidates: list[float] = []
    for candidate_ts in (
        getattr(raw, "last_progress_at", None),
        getattr(discovery_obj, "last_run_at", None),
        getattr(messages_svc, "last_sync", None),
    ):
        if isinstance(candidate_ts, (int, float)) and candidate_ts > 0:
            last_progress_candidates.append(float(candidate_ts))
    if db_store is not None:
        for tbl, col, cond in (
            ("browsing_intents", "MAX(updated_at)", "1=1"),
            ("browsing_events", "MAX(timestamp)", "status NOT IN ('pending','queued')"),
            ("dm_inbox", "MAX(received_at)", "1=1"),
            ("dm_drafts", "MAX(updated_at)", "1=1"),
            ("dynamic_posts", "MAX(updated_at)", "1=1"),
        ):
            if _table_exists(db_store, tbl):
                row_ts = db_store.one(f"SELECT {col} AS ts FROM {tbl} WHERE {cond}")
                if row_ts and row_ts["ts"] is not None and float(row_ts["ts"]) > 0:
                    last_progress_candidates.append(float(row_ts["ts"]))
    last_progress_at = max(last_progress_candidates, default=0.0)
    actionable_backlog = int(inbox_info.get("pending_events") or 0) + int(dm_pending) + int(dyn_pending)

    blockers = list(getattr(raw, "blockers", ()) or ())
    return {
        "account_id": account_id,
        "character_id": character_id,
        "control_state": control_state,
        "automatic_ready": bool(creds_ok and not blockers and not uncertain_writes and not inbox_info.get("write_restriction")),
        "account_error": acct_error,
        "credentials_configured": creds_ok,
        "blockers": blockers,
        "liveness": {
            "last_progress_at": last_progress_at,
            "actionable_backlog": actionable_backlog,
        },
        "discovery": {
            "state": disc_state,
            "enabled": disc_enabled,
            "error": disc_error,
            "attention": [disc_attention] if disc_attention else [],
            "read_cooldown_until": disc_cooldown,
        },
        "inbox": {
            "state": inbox_info.get("state", "off"),
            "enabled": bool(inbox_info.get("enabled")),
            "pending_events": int(inbox_info.get("pending_events") or 0),
            "dm_enabled": bool(inbox_info.get("dm_enabled")),
            "dm_error": dm_error,
            "dm_pending": dm_pending,
            "dm_pending_ids": dm_pending_ids,
            "dm_latest_created_at": dm_latest_created_at,
        },
        "dynamics": {
            "enabled": bool(dyn_policy.get("enabled", False)),
            "auto_publish": bool(dyn_policy.get("auto_publish", False)),
            "pending_review": dyn_pending,
            "pending_ids": dyn_pending_ids,
            "pending_latest_created_at": dyn_pending_latest_created_at,
            "uncertain": dyn_uncertain,
            "error": dyn_error,
        },
        "writes": {
            "uncertain_count": uncertain_writes,
            "uncertain_ids": uncertain_ids,
        },
        "hot_topics": select_video_candidates(raw, store=db_store, limit=hot_limit),
    }
