"""Verified gallery destinations from the active direct-message account."""

from ..attachments.usage import message_scope


def upload_targets(messages):
    account = messages.display_account_id()
    if not account:
        return
    role = messages.runtime.character["id"]
    rows = messages.store.all(
        "SELECT account_id,character_id,platform,platform_user_id,MAX(display_name) AS name "
        "FROM dm_user_inbox WHERE character_id=? AND account_id=? GROUP BY platform,platform_user_id "
        "ORDER BY MAX(sent_at) DESC", (role, account),
    )
    for row in rows:
        yield f"{row['platform']} · {row['name'] or row['platform_user_id']}", message_scope(row)


def draft_audience(messages, identity, character_id):
    row = messages.store.one("SELECT * FROM dm_drafts WHERE id=?", (identity,))
    role = messages.runtime.character
    if (not row or row["status"] not in {"pending_review", "approved", "copied", "rejected"}
            or not row.get("platform_user_id") or not row.get("account_id")
            or row["account_id"] != messages.display_account_id()
            or role["id"] != character_id or row["character_id"] != character_id
            or row["character_version"] != role["version"]):
        raise ValueError("私信草稿已变化，无法使用此会话的素材")
    if messages._check_sharing(row):
        raise ValueError("此私信仅允许文字")
    return message_scope(row)
