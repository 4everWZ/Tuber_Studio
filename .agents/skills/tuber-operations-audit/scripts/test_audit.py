"""Exercise the GET-only redaction and cohort report with an isolated HTTP server."""

import json
import threading
from contextlib import contextmanager
from datetime import date
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from audit import Reader, automation_summary, collect

SECRET = "synthetic-sensitive-marker"
SCOPE = {"account_id": SECRET, "character_id": SECRET, "character_version": 7}
START, STOP = 100, 200


def row(**fields):
    return SCOPE | {"created_at": START, "updated_at": 150, "text": SECRET, "id": SECRET} | fields


def fixture():
    op, sys = "/api/v1/operations", "/api/v1/system"
    return {
        "/healthz": {"status": "ok"},
        sys + "/status": {"resources": {"cpu_percent": 20}, "context": {"verified": True, "server_tokens": 4096},
                          "deployment": {"business_host": SECRET, "inference_url": SECRET}},
        op + "/automation": SCOPE | {"state": "running", "active_rounds": [], "policy": {"enabled": True},
                                    "daily_watch": {"started": 4, "limit": 0}, "send_error": SECRET},
        op + "/interactions": [
            {"at": START, "action": "silence", "reason": SECRET}, {"at": STOP, "action": "like"},
            {"at": 150, "action": SECRET},
        ],
        op + "/rounds": [
            row(status="completed", preview=False, source_pipeline="discovery", budget={"model_calls": 2, "input_tokens": 80}),
            row(status="running", preview=False, source_pipeline="discovery", budget={"model_calls": 1, "input_tokens": 300}),
            row(status="completed", preview=True, source_pipeline="manual", budget={"model_calls": 1}),
            row(status="completed", preview=False, source_pipeline="discovery", account_id="other"),
            row(status="completed", preview=False, source_pipeline="discovery", created_at=STOP),
        ],
        op + "/intents": [
            row(status="published", kind="reply_public", visibility="public_visible", receipt={"code": 0, "rpid": "445"}),
            row(status="published", kind="top_level", visibility=SECRET, receipt={"code": False, "rpid": "446"}),
            row(status="publish_uncertain", kind="reply_public", receipt=None, created_at=10),
            row(status="published", kind="reply_public", receipt={"code": 0, "rpid": "447"}, character_version=3),
            row(status=SECRET, kind=SECRET, updated_at=STOP),
        ],
        op + "/comments/workbench?view=verify&limit=1": {"total": 2, "items": [{"text": SECRET}]},
        op + "/comments/workbench?view=blocked&limit=1": {"total": 1, "items": []},
        op + "/dynamics/posts?status=published&limit=100": [
            row(status="published", published_at=150, receipt={"dynamic_id": SECRET}, manual=False),
            row(status="published", published_at=201, receipt={"dynamic_id": SECRET}),
        ],
        op + "/dynamics/posts?status=failed&limit=100": [row(status="failed")],
        op + "/dynamics/posts?status=publish_uncertain&limit=100": [],
        op + "/messages": SCOPE | {"drafts": [row(status="failed", failure_stage="generation"),
                                                  row(status="failed", failure_stage="send", receipt=SECRET)],
                                   "private_continuations": [{"original": SECRET}]},
        op + "/discovery/history?day=2026-01-01&page_size=1": {"day": "2026-01-01", "counts": {"watched": 8}},
        op + "/activity?day=2026-01-01&kind=comments&page_size=1": {"day": "2026-01-01", "counts": {"sent": 3}},
        sys + "/backup-rotation": {"available": True, "items": [{"id": SECRET, "verified": True, "pinned": True,
                                                                 "problem": SECRET, "action": "blocked"}]},
        sys + "/history-storage": {"database_bytes": 80, "items": [{"id": SECRET, "error": SECRET, "archived": 0}]},
    }


@contextmanager
def server(responses):
    seen = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_GET(self):
            seen.append((self.command, self.path, self.headers.get("Authorization")))
            response = responses.get(self.path, (404, SECRET))
            if callable(response):
                response = response()
            if isinstance(response, tuple):
                status, body = response
            else:
                status, body = 200, response
            self.send_response(status)
            if status == 302:
                self.send_header("Location", "/token-leak")
            self.end_headers()
            self.wfile.write(json.dumps(body).encode())

        def do_POST(self):
            seen.append((self.command, self.path, None))
            self.send_error(405)

    instance = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    runner = threading.Thread(target=instance.serve_forever, daemon=True)
    runner.start()
    try:
        yield f"http://127.0.0.1:{instance.server_port}", seen
    finally:
        instance.shutdown()
        runner.join()
        instance.server_close()


def test_real_http_aggregates_and_no_sensitive_output():
    with server(fixture()) as (base, seen):
        result = collect(Reader(base, SECRET, 2), START, STOP, private=True, day=date(2026, 1, 1))
    assert SECRET not in json.dumps(result)
    assert result["scope_stable_at_endpoints"]
    assert all(check["ok"] for check in result["checks"].values())
    assert all(method == "GET" and auth == f"Bearer {SECRET}" for method, _, auth in seen)
    checks = {key: item["summary"] for key, item in result["checks"].items()}
    assert checks["decisions"]["actions"] == {"silence": 1, "other_or_unknown": 1}
    groups = checks["rounds"]["groups_by_creation_time"]
    assert groups["discovery/non_preview/completed"]["ledger_totals"]["input_tokens"] == {
        "known_total": 80, "missing_rounds": 0,
    }
    assert groups["discovery/non_preview/other"]["ledger_totals"]["input_tokens"]["known_total"] == 300
    assert groups["manual/preview/completed"]["ledger_totals"]["input_tokens"]["missing_rounds"] == 1
    intents = checks["intents"]
    assert intents["current_status_of_intents_created_in_window"].get("publish_uncertain", 0) == 0
    assert intents["current_status_of_intents_updated_in_window"]["publish_uncertain"] == 1
    assert intents["updated_published_public_comments_with_receipt"] == 1
    assert intents["updated_published_public_comments_without_verified_receipt_shape"] == 1
    assert checks["dynamics_published"]["records_in_window"] == 1
    assert checks["private_drafts"]["failure_stages_in_updated_drafts"] == {"generation": 1, "send": 1}
    assert checks["backup_rotation"]["protected"] == 1
    assert checks["history_storage"]["domains"][0]["reported_error"] is True


def test_pending_receipt_does_not_imply_a_global_freeze():
    base = fixture()["/api/v1/operations/automation"]
    summary = automation_summary(base | {
        "reconciliation_pending": True, "automatic_sending_ready": True,
        "discovery": {"enabled": True}, "inbox": {"processing_allowed": True},
    })
    assert summary["reconciliation_pending"] and summary["automatic_sending_ready"]
    assert summary["discovery"]["enabled"] and summary["inbox"]["processing_allowed"]
    assert automation_summary(base | {"frozen_reason": "reconciliation_pending"})["reconciliation_pending"]


def test_http_failure_redirect_and_changed_scope_are_explicit():
    payload = fixture()
    payload["/api/v1/operations/rounds"] = (302, SECRET)
    payload["/api/v1/operations/interactions"] = (503, SECRET)
    scope_calls = iter([payload["/api/v1/operations/automation"], payload["/api/v1/operations/automation"] | {
        "character_version": 99}])
    payload["/api/v1/operations/automation"] = lambda: next(scope_calls)
    with server(payload) as (base, seen):
        result = collect(Reader(base, SECRET, 2), START, STOP)
    assert SECRET not in json.dumps(result)
    assert not result["scope_stable_at_endpoints"]
    assert result["checks"]["rounds"]["http_status"] == 302
    assert result["checks"]["decisions"]["http_status"] == 503
    assert result["checks"]["backup_rotation"]["ok"]
    assert not any(path == "/token-leak" or path == "/api/v1/operations/messages" or "?day=" in path
                   for _, path, _ in seen)
