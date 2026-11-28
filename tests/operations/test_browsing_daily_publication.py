import pytest

from tests.support.operations_helpers import browsing as browsing
from tests.support.operations_helpers import finished
from tuber_studio.operations.kernel.models import ResponseDecision


async def test_daily_publication_limit_counts_main_and_thread_successes_and_keeps_extra_drafts(
    browsing, monkeypatch
):
    await browsing.configure({"max_replies_per_video": 2, "recipient_cooldown_seconds": 0})
    await finished(browsing, preview=True)
    main = browsing.intents()[0]
    row = browsing.repo.round(main["round_id"])
    replies = []
    for parent, author in (("501", "300"), ("502", "301")):
        replies.append(
            browsing.publication._intent(
                row,
                "reply_public",
                {
                    "type": 1,
                    "oid": "42",
                    "bvid": main["target"]["bvid"],
                    "root": parent,
                    "parent": parent,
                    "recipient": author,
                    "source_text": "盐水怎么把鸡蛋托起来的？",
                },
                ResponseDecision(
                    action="reply_public",
                    text="盐水密度变大，鸡蛋就浮起来啦。",
                    reason="specific_detail",
                    evidence_ids=main["evidence"],
                ),
                main["material_keys"],
                main["evidence"],
            )
        )
    assert all(replies)
    assert (
        browsing.runtime.browsing_quotas.reply_status("100", row["character_id"], main["target"]["bvid"], 2)[
            "published"
        ]
        == 0
    )

    async def read_reply(target):
        return {"author_uid": target["recipient"], "text": target["source_text"]}

    monkeypatch.setattr(browsing.adapter, "read_video_reply", read_reply, raising=False)
    for intent in (main, replies[0]):
        browsing.review(intent["id"], "approve")
        assert (await browsing.publish(intent["id"]))["status"] == "published"
    browsing.review(replies[1]["id"], "approve")
    with pytest.raises(ValueError, match="今日回复上限"):
        await browsing.publish(replies[1]["id"])
    assert len(browsing.adapter.sent) == 2
    extra = browsing.store.one("SELECT status FROM browsing_intents WHERE id=?", (replies[1]["id"],))
    assert extra["status"] == "approved"


async def test_unified_unlimited_setting_overrides_hidden_legacy_comment_hour_limit(browsing, monkeypatch):
    browsing.store.set("comment_policy", {"max_replies_per_hour": 1, "max_replies_per_day": 1})
    await browsing.configure(
        {"max_per_hour": 0, "max_per_day": 0, "max_replies_per_video": 0, "recipient_cooldown_seconds": 0}
    )
    await finished(browsing, preview=True)
    main = browsing.intents()[0]
    row = browsing.repo.round(main["round_id"])
    reply = browsing.publication._intent(
        row,
        "reply_public",
        {
            "type": 1,
            "oid": "42",
            "bvid": main["target"]["bvid"],
            "root": "601",
            "parent": "601",
            "recipient": "300",
            "source_text": "盐水需要多少？",
        },
        ResponseDecision(
            action="reply_public",
            reason="specific_detail",
            text="加一点盐试试，看鸡蛋的变化。",
            evidence_ids=main["evidence"],
        ),
        main["material_keys"],
        main["evidence"],
    )

    async def source(target):
        return {"author_uid": target["recipient"], "text": target["source_text"]}

    monkeypatch.setattr(browsing.adapter, "read_video_reply", source, raising=False)
    for intent in (main, reply):
        browsing.review(intent["id"], "approve")
        assert (await browsing.publish(intent["id"]))["status"] == "published"
    assert len(browsing.adapter.sent) == 2


async def test_draft_stage_per_video_cap_counts_pending_approved_published_and_recovers_stale_reading(browsing):
    from tuber_studio.operations.kernel.quotas import DailyReplyLimitReached

    await browsing.configure({"max_replies_per_video": 2, "recipient_cooldown_seconds": 0})
    await finished(browsing, preview=True)
    main = browsing.intents()[0]
    row = browsing.repo.round(main["round_id"])
    bvid = "BV1cap2drafts"
    for idx in range(2):
        intent = browsing.publication._intent(
            row,
            "reply_public",
            {"type": 1, "oid": "1", "bvid": bvid, "root": str(10 + idx), "parent": str(10 + idx), "recipient": str(300 + idx), "source_text": "你好"},
            ResponseDecision(action="reply_public", text=f"草稿 {idx}", reason="specific_detail", evidence_ids=main["evidence"]),
            main["material_keys"],
            main["evidence"],
        )
        if idx == 1:
            browsing.review(intent["id"], "approve")
    assert browsing.repo.active_video_reply_count(row, bvid) == 2
    assert browsing.comment_admission.review_reply_limit_reached(row, bvid) is True
    auto_row = {
        **row,
        "preview": 0,
        "config": {**row["config"], "reply_enabled": True, "reply_auto_publish": True},
    }
    with browsing.comment_admission.slot(auto_row, "reply_public", bvid=bvid) as blocked:
        assert isinstance(blocked, DailyReplyLimitReached)

    # max_replies_per_video=0 means unlimited.
    row_unlimited = {**row, "config": {**row["config"], "max_replies_per_video": 0}}
    assert browsing.comment_admission.review_reply_limit_reached(row_unlimited, bvid) is False

    # Stale 'reading' beyond 30m with no active task recovers to 'viewed'; recent remains 'reading'.
    now = 1_700_000_000.0
    browsing.store.execute(
        "INSERT INTO browsing_video_progress(account_id,character_id,bvid,material,decisions,read_state,updated_at) VALUES(?,?,?,?,?,'reading',?)",
        (row["account_id"], row["character_id"], "BV1stale", "[]", "[]", now - 1900),
    )
    browsing.store.execute(
        "INSERT INTO browsing_video_progress(account_id,character_id,bvid,material,decisions,read_state,updated_at) VALUES(?,?,?,?,?,'reading',?)",
        (row["account_id"], row["character_id"], "BV1fresh", "[]", "[]", now - 60),
    )
    recovered = browsing.repo.recover_stale_reading(now=now)
    assert recovered == 1
    assert browsing.store.one("SELECT read_state FROM browsing_video_progress WHERE bvid='BV1stale'")["read_state"] == "viewed"
    assert browsing.store.one("SELECT read_state FROM browsing_video_progress WHERE bvid='BV1fresh'")["read_state"] == "reading"
