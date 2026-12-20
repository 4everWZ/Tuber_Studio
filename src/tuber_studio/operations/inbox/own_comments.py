"""Account-owned publication scans and idempotent ingestion."""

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


async def collect_own_dynamics(browsing, row, metrics):
    """Collect recent comments on the account's own dynamics into `browsing_events`."""
    account = row["account_id"]
    cutoff = max(int(browsing.started_at), int(browsing.operations.policy()["enabled_at"] or 0))
    try:
        targets = await browsing._read(browsing.adapter.own_dynamics, account)
    except BilibiliAccountExpired:
        raise
    except PlatformReadError as error:
        if error.kind != "restricted" or not hasattr(browsing.adapter, "own_dynamic_target"):
            raise
        metrics["own_dynamic_error"] = public_error(error)
        metrics["failures"] += 1
        receipts = browsing.store.all(
            "SELECT DISTINCT CAST(json_extract(receipt,'$.dynamic_id') AS TEXT) AS dynamic_id FROM dynamic_posts "
            "WHERE account_id=? AND status='published' AND json_extract(receipt,'$.dynamic_id') IS NOT NULL "
            "ORDER BY published_at DESC, id DESC LIMIT 3",
            (account,),
        )
        targets = [{"dynamic_id": receipt["dynamic_id"]} for receipt in receipts]
    for target in targets:
        try:
            if "oid" not in target:
                target = await browsing._read(browsing.adapter.own_dynamic_target, account, target["dynamic_id"])
            items = await browsing._read(browsing.adapter.fetch_dynamic_comments, target)
        except BilibiliAccountExpired:
            raise
        except (ValueError, TimeoutError) as error:
            metrics["own_dynamic_comment_error"] = public_error(error)
            metrics["failures"] += 1
            continue
        browsing._check_round(row)
        enqueue_own_comments(browsing, account, cutoff, target, items)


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
