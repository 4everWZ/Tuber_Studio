"""Public dynamic link projection must never discard evidence from draft sources."""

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
