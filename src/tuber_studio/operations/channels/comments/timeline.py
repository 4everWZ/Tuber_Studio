"""Verified discussion participants, reply relationships, and public comment evidence timeline."""

import inspect
import json
import math
import time
from datetime import datetime
from functools import partial

from ....core.models import content_hash
from ....infra.platforms.bilibili.urls import COMMENT_ID, VIDEO_ID, comment_href, public_discussion_url
from ...kernel.inputs import bind_response_actors
from ...kernel.quotas import publication_time
from ...kernel.visit_archive import archived_visits

__all__ = [
    "COMMENT_ID",
    "VIDEO_ID",
    "comment_activity",
    "comment_href",
    "comment_is_third_party",
    "comment_source",
    "comment_thread",
    "thread_schema",
    "comment_thread_context",
    "confirmed_bot_comment_ids",
    "ensure_comment_timeline",
    "merge_continuous_comments",
    "observe_thread",
    "operator_reply",
    "public_discussion_url",
    "read_scoped_thread",
    "resource_key",
    "scoped_thread_context",
    "source_discussion",
]


async def read_scoped_thread(store, reader, target, scope, *, invoke=None):
    call = partial(invoke, reader) if invoke else reader
    if "checkpoint" not in inspect.signature(reader).parameters:
        return await call(target)
    resource = scope.get("oid") or scope.get("bvid")
    key = "browsing_thread_scan:" + content_hash([
        scope.get("account_id"), scope.get("resource_type"), resource, scope.get("root"), scope.get("parent"),
    ])
    result = await call(target, resume=store.get(key), checkpoint=lambda value: store.set(key, value))
    store.execute("DELETE FROM kv WHERE key=?", (key,))
    return result


def comment_source(item):
    # These four fields are the durable CommentProgress source-hash contract.
    return {
        "comment_id": str(item["comment_id"]),
        "author_uid": str(item.get("user_id") or item.get("platform_user_id") or ""),
        "author_name": str(item.get("username") or item.get("display_name") or ""),
        "text": str(item.get("text") or item.get("content") or ""),
    }


def _account_observation(store, account, character, resource, root, *, comment=None, parent=None):
    if not (store and account and character and resource and _id(root) and _id(comment or parent)):
        return None
    if not _table(store, "browsing_comment_timeline"):
        return None
    column = "comment_id" if comment else "parent_comment_id"
    return store.one(
        "SELECT comment_id,root_id AS thread_id,parent_comment_id,author_uid AS platform_user_id,"
        "author_name AS display_name,text,created_at FROM browsing_comment_timeline "
        f"WHERE account_id=? AND character_id=? AND resource=? AND root_id=? AND author_uid=? AND {column}=? "
        "ORDER BY created_at DESC,comment_id DESC LIMIT 1",
        (str(account), character, resource, root, str(account), comment or parent),
    )


def operator_reply(items, target, account, *, store=None, character_id=None):
    """Only an observed same-account reply addressed directly to this source counts."""
    root, parent = str(target["root"]), str(target["parent"])
    match = next((item for item in items if (
        str(item.get("thread_id")) == root
        and str(item.get("parent_comment_id")) == parent
        and item.get("parent_verified") is not False
        and comment_source(item)["author_uid"] == str(account)
    )), None)
    if match or not store:
        return match
    prior = _account_observation(store, account, character_id, resource_key(target), root, parent=parent)
    if prior and not any(str(item.get("comment_id")) == prior["comment_id"] for item in items):
        return prior
    return None


def confirmed_bot_comment_ids(store, account_id, character_id, resource, root_id):
    """Return receipt-backed OC comments and replies on this discussion floor."""
    root = _id(root_id)
    if not (store and account_id and character_id and resource and root):
        return set()
    return {
        item["comment_id"]
        for item in _receipts(store, resource, root, account_id, character_id)
        if item.get("publication") == "confirmed"
    }


def scoped_thread_context(store, row, item, items, target, *, resource_author_uid=None):
    """Recover only previously observed account speech linked by a verified parent edge."""
    account, character = row.get("account_id"), row.get("character_id")
    resource, root = resource_key(target), str(target["root"])
    confirmed = confirmed_bot_comment_ids(store, account, character, resource, root)
    by_id = {str(r["comment_id"]): r for r in items
             if r.get("comment_id") and str(r.get("thread_id") or r["comment_id"]) == root}
    source = by_id.get(str(item["comment_id"]), item)
    parent = _id(source.get("parent_comment_id")) if source.get("parent_verified") is not False else None
    if parent and parent not in by_id:
        previous = _account_observation(store, account, character, resource, root, comment=parent)
        if previous:
            # A remembered remark is context, never a live publication target or citation.
            position = next((i for i, entry in enumerate(items) if entry is source), 0)
            items = [*items[:position], previous | {"previously_observed": True}, *items[position:]]
    context = comment_thread_context(
        item, items, target, account_id=account, resource_author_uid=resource_author_uid, confirmed_ids=confirmed,
    )
    # Only a native UID on the actual source counts, regardless of who wrote it.
    if account and any(
        isinstance(m, dict) and str(m.get("uid") or "") == str(account)
        for m in context["addressing"]["source_mentions"]
    ):
        context["work_invitation"] = True
    return context


def comment_thread_context(
    item,
    items,
    target,
    *,
    account_id=None,
    resource_author_uid=None,
    confirmed_ids=(),
    character_name=None,
):
    comment_id, root_id = str(item["comment_id"]), str(target["root"])
    timeline = [row for row in items if str(row.get("thread_id") or row.get("comment_id")) == root_id]
    by_id = {str(row["comment_id"]): row for row in timeline if row.get("comment_id")}
    actual = by_id.get(comment_id, item)
    confirmed_set = {str(cid) for cid in (confirmed_ids or ())}
    resolved_role_name = str(character_name or "").strip() or "当前角色"

    def parent_of(row):
        if row.get("parent_verified") is False:
            return None
        parent = row.get("parent_comment_id")
        return str(parent) if parent not in (None, "", 0, "0") else None

    def speaker_role(row):
        uid = str(comment_source(row)["author_uid"] or "")
        cid = str(row.get("comment_id") or "")
        if account_id and uid == str(account_id):
            if cid in confirmed_set:
                return resolved_role_name
            return "同账号发言（执笔人未确认）"
        if resource_author_uid and uid == str(resource_author_uid):
            return "UP主"
        return "评论者"

    def present(row, identity):
        if row is None:
            return {"comment_id": identity, "author_uid": None, "author_name": "", "text": "",
                    "root_id": root_id, "parent_comment_id": None, "mentions": [], "available": False}
        return comment_source(row) | {
            "root_id": str(row.get("thread_id") or row["comment_id"]),
            "parent_comment_id": parent_of(row),
            "parent_verified": row.get("parent_verified", "parent_comment_id" in row or str(row["comment_id"]) == root_id),
            "mentions": list(row.get("mentions") or []),
            "available": not row.get("previously_observed"),
        }

    parent_id = parent_of(actual)
    root = by_id.get(root_id, item if comment_id == root_id else None)
    parent = by_id.get(parent_id) if parent_id else None
    if len(timeline) <= 16:
        window = timeline
    else:
        # Keep the actual conversation path even when unrelated viewers flood the tail.
        keep = {root_id} & by_id.keys()
        cursor = actual
        while cursor and len(keep) < 16:
            cid = str(cursor["comment_id"])
            if cid in keep:
                break
            keep.add(cid)
            cursor = by_id.get(parent_of(cursor))
        for cid in reversed(by_id):
            if len(keep) >= 16:
                break
            keep.add(cid)
        window = [row for cid, row in by_id.items() if cid in keep]
    return {
        "source": comment_source(item),
        "target": target,
        "root": present(root, root_id),
        "parent": present(parent, parent_id) if parent_id else None,
        "timeline": [present(row, str(row["comment_id"])) | {
            "is_root": str(row["comment_id"]) == root_id,
            "is_target": str(row["comment_id"]) == comment_id,
            "speaker_role": speaker_role(row),
        } for row in window],
        "items": [row for row in timeline if not row.get("previously_observed")],
        **({"grouped_comments": [present(row, str(row["comment_id"])) for row in item["grouped_comments"]]}
           if item.get("grouped_comments") else {}),
        "addressing": {
            "source_mentions": list(actual.get("mentions") or []),
            "source_parent_comment_id": parent_id,
            "source_parent_verified": actual.get("parent_verified", "parent_comment_id" in actual or comment_id == root_id),
            "source_root_comment_id": root_id,
        },
    }


def comment_is_third_party(thread, account_id, *, character=None, social_lookup=None, trusted_uids=()):
    participants = {key: thread[key] for key in ("source", "parent", "addressing") if key in thread}
    bound = bind_response_actors(
        {"thread": participants},
        {"account_uid": account_id},
        character=character,
        social_lookup=social_lookup,
        trusted_uids=trusted_uids,
    )
    addressing = bound["thread"]["addressing"]
    if addressing.get("owner_summon") or (bound.get("actor_identity") or {}).get("is_owner"):
        return False
    return (
        addressing["conversation_nature"] == "third_party_dialogue"
        and not addressing["is_explicitly_mentioned"]
        and not addressing["is_reply_to_self"]
        and any(actor["uid"] and actor["relation_to_self"] == "other" for actor in addressing["addressed_to"])
    )


def _id(value):
    value = str(value)
    return value if COMMENT_ID.fullmatch(value) else None


def _json(value):
    if isinstance(value, dict):
        return value
    try:
        result = json.loads(value)
        return result if isinstance(result, dict) else {}
    except (TypeError, ValueError):
        return {}


def _timestamp(value):
    try:
        result = float(value)
    except (TypeError, ValueError):
        try:
            parsed = datetime.fromisoformat(value)
            return parsed.timestamp() if parsed.tzinfo else None
        except (TypeError, ValueError, OverflowError):
            return None
    return result if math.isfinite(result) and 0 < result < 253402300800 else None


def _table(store, table):
    return store.one("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)) is not None


def resource_key(target):
    if VIDEO_ID.fullmatch(str(target.get("bvid"))):
        return target["bvid"]
    if target.get("resource_type") == "article" or target.get("type") == 12:
        if identifier := _id(target.get("article_id") or target.get("oid")):
            return "article:" + identifier
    if target.get("resource_type") == "dynamic" or target.get("type") in (11, 17):
        if identifier := _id(target.get("dynamic_id") or target.get("oid")):
            return "dynamic:" + identifier
    return None


def ensure_comment_timeline(store):
    if not _table(store, "browsing_comment_observations"):
        store.db.execute(
            "CREATE TABLE IF NOT EXISTS browsing_comment_timeline("
            "account_id TEXT,character_id TEXT,resource TEXT,root_id TEXT,comment_id TEXT,"
            "parent_comment_id TEXT,author_uid TEXT,author_name TEXT,text TEXT,created_at REAL,"
            "resource_author_uid TEXT,PRIMARY KEY(account_id,character_id,resource,root_id,comment_id))"
        )
        store.db.execute(
            "CREATE TABLE IF NOT EXISTS browsing_comment_observations("
            "account_id TEXT,character_id TEXT,resource TEXT,root_id TEXT,comment_id TEXT,via TEXT,"
            "round_id TEXT,observed_at REAL,"
            "PRIMARY KEY(account_id,character_id,resource,root_id,comment_id,via,round_id))"
        )
        store.db.execute(
            "CREATE INDEX IF NOT EXISTS browsing_comment_observations_recent ON "
            "browsing_comment_observations(account_id,character_id,observed_at)"
        )
        store.db.execute(
            "CREATE INDEX IF NOT EXISTS browsing_comment_observations_round ON "
            "browsing_comment_observations(round_id)"
        )


def observe_thread(store, row, resource, items, *, via, resource_author_uid=None):
    """Persist only platform-verified public rows, with independent discovery sources."""
    if (row.get("preview") and not row.get("config", {}).get("full_video")) or not (
        resource and items and row.get("account_id") and row.get("character_id")
    ):
        return
    ensure_comment_timeline(store)
    entries, observations = [], []
    now = time.time()
    for item in items:
        identifier = _id(item.get("comment_id"))
        root = _id(item.get("thread_id")) or identifier
        if not identifier:
            continue
        source = comment_source(item)
        if not _id(source["author_uid"]):
            continue
        parent = _id(item.get("parent_comment_id")) if item.get("parent_verified") is not False else None
        key = (str(row["account_id"]), row["character_id"], resource, root, identifier)
        entries.append((*key, parent, source["author_uid"], source["author_name"], source["text"],
                        _timestamp(item.get("created_at")), _id(resource_author_uid)))
        observations.append((*key, via, row.get("round_id") or row.get("id"), now))
    if entries:
        def _persist():
            store.db.executemany(
                "INSERT INTO browsing_comment_timeline VALUES(?,?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(account_id,character_id,resource,root_id,comment_id) DO UPDATE SET "
                "parent_comment_id=COALESCE(excluded.parent_comment_id,browsing_comment_timeline.parent_comment_id),"
                "author_uid=excluded.author_uid,author_name=excluded.author_name,text=excluded.text,"
                "created_at=COALESCE(excluded.created_at,browsing_comment_timeline.created_at),"
                "resource_author_uid=COALESCE(excluded.resource_author_uid,browsing_comment_timeline.resource_author_uid)",
                entries,
            )
            store.db.executemany(
                "INSERT INTO browsing_comment_observations VALUES(?,?,?,?,?,?,?,?) "
                "ON CONFLICT(account_id,character_id,resource,root_id,comment_id,via,round_id) DO UPDATE SET "
                "observed_at=excluded.observed_at",
                observations,
            )

        if store.db.in_transaction:
            _persist()
        else:
            with store.db:
                _persist()


def comment_activity(store, account_id, character_id, *, start, end, round_id=None):
    with store.read_snapshot():
        return _read_comment_activity(store, account_id, character_id, start=start, end=end, round_id=round_id)


def _read_comment_activity(store, account_id, character_id, *, start, end, round_id=None):
    if not _table(store, "browsing_comment_observations"):
        return []
    rows = store.all(
        "SELECT resource,root_id,round_id,MAX(observed_at) AS observed_at FROM browsing_comment_observations "
        "WHERE account_id=? AND character_id=? AND observed_at>=? AND observed_at<? "
        "AND (? IS NULL OR round_id=?) GROUP BY resource,root_id,round_id ORDER BY observed_at DESC",
        (str(account_id), character_id, start, end, round_id, round_id),
    )
    merged = {(r["resource"], r["root_id"], r["round_id"]): r for r in rows}
    for res, root, _, seen, rnd in archived_visits(store, account_id, character_id, start, end, round_id):
        key = (res, root, rnd)
        if key not in merged or merged[key]["observed_at"] < seen:
            merged[key] = dict(resource=res, root_id=root, round_id=rnd, observed_at=seen)
    return sorted(merged.values(), key=lambda r: r["observed_at"], reverse=True)


def thread_schema(store):
    """One schema inspection per projection. Never cache rows or credentials."""
    tables = {row["name"] for row in store.all("SELECT name FROM sqlite_master WHERE type='table'")}
    return {
        name: {col[1] for col in store.db.execute(f"PRAGMA table_info({name})")}
        if name in {"drafts", "browsing_intents"} else set()
        for name in tables
    }


def comment_thread(store, resource, root_id, *, account_id=None, character_id=None, schema=None):
    """Merge platform observations, historical imports and confirmed send receipts."""
    root_id = _id(root_id)
    result = {"resource": resource, "root_id": root_id, "resource_author_uid": None,
              "root_author_uid": None, "comments": []}
    if not root_id or not comment_href(resource):
        return result
    comments = {}

    def add(identifier, *, via=None, **details):
        if not (identifier := _id(identifier)):
            return
        item = comments.setdefault(identifier, {
            "comment_id": identifier, "parent_comment_id": None, "author_uid": None, "author_name": "",
            "text": "", "created_at": None, "href": comment_href(resource, identifier),
            "discovered_via": [], "publication": None, "round_id": None,
        })
        item.update({key: value for key, value in details.items() if value is not None and value != ""})
        if via and via not in item["discovered_via"]:
            item["discovered_via"].append(via)

    if schema is None:
        schema = thread_schema(store)
    if "comments" in schema:
        for item in store.all(
            "SELECT comment_id,parent_comment_id,platform_user_id,display_name,content,created_at "
            "FROM comments WHERE platform='bilibili' AND video_id=? AND thread_id=?", (resource, root_id),
        ):
            add(item["comment_id"], via="imported", parent_comment_id=_id(item["parent_comment_id"]),
                author_uid=_id(item["platform_user_id"]), author_name=item["display_name"],
                text=item["content"], created_at=_timestamp(item["created_at"]))
    if account_id and character_id and "browsing_comment_observations" in schema:
        scope = (str(account_id), character_id, resource, root_id)
        for item in store.all(
            "SELECT * FROM browsing_comment_timeline WHERE account_id=? AND character_id=? AND resource=? "
            "AND root_id=?", scope,
        ):
            add(item["comment_id"], parent_comment_id=item["parent_comment_id"],
                author_uid=item["author_uid"], author_name=item["author_name"], text=item["text"],
                created_at=item["created_at"])
            if item["resource_author_uid"]:
                result["resource_author_uid"] = item["resource_author_uid"]
        for item in store.all(
            "SELECT comment_id,via FROM browsing_comment_observations WHERE account_id=? AND character_id=? "
            "AND resource=? AND root_id=? GROUP BY comment_id,via ORDER BY MIN(observed_at),via", scope,
        ):
            add(item["comment_id"], via=item["via"])
    for item in _receipts(store, resource, root_id, account_id, character_id, schema):
        add(item["comment_id"], **{key: value for key, value in item.items() if key != "comment_id"})
    for item in _event_replies(store, resource, root_id, account_id, character_id, schema):
        current = comments.get(str(item["comment_id"]), {})
        if current.get("publication") != "confirmed":
            add(item["comment_id"], **{key: value for key, value in item.items() if key != "comment_id"})
    if account_id:
        for item in comments.values():
            if item["author_uid"] == str(account_id) and not item["publication"]:
                item["publication"] = "same_account"
    result["root_author_uid"] = comments.get(root_id, {}).get("author_uid")
    result["comments"] = sorted(comments.values(), key=lambda item: (
        item["created_at"] is None, item["created_at"] or 0, int(item["comment_id"]),
    ))
    return result


def _receipts(store, resource, root, account, character, schema=None):
    if not account or not character:
        return
    if schema is None:
        schema = thread_schema(store)
    if "browsing_intents" in schema:
        bvid = None if resource.startswith(("dynamic:", "article:")) else resource
        intent_cols = schema["browsing_intents"]
        vis_sel = ",visibility" if "visibility" in intent_cols else ",NULL AS visibility"
        # Keep the two indexed lookups separate. A combined OR makes SQLite scan
        # every intent for this account and character once per observed floor.
        fields = "SELECT id,round_id,text,receipt,target,status,updated_at" + vis_sel
        select = fields + " FROM browsing_intents WHERE account_id=? AND character_id=? AND "
        scope = (str(account), character)
        rows = store.all(
            select + "kind='top_level' AND status='published' AND json_valid(receipt) "
            "AND json_extract(target,'$.bvid')=? "
            "AND CAST(COALESCE(json_extract(receipt,'$.rpid'),json_extract(receipt,'$.comment_id')) AS TEXT)=? "
            "UNION ALL " + select + "kind='reply_public' AND status IN ('published','operator_replied') "
            "AND json_valid(target) AND CAST(json_extract(target,'$.root') AS TEXT)=? AND "
            "(json_extract(target,'$.bvid')=? OR (NULLIF(json_extract(target,'$.bvid'),'') IS NULL AND "
            "CASE WHEN json_extract(target,'$.resource_type')='article' THEN 'article:'||json_extract(target,'$.oid') "
            "ELSE 'dynamic:'||COALESCE(json_extract(target,'$.dynamic_id'),json_extract(target,'$.oid')) END=?))",
            (*scope, bvid, root, *scope, root, bvid, resource),
        )
        for row in rows:
            target = _json(row["target"])
            discussion = target.get("source_discussion") or {}
            if (not discussion and row["status"] == "published" and _id(target.get("parent"))
                    and _id(target.get("recipient")) and target.get("source_text")
                    and _id(_json(row["receipt"]).get("rpid"))):
                yield {"comment_id": target["parent"], "author_uid": _id(target["recipient"]),
                       "author_name": target.get("recipient_name"), "text": target["source_text"]}
            for anchor in (discussion.get("parent") or {}, discussion.get("source") or {}):
                if anchor.get("comment_id"):
                    yield {"comment_id": anchor["comment_id"], "parent_comment_id": _id(anchor.get("parent_comment_id")),
                           "author_uid": _id(anchor.get("author_uid")), "author_name": anchor.get("author_name"),
                           "text": anchor.get("text"), "created_at": _timestamp(anchor.get("created_at"))}
            if item := _reply(row, target, account):
                yield item
    if "drafts" in schema and "comments" in schema:
        columns = schema["drafts"]
        if "account_id" not in columns:
            return
        draft_vis = ",d.visibility" if "visibility" in columns else ",NULL AS visibility"
        for row in store.all(
            "SELECT d.id,d.text,d.status,d.updated_at,d.receipt,d.answer_check" + draft_vis + ",c.comment_id "
            "FROM drafts d JOIN comments c ON c.id=d.comment_id WHERE d.account_id=? AND d.character_id=? "
            "AND c.platform='bilibili' AND c.video_id=? AND c.thread_id=? "
            "AND d.status IN ('published','operator_replied')",
            (str(account), character, resource, root),
        ):
            check = _json(row["answer_check"])
            if item := _reply(row, check | {"parent": row["comment_id"]}, account):
                yield item


def _event_replies(store, resource, root, account, character, schema):
    if not account or not character or "browsing_events" not in schema:
        return
    # Older notification rows only bind a role after the canonical key is saved.
    from ...kernel.control import canonical_intent

    for row in store.all(
        "SELECT source_key,payload FROM browsing_events WHERE account_id=? AND status='operator_replied' "
        "AND CAST(json_extract(payload,'$.root') AS TEXT)=?", (str(account), root),
    ):
        payload = _json(row["payload"])
        identifier = _id(payload.get("comment_id") or payload.get("parent"))
        if not identifier or resource_key(payload) != resource:
            continue
        canonical_resource = resource
        if resource.startswith("dynamic:"):
            canonical_resource = "dynamic:" + str(payload.get("oid"))
        if row["source_key"] != canonical_intent("bilibili", canonical_resource, identifier, character):
            continue
        if item := _reply({"status": "operator_replied"}, payload | {"parent": identifier}, account):
            yield item


def _reply(row, target, account):
    receipt = _json(row.get("receipt"))
    identity = target.get("generation_identity") or {}
    observed = target.get("account_reply") or {}
    if row["status"] == "published" and receipt.get("code", 0) == 0:
        identifier = _id(receipt.get("rpid") or receipt.get("comment_id"))
        if identifier:
            return {"comment_id": identifier, "parent_comment_id": _id(target.get("parent")),
                    "author_uid": str(account), "author_name": identity.get("account_display_name"),
                    "text": row["text"], "round_id": row.get("round_id"),
                    "created_at": publication_time(receipt, row["updated_at"]), "publication": "confirmed",
                    "visibility": row.get("visibility")}
    if row["status"] == "operator_replied" and _id(observed.get("comment_id")) and str(observed.get("author_uid")) == str(account):
        return {"comment_id": observed["comment_id"], "parent_comment_id": _id(target.get("parent")),
                "author_uid": str(account), "author_name": observed.get("author_name"), "text": observed.get("text"),
                "created_at": _timestamp(observed.get("created_at")), "publication": "same_account"}


def _extract_timestamp(item):
    """Extract numeric Unix timestamp from common comment item keys."""
    for key in ("created_at", "ctime", "pubdate", "time", "timestamp"):
        val = item.get(key)
        if isinstance(val, (int, float)) and val > 0:
            return float(val)
        if isinstance(val, str):
            try:
                return float(val)
            except ValueError:
                pass
    return None


def source_discussion(source_row, context, items):
    """Build compact source and parent discussion snapshot for a comment intent."""
    def snapshot(row, parent):
        return comment_source(row) | {"created_at": row.get("created_at"), "parent_comment_id": parent}

    verified = context.get("parent") or {}
    parent_id = verified.get("comment_id")
    parent = next(
        (item for item in items if verified.get("available") and str(item["comment_id"]) == str(parent_id)),
        None,
    )
    source = snapshot(source_row, context.get("addressing", {}).get("source_parent_comment_id"))
    if parent is None:
        return {"source": source}
    return {"source": source, "parent": snapshot(parent, verified.get("parent_comment_id"))}


def merge_continuous_comments(items, time_window_seconds=600):
    """Group adjacent sources from the same author/thread without synthesizing a platform comment."""
    def addressing(item):
        mentions = item.get("mentions") or []
        uid = item.get("user_id") or item.get("platform_user_id")
        if not uid or item.get("parent_verified") is False or any(not mention.get("uid") for mention in mentions):
            return None
        return (
            str(uid),
            str(item.get("thread_id") or item["comment_id"]),
            str(item.get("parent_comment_id") or "0"),
            frozenset(str(mention["uid"]) for mention in mentions),
        )

    groups = []
    for item in items:
        timestamp = _extract_timestamp(item)
        group = groups[-1] if groups else []
        signature = addressing(item)
        if group and len(group) < 8 and timestamp is not None and signature and signature == addressing(group[-1]):
            times = [_extract_timestamp(previous) for previous in group]
            if all(value is not None and abs(timestamp - value) <= time_window_seconds for value in times):
                group.append(item)
                continue
        groups.append([item])
    result = []
    for group in groups:
        if len(group) == 1:
            result.append(dict(group[0]))
        else:
            group.sort(key=_extract_timestamp)
            result.append(dict(group[-1], grouped_comments=group))
    return result
