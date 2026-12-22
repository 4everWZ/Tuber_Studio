"""Narrow automatic reply permission for a verified incoming mention."""

from ...core.identity import owner_uids


def owner_mentions_enabled(config):
    return not config.get("review_session_id") and all(
        config.get(key) is True
        for key in (
            "owner_mention_auto_publish",
            "inbox_enabled",
            "mentions_enabled",
            "mention_reply_enabled",
            "reply_enabled",
        )
    )


def owner_mention_source(account, character, event, target, thread):
    """Use the exact platform comment, never a name, another turn or the notification label alone."""
    owners = owner_uids(character)
    account = str(account or "")
    if not owners or not account or owners[0] == account:
        return False
    source = thread.get("source") or {}
    observed = thread.get("target") or {}
    if (
        event.get("kind") not in {"mention", "reply", "own_comment"}
        or str(thread.get("account_id")) != account
        or str(event.get("account_id")) != account
        or str(event.get("sender_uid")) != owners[0]
        or str(source.get("author_uid")) != owners[0]
        or not target.get("parent")
        or str(source.get("comment_id")) != str(target["parent"])
        or str(event.get("comment_id")) != str(target["parent"])
        or any(
            str(observed.get(k)) != str(target.get(k))
            for k in ("oid", "type", "root", "parent", "bvid", "dynamic_id")
        )
    ):
        return False
    return any(
        str(item.get("comment_id")) == str(target["parent"])
        and str(item.get("thread_id")) == str(target["root"])
        and str(item.get("platform_user_id") or item.get("user_id")) == owners[0]
        and any(isinstance(m, dict) and str(m.get("uid")) == account for m in item.get("mentions") or ())
        for item in thread.get("items") or ()
    )


def owner_mention_allowed(row, config, character):
    """Recheck the saved authorization basis against the active binding and effective policy."""
    target = row["target"]
    event = target.get("source_event") or {}
    owners = owner_uids(character)
    return bool(
        row["kind"] == "reply_public"
        and row.get("source_pipeline") == "inbox"
        and owner_mentions_enabled(config)
        and owners
        and str(target.get("recipient")) == str(event.get("sender_uid")) == owners[0]
        and str(target.get("owner_mention_reply")) == str(event.get("account_id")) == str(row["account_id"])
        and str(event.get("comment_id")) == str(target.get("parent"))
        and not target.get("mentions")
    )


def revoke_owner_mention_replies(store):
    """A later opt-in must not release previously queued replies."""
    store.execute(
        "UPDATE browsing_intents SET auto_authorized=0 "
        "WHERE kind='reply_public' AND status='pending_review' AND auto_authorized=1 "
        "AND json_extract(target,'$.owner_mention_reply') IS NOT NULL"
    )
