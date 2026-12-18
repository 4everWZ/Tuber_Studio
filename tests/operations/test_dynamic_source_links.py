"""Public dynamic link projection must never discard evidence from draft sources."""

import pytest

from tests.support.operations_helpers import service as service
from tuber_studio.core.store import dump
from tuber_studio.operations.channels.dynamics.materials import default_link_source_ids, source_links
from tuber_studio.operations.channels.dynamics.publisher import Dynamics
from tuber_studio.operations.channels.dynamics.turns import _match_grounded_sources
from tuber_studio.operations.kernel.closeout_material import closeout_dynamic_sources

VIDEO = "https://www.bilibili.com/video/BV13S4i6fE82"
FIRST = VIDEO + "#reply31"
SECOND = VIDEO + "#reply42"
OTHER = "https://www.bilibili.com/video/BV1d8pU6xEZX#reply53"


def test_closeout_video_title_alone_cannot_bind_unrelated_floors():
    title = "这场古装戏里的时间到底是怎么管理的"
    quotes = ["拿扇子的手始终压着袖口", "角落还有个群演忘记摘眼镜", ""]
    events = closeout_dynamic_sources({"editorial_items": [
        {"source_id": str(i), "kind": "public_comment", "title": title, "excerpt": text,
         "url": f"{VIDEO}#reply{i+1}", "status": "public_visible", "occurred_at": 1}
        for i, text in enumerate(quotes)
    ]})
    assert _match_grounded_sources(title, events)[:2] == ([], [])
    assert _match_grounded_sources(f"《{title}》{quotes[1]}", events)[:2] == (["1"], ["1"])


def test_default_slots_prefer_one_permalink_per_video_and_preserve_source_order():
    sources = [{"id": str(i), "source_url": url} for i, url in enumerate((VIDEO, FIRST, SECOND, OTHER))]
    assert default_link_source_ids(sources) == ["1", "3"]
    assert default_link_source_ids(sources, ["2", "1", "3"]) == ["2", "3"]
    row = {"sources": sources, "presentation": {"link_source_ids": ["0", "1", "2", "3"]}}
    assert Dynamics._comment_links(row) == [FIRST, OTHER]
    assert Dynamics._outgoing_text(row, "袖口。") == f"袖口。\n\n原评论：{FIRST}\n原评论：{OTHER}"
    assert Dynamics._outgoing_text(row, "袖口。", link_source_ids=[]) == "袖口。"
    assert Dynamics._edit_caption(row, f"袖口。\n\n原评论：{FIRST}\n原评论：{SECOND}") == "袖口。"
    assert row["presentation"]["link_source_ids"] == ["0", "1", "2", "3"]


def test_closeout_snapshot_and_legacy_card_keep_each_floor_but_show_one_link():
    refs = [{"source_url": FIRST}, {"source_url": SECOND}]
    closeout = {"id": "closeout", "closeout_id": 1, "references": refs}
    row = {"sources": [closeout], "presentation": {"link_source_ids": ["closeout"]}}
    assert Dynamics._comment_links(row) == [FIRST]
    assert source_links(closeout) == [FIRST, SECOND]
    legacy = {"comment_card": {"legacy": True, "comments": [{"url": SECOND}, {"url": FIRST}]}}
    assert Dynamics._comment_links(legacy) == [SECOND]
    assert len(legacy["comment_card"]["comments"]) == 2


def test_preview_and_edited_payload_use_their_own_caption_without_merging_unrelated_urls():
    third_party = "https://example.org/video/BV13S4i6fE82"
    references = [FIRST, SECOND, third_party, "https://t.bilibili.com/123#reply4"]
    row = {
        "content": f"看这里 {VIDEO}?p=2",
        "source_comment_card": {"links": [{"url": url} for url in references]},
    }
    assert Dynamics._comment_links(row) == references[2:]
    assert Dynamics._outgoing_text(row, row["content"]).count("BV13S4i6fE82") == 2
    assert FIRST in Dynamics._outgoing_text(row, "看这里")
    assert FIRST not in Dynamics._outgoing_text(row, f"刚发现 {SECOND}")


def test_inline_dynamic_url_must_match_a_whole_link_not_an_id_prefix():
    short = "https://t.bilibili.com/1"
    longer = short + "0"
    reply = short + "#reply32"
    row = {"source_comment_card": {"links": [{"url": url} for url in (short, longer, reply)]}}
    assert Dynamics._comment_links(row, caption=f"看这里 {longer}。") == [short, reply]
    assert Dynamics._comment_links(row, caption=f"看这里 {reply}，还有吗？") == [short, longer]
    assert Dynamics._comment_links(row, caption=f"{short} 和 {longer}") == [reply]


def _history_post(service, status, *, outgoing=None, receipt=None):
    sources = [{"id": str(i), "source_url": url} for i, url in enumerate((FIRST, SECOND))]
    payload = dump({"token": "internal", "payload": {"text": outgoing}}) if outgoing is not None else None
    return service.store.execute(
        "INSERT INTO dynamic_posts(account_id,character_id,character_version,content,source_ids,sources,"
        "presentation,status,receipt,send_payload,created_at,updated_at) VALUES('100','whale',1,'袖口。',?,?,?,?,?,?,1,1)",
        (dump(["0", "1"]), dump(sources), dump({"image_choice": "text_only", "link_source_ids": ["0", "1"]}),
         status, dump(receipt or {"dynamic_id": "123"}) if status == "published" else None, payload),
    ).lastrowid


@pytest.mark.parametrize("status", ["published", "publishing", "publish_uncertain"])
def test_historical_footer_preserves_the_recorded_request_not_a_new_projection(service, status):
    body = f"袖口。\n\n原评论：{SECOND}\n原评论：{FIRST}"
    post_id = _history_post(service, status, outgoing=body)
    record = service._post(post_id)
    assert record["outgoing_links"] == [SECOND, FIRST]
    assert "send_payload" not in record
    assert service.list_posts()[0]["outgoing_links"] == record["outgoing_links"]
    # Preparing a new draft/edit with the same evidence must still use the current policy.
    assert Dynamics._outgoing_text(record, "新版。") == f"新版。\n\n原评论：{FIRST}"
    assert record["source_ids"] == ["0", "1"]


def test_historical_links_follow_confirmed_edit_not_original_or_pending_revision(service):
    original = f"袖口。\n\n原评论：{FIRST}\n原评论：{SECOND}"
    post_id = _history_post(service, "published", outgoing=original)
    service.store.execute("UPDATE dynamic_posts SET content='修订稿。' WHERE id=?", (post_id,))
    for identity, platform, status, outgoing in (
        ("edited", "123", "applied", f"修订稿。\n\n原评论：{SECOND}"),
        ("pending", "123", "pending_verification", f"修订稿。\n\n原评论：{FIRST}"),
        ("other", "321", "applied", "修订稿。"),
    ):
        service.store.execute(
            "INSERT INTO dynamic_edits(request_id,post_id,account_id,character_id,platform_id,original,caption,outgoing,status)"
            " VALUES(?,?,'100','whale',?,'{}','修订稿。',?,?)", (identity, post_id, platform, outgoing, status),
        )
    assert service._post(post_id)["outgoing_links"] == [SECOND]
    duplicate = _history_post(service, "duplicate")
    service.store.execute("UPDATE dynamic_posts SET content='修订稿。',duplicate_of=? WHERE id=?", (post_id, duplicate))
    assert service._post(duplicate)["outgoing_links"] == [SECOND]
    service.store.execute("UPDATE dynamic_edits SET outgoing='修订稿。' WHERE request_id='edited'")
    assert service._post(post_id)["outgoing_links"] == []


def test_history_without_payload_respects_receipt_then_legacy_selection_while_new_drafts_merge(service):
    receipt = {"dynamic_id": "123", "text": f"袖口。\n\n原评论：{SECOND}"}
    confirmed = _history_post(service, "published", receipt=receipt)
    legacy = _history_post(service, "published")
    draft = _history_post(service, "pending_review")
    assert service._post(confirmed)["outgoing_links"] == [SECOND]
    assert service._post(legacy)["outgoing_links"] == [FIRST, SECOND]
    assert service._post(draft)["outgoing_links"] == [FIRST]
