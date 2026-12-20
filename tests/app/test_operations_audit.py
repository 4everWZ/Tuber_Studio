"""Run the project skill against the actual router with isolated credentials."""

import json
import runpy
import time
from pathlib import Path

import pytest

from tests.support.agenda_browser import run_browser_studio
from tests.support.fake_comment_assignment import Channel, bind_studio

SCRIPT = Path(__file__).resolve().parents[2] / ".agents/skills/tuber-operations-audit/scripts/audit.py"


def test_real_router_and_skill_agree_on_read_endpoints(settings, monkeypatch):
    audit = runpy.run_path(str(SCRIPT))
    channel = Channel()

    def check(origin, token):
        reader = audit["Reader"](origin, token, 10)
        result = audit["collect"](reader, time.time() - 3600, time.time(), private=True)
        assert token not in json.dumps(result)
        failed = {k: v for k, v in result["checks"].items() if not v["ok"]}
        assert not failed, failed
        assert result["scope_stable_at_endpoints"]
        assert result["checks"]["health"]["summary"]["healthy"]
        assert result["checks"]["private_drafts"]["summary"]["account_character_inbox_all_time"] == {}
        assert result["checks"]["fault_letters"]["summary"]["returned"] == 0
        channels = result["checks"]["social_access"]["summary"]["channels"]
        assert {"qq", "weixin", "weixin_ilink"} <= {c["channel"] for c in channels}
        assert "decisions" in result["checks"]

    def bind(state, adapter, patch):
        bind_studio(state, adapter, patch)
        state.browsing.account = adapter.account

    run_browser_studio(settings, monkeypatch, channel, check, bind=bind)
    assert not channel.sent


def test_private_aggregate_cohorts_redact_unknown_labels_and_separate_notification_clocks():
    audit = runpy.run_path(str(SCRIPT))
    secret = "redaction-fixture"
    scope = (secret, "role", 2)
    draft = {"account_id": secret, "character_id": "role", "character_version": 2, "source_kind": "message",
             "platform": "bilibili", "inbound_kind": "user", "updated_at": 100, "text": secret, "historical": True}
    inbox = {"platform": "bilibili", "source_kind": "user", "messages": 10, "conversations": 4, "historical": 3}
    payload = {"account_id": secret, "character_id": "role",
               "inbound_counts": [inbox, inbox | {"platform": secret, "source_kind": secret}],
               "users": [inbox | {"recent": 99}, inbox | {"recent": 110, "display_name": secret}],
               "drafts": [draft, draft | {"updated_at": 200}, draft | {"character_version": 1},
                          draft | {"source_kind": "comment"}]}
    private = audit["private_summary"](payload, scope, 100, 200)
    assert private["account_character_inbox_all_time"]["bilibili/user"]["messages"] == 10
    assert private["latest_inbox_sample"]["conversations_with_latest_in_window"] == {"bilibili/user": 1}
    assert private["reply_drafts_updated_in_window_by_inbound"] == {"bilibili/user": 1}
    assert private["historical_reply_drafts_updated_in_window"] == 1
    account = {"profile": {"id": "qq"}, "state": "connected", "account_id": secret, "name": secret,
               "qr_image": secret, "enabled": True, "last_sync": 120, "owner_uid": secret, "capabilities": ["group"]}
    social = audit["social_summary"]({
        "channels": [account, account | {"profile": {"id": secret}, "state": secret}],
        "conversations": [{"channel": "qq", "last_source_kind": "group", "updated_at": 100, "last_text": secret},
                          {"channel": secret, "last_source_kind": secret, "updated_at": 200}],
        "policy": {"channels": {"qq": {"mode": "auto", "capabilities": ["direct", secret]}}},
    }, 100, 200)
    assert social["channels"][0]["grants"] == {"direct": True, "group": False, "proactive_direct": False}
    assert social["conversations_last_updated_in_window_by_last_source"] == {"qq/group": 1}
    letter = {"updated_at": 110, "closed_at": None, "state": "waiting", "stage": "sync", "reason": secret}
    mail = {"received_at": 90, "read_at": 101, "decision": "accepted", "target": "direct/qq", "notified_at": 150}
    faults = audit["fault_summary"]([
        letter | {"mail": mail},
        letter | {"mail": mail | {"target": "chat", "decision": "recorded", "notified_at": 200}},
        letter | {"updated_at": 200, "mail": mail | {"decision": "verified", "target": secret}},
        letter | {"state": secret, "mail": mail | {"decision": "uncertain", "target": secret, "notified_at": None}},
        letter | {"mail": None},
    ], 100, 200)
    assert faults["without_mail_receipt"] == 1
    assert faults["current_mail_decisions"]["uncertain"] == 1
    assert faults["states_updated_in_window"]["waiting"] == 3
    assert faults["mail_received_in_window"] == 0 and faults["mail_read_in_window"] == 4
    assert faults["notice_receipts_in_window"] == {"direct/qq/accepted": 1, "other_or_unknown/verified": 1}
    assert secret not in json.dumps([private, social, faults])
    with pytest.raises(ValueError):
        audit["private_summary"](payload, ("other", "role", 2), 100, 200)


def test_private_legacy_http_and_denied_or_missing_routes(monkeypatch):
    monkeypatch.syspath_prepend(str(SCRIPT.parent))
    audit = runpy.run_path(str(SCRIPT))
    helpers = runpy.run_path(str(SCRIPT.with_name("test_audit.py")))
    responses = helpers["fixture"]()
    with helpers["server"](responses) as (base, seen):
        def collect(enabled):
            return audit["collect"](audit["Reader"](base, helpers["SECRET"], 2), 100, 200, private=enabled)["checks"]

        collect(False)
        assert not any(any(key in path for key in ("/social", "/messages", "/fault-letters")) for _, path, _ in seen)
        legacy = collect(True)
        assert legacy["private_drafts"]["summary"]["account_character_inbox_all_time"] is None
        for key in ("social_access", "fault_letters"):
            assert legacy[key]["available"] is False and legacy[key]["summary"] is None
        responses["/api/v1/operations/social"] = (403, helpers["SECRET"])
        responses["/api/v1/agent/fault-letters?limit=50"] = (302, helpers["SECRET"])
        denied = collect(True)
        assert not denied["social_access"]["ok"] and denied["social_access"]["http_status"] == 403
        assert not denied["fault_letters"]["ok"] and denied["fault_letters"]["http_status"] == 302
        assert all(method == "GET" and path != "/token-leak" for method, path, _ in seen)
        assert helpers["SECRET"] not in json.dumps(denied)


def test_dynamic_mentions_separate_literal_text_from_verified_receipt_and_deduplicate():
    audit = runpy.run_path(str(SCRIPT))
    base = dict(account_id="a", character_id="c", character_version=1, status="published", published_at=120)
    one = base | {"content": "署名 @private", "receipt": {"dynamic_id": "1"}}
    two = base | {"receipt": {"dynamic_id": "2", "mention_status": "verified", "mention_uids": [87132, "87132"]}}
    three = base | {"receipt": {"dynamic_id": "3", "mention_status": "unknown", "mention_uids": [12]}}
    rows = [one, two, two, three, one | {"published_at": 200}, two | {"character_version": 2},
            one | {"receipt": None}, one | {"published_at": 200, "receipt": {"dynamic_id": "4"}}]
    result = audit["dynamic_summary"](rows, ("a", "c", 1), 100, 200, "published")
    assert result["mentions"] == {
        "distinct_published_ids": 3,
        "posts_with_literal_at": 1,
        "posts_with_verified_mentions": 1,
        "posts_with_literal_at_without_verified_mentions": 1,
        "verified_post_recipient_pairs": 1,
        "distinct_verified_recipients": 1,
    }
    assert all(field not in json.dumps(result) for field in ("private", "87132"))
