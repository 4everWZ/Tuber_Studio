"""Optional small structured decision, independent of reply prose and identities."""

import json

from .gallery_search import shortlist


def usage_scope(channel, account_id, character_id, peer=""):
    account = str(account_id or "")
    session = f"{channel}:{account}:{character_id}"
    return dict(
        channel=channel, account_id=account, character_id=character_id,
        session_key=f"{session}:{peer}" if peer else session,
    )


async def select_meme(runtime, catalog, character, event, text, *, mode="direct_message", usage=None):
    if mode not in {"direct_message", "dynamic"}:
        raise ValueError("未知表情使用场景")
    items = catalog.list(character, usage_scope="all_channels") if mode == "dynamic" else catalog.list(character)
    candidates = shortlist(items, text, event["text"], store=catalog.store, **(usage or {}))
    if not candidates:
        return None
    schema = catalog.selection_schema(character, candidates=candidates)
    purpose = (
        "按公开动态正文的情绪选择一张配图，正文、来源和署名随动态保留。"
        if mode == "dynamic"
        else "私信是简单问候、致谢或情绪互动时，可以用一张表情代替文字。解释、引用或其他重要信息使用文字回复。"
    )
    value = await runtime.operation_llm.generate_json(
        [
            {
                "role": "system",
                "content": purpose + catalog.selection_prompt(character, candidates=candidates),
            },
            {
                "role": "user",
                "content": json.dumps(
                    {"incoming": event["text"], "text_alternative": text, "mode": mode,
                     "interaction": event.get("interaction")}, ensure_ascii=False
                ),
            },
        ],
        schema,
        max_tokens=2048,
    )
    selected = catalog.select(value, character, offered_ids={item["asset_id"] for item in candidates})
    if selected is not None and mode == "dynamic" and selected.get("usage_scope", "all_channels") != "all_channels":
        raise ValueError("该表情仅限互动渠道（评论/私信），不能用于公开动态")
    return selected
