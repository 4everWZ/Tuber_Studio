"""Receipts remain a domain capability rather than direct L2 cross-domain SQL."""

import inspect

from tuber_studio.persona.context import delivery


def test_context_delivery_depends_on_injected_receipt_verifier():
    source = inspect.getsource(delivery)
    assert not any(table in source for table in ("dm_drafts", "meme_assets", "FROM drafts", "JOIN comments"))
    assert delivery.comment_delivery(object(), 'comments:["100","platform","resource","floor"]',
                                     {"id": "role", "version": 1}, "comment:1") is None
    assert delivery.dm_delivery(object(), 'dm:["platform","100","200"]',
                                {"id": "role", "version": 1}, "dm:1") is None
