"""Only an approved, public activity title and the character's proposed reflection enter a draft."""

from ....infra.platforms.bilibili.dynamics import validate_text


def save_reflection(dynamics, character, account, identity, title, text):
    if "://" in text or "@" in text:
        raise ValueError("活动感想不附带链接或点名")
    source_id = "campaign:" + identity
    source = {"id": source_id, "type": "platform_campaign", "text": title}
    data = {
        "action": "post", "reason": "参加活动后的公开感想", "content": validate_text(text),
        "source_ids": [source_id], "link_source_ids": [], "mentions": [], "illustration": "none",
        "next_evaluation_seconds": 1800, "presentation": {"image_choice": "text_only", "link_source_ids": []},
    }
    decision = dynamics._save_decision(character, True, data, [source], account_id=account,
                                       schedule=False, decide_image=False)
    return decision["post_id"]
