"""Account-owned publication scans and idempotent ingestion."""

import json
import time

from ...core.models import content_hash
from ...core.store import dump
from ...infra.inference.providers import public_error
from ...infra.platforms.bilibili.client import BilibiliAccountExpired, PlatformReadError
from ..channels.comments.scanner import category


async def collect_own_comments(browsing, row, metrics):
    """Collect recent comments on the account's own uploaded videos into `browsing_events`."""
    account = row["account_id"]
    cutoff = max(int(browsing.started_at), int(browsing.operations.policy()["enabled_at"] or 0))
    for video in await browsing._read(browsing.adapter.own_uploads, account):
        try:
            result = await browsing._read(browsing.adapter.fetch, video["bvid"], newest=True)
        except BilibiliAccountExpired:
            raise
        except (ValueError, TimeoutError) as error:
            metrics["own_upload_comment_error"] = public_error(error)
            metrics["failures"] += 1
            continue
        browsing._check_round(row)
        enqueue_own_comments(
            browsing,
            account,
            cutoff,
            {"resource_type": "video", "oid": video["aid"], "bvid": video["bvid"]},
            result["items"],
        )


def _remember_targets(store, scope, targets, root=""):
    with store.db:
        store.db.executemany(
            "INSERT OR IGNORE INTO inbox_dynamic_pages(scope,dynamic_id,root,target) VALUES(?,?,?,?)",
            [(scope, target["dynamic_id"], root, dump(target)) for target in targets],
        )


async def _refresh_dynamic_list(browsing, row, scope, saved, metrics):
    account, adapter, store = row["account_id"], browsing.adapter, browsing.store
    page_reader = getattr(adapter, "own_dynamics_page", None)
    try:
        if callable(page_reader):
            # Refresh the first page even while walking a deep account history.
            offset = "" if saved.get("check_head") else saved.get("offset", "")
            result = await browsing._read(page_reader, account, offset=offset)
            targets = result["items"]
            if not saved.get("check_head"):
                saved["offset"] = result["next_offset"]
            saved["check_head"] = bool(offset and saved["offset"])
        else:
            targets = await browsing._read(adapter.own_dynamics, account)
    except BilibiliAccountExpired:
        raise
    except PlatformReadError as error:
        if error.kind != "restricted" or not hasattr(adapter, "own_dynamic_target"):
            raise
        metrics["own_dynamic_error"] = public_error(error)
        metrics["failures"] += 1
        receipts = store.all(
            "SELECT DISTINCT CAST(json_extract(receipt,'$.dynamic_id') AS TEXT) AS dynamic_id FROM dynamic_posts "
            "WHERE account_id=? AND status='published' AND json_extract(receipt,'$.dynamic_id') IS NOT NULL "
            "ORDER BY published_at DESC,id DESC LIMIT 20 OFFSET ?", (account, saved.get("receipt_offset", 0)),
        )
        saved["receipt_offset"] = saved.get("receipt_offset", 0) + 20 if len(receipts) == 20 else 0
        targets = [{"dynamic_id": receipt["dynamic_id"]} for receipt in receipts]
    browsing._check_round(row)
    _remember_targets(store, scope, targets)
    store.set(scope, saved)


async def _read_dynamic_page(browsing, row, job, cutoff):
    store, account, adapter = browsing.store, row["account_id"], browsing.adapter
    target, root, page = json.loads(job["target"]), job["root"], job["page"]
    if "oid" not in target:
        target = await browsing._read(adapter.own_dynamic_target, account, target["dynamic_id"])
    read_page = getattr(adapter, "dynamic_comments_page", None)
    if callable(read_page):
        result = await browsing._read(read_page, target, page=page, root=root)
        items, next_page = result["items"], result["next_page"]
    else:
        items, next_page = await browsing._read(adapter.fetch_dynamic_comments, target), None
    browsing._check_round(row)
    enqueue_own_comments(browsing, account, cutoff, target, items)
    if not root and callable(read_page):
        for item in items:
            if item["comment_id"] == item["thread_id"] and item.get("reply_count") != 0:
                _remember_targets(store, job["scope"], [target], str(item["comment_id"]))
    # Do not checkpoint a page until all event and descendant inserts have committed.
    # Interrupted pages are idempotent on replay. Page one always precedes deeper continuation.
    resume = job["resume"]
    if page == 1:
        advance = max(next_page, resume) if next_page else 1
        resume = 1
    else:
        advance, resume = 1, next_page or 1
    store.execute(
        "UPDATE inbox_dynamic_pages SET page=?,resume=?,target=?,error=NULL WHERE scope=? AND dynamic_id=? AND root=?",
        (advance, resume, dump(target), job["scope"], job["dynamic_id"], root),
    )


async def collect_own_dynamics(browsing, row, metrics):
    """Round-robin account resources and floors with durable independent cursors."""
    store = browsing.store
    scope = "inbox_dynamic_scan:" + dump([row["account_id"], row["character_id"], row["config"].get("review_session_id")])
    store.execute(
        "CREATE TABLE IF NOT EXISTS inbox_dynamic_pages(scope TEXT,dynamic_id TEXT,root TEXT,target TEXT,"
        "page INTEGER DEFAULT 1,resume INTEGER DEFAULT 1,checked REAL DEFAULT 0,error TEXT,"
        "PRIMARY KEY(scope,dynamic_id,root))"
    )
    store.execute(
        "CREATE INDEX IF NOT EXISTS inbox_dynamic_order ON inbox_dynamic_pages(scope, checked)"
    )
    saved = store.get(scope, {})
    enabled = int(browsing.operations.policy()["enabled_at"] or 0)
    cutoff = max(enabled, saved.get("cutoff", int(browsing.started_at)))
    saved["cutoff"] = cutoff
    try:
        await _refresh_dynamic_list(browsing, row, scope, saved, metrics)
    except BilibiliAccountExpired:
        raise
    except (ValueError, TimeoutError) as error:
        metrics["own_dynamic_error"] = public_error(error)
        metrics["failures"] += 1
    for floors, budget in ((False, 3), (True, 1)):
        jobs = store.all(
            "SELECT * FROM inbox_dynamic_pages WHERE scope=? AND (root<>'')=? ORDER BY checked,rowid LIMIT ?",
            (scope, floors, budget),
        )
        for job in jobs:
            browsing._check_round(row)
            key = (scope, job["dynamic_id"], job["root"])
            if not store.execute(
                "UPDATE inbox_dynamic_pages SET checked=(SELECT MAX(checked)+1 FROM inbox_dynamic_pages WHERE scope=?) "
                "WHERE scope=? AND dynamic_id=? AND root=? AND checked=?",
                (scope, *key, job["checked"]),
            ).rowcount:
                continue
            try:
                await _read_dynamic_page(browsing, row, job, cutoff)
            except BilibiliAccountExpired:
                raise
            except (ValueError, TimeoutError) as error:
                metrics["own_dynamic_comment_error"] = public_error(error)
                metrics["failures"] += 1
                store.execute(
                    "UPDATE inbox_dynamic_pages SET error=? WHERE scope=? AND dynamic_id=? AND root=?",
                    (public_error(error), *key),
                )


def enqueue_own_comments(browsing, account, cutoff, target, items):
    if harvester := getattr(browsing.runtime, "meme_harvester", None):
        try:
            harvester.enqueue_comment_attachments(
                items, bvid=target.get("bvid"), dynamic_id=target.get("dynamic_id")
            )
        except Exception:
            pass
    for comment in items:
        timestamp = int(comment["created_at"])
        author = str(comment["platform_user_id"])
        if timestamp < cutoff or author == account or category(comment["content"], comment.get("attachments") or []) == "spam":
            continue
        comment_id = str(comment["comment_id"])
        identity = "own:" + content_hash([account, target["resource_type"], str(target["oid"]), comment_id])
        event = target | {
            "event_id": identity,
            "kind": "own_comment",
            "account_id": account,
            "sender_uid": author,
            "sender_name": comment["display_name"],
            "root": str(comment["thread_id"]),
            "parent": comment_id,
            "comment_id": comment_id,
            "timestamp": timestamp,
            "source_text": comment["content"],
        }
        inserted = browsing.store.execute(
            "INSERT OR IGNORE INTO browsing_events VALUES(?,?,?,?,?,'received',?,NULL,?)",
            (identity, account, "own_comment", comment_id, timestamp, dump(event), time.time()),
        )
        if inserted.rowcount:
            browsing.interactions_changed.set()
