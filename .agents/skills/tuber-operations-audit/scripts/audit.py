"""Read current operations projections via GET and emit aggregate evidence only."""

import argparse
import json
import math
import os
import re
import time
from collections import Counter
from datetime import date, datetime
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

STATUSES = frozenset("""queued running completed paused partial cancelled failed stopped skipped later
    selected viewed evidence_ready pending pending_review approved rejected publishing published
    publish_uncertain rejected_by_platform automatic_pending automatic_skipped send_queued send_waiting
    send_blocked private_handoff copied archived daily_wait generating invalid closed waiting not_initiated""".split())
SOCIAL_CHANNELS = frozenset({"qq", "weixin", "weixin_ilink"})
PLATFORMS = SOCIAL_CHANNELS | {"bilibili"}
SOURCES = frozenset({"user", "group", "system", "service", "self", "unknown"})
FAULT_STATES = frozenset({"waiting", "blocked", "uncertain", "rejected", "resolved", "closed"})
NOTICE_RECEIPTS = frozenset({"recorded", "accepted", "verified"})
MAIL_DECISIONS = NOTICE_RECEIPTS | {"received", "silent", "unavailable", "sending", "uncertain", "rejected"}
NOTICE_TARGETS = {"chat"} | {"direct/" + channel for channel in SOCIAL_CHANNELS}
VISIBILITY = frozenset("public_visible self_only shadow_deleted not_visible unknown unchecked check_failed verification_failed".split())
ACTIONS = frozenset("reply like meme reply_meme silence".split())
KINDS = frozenset("top_level reply_public private_handoff comment_like video_like video_favorite".split())
ROUND_FIELDS = ("model_calls", "input_tokens", "output_tokens", "reads", "top_levels")


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def label(value, allowed):
    return value if isinstance(value, str) and value in allowed else "other_or_unknown"


def numeric(value):
    return value if type(value) in (int, float) and math.isfinite(value) and value >= 0 else None


def numbers(data, keys):
    return {k: numeric(data.get(k)) for k in keys}


def flags(data, keys):
    return {k: data.get(k) if type(data.get(k)) is bool else None for k in keys}


def records(data):
    if not isinstance(data, list) or any(not isinstance(item, dict) for item in data):
        raise ValueError("invalid list response")
    return data


def object_value(data):
    if not isinstance(data, dict):
        raise ValueError("invalid object response")
    return data


def scope_of(data):
    return (str(data.get("account_id") or ""), data.get("character_id"), data.get("character_version"))


def scoped(rows, scope):
    if not all(scope):
        raise ValueError("missing active scope")
    return [r for r in rows if scope_of(r) == scope]


def in_window(value, start, stop):
    return numeric(value) is not None and start <= value < stop


def cohort(rows, clock, start, stop):
    return [r for r in rows if in_window(r.get(clock), start, stop)]


def status_counts(rows):
    return dict(Counter(label(r.get("status"), STATUSES) for r in rows))


def receipt(row):
    raw = row.get("receipt")
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            raw = None
    return raw if isinstance(raw, dict) else {}


def comment_receipt(row):
    result = receipt(row)
    code, identifier = result.get("code"), str(result.get("rpid", ""))
    return (type(code) in (int, str) and code in (0, "0") and identifier.isascii()
            and identifier.isdecimal() and bool(identifier.lstrip("0")))


def list_coverage(rows, selected, cap):
    return {"returned": len(rows), "scope_matched": len(selected), "route_limit": cap,
            "possibly_truncated": len(rows) >= cap}


def decision_summary(data, start, stop):
    rows = records(data)
    selected = cohort(rows, "at", start, stop)
    return list_coverage(rows, rows, 40) | {
        "decided_in_window": len(selected),
        "actions": dict(Counter(label(r.get("action"), ACTIONS) for r in selected)),
        "pending": sum(r.get("pending") is True for r in selected),
        "reopened": sum(r.get("reopened") is True for r in selected),
    }


def round_summary(data, scope, start, stop):
    rows = records(data)
    selected = scoped(rows, scope)
    groups = {}
    for row in cohort(selected, "created_at", start, stop):
        pipeline = label(row.get("source_pipeline"), {"discovery", "inbox", "manual"})
        purpose = "preview" if row.get("preview") is True or row.get("preview") == 1 else (
            "non_preview" if row.get("preview") is False or row.get("preview") == 0 else "unknown")
        state = "completed" if row.get("status") == "completed" else "other"
        groups.setdefault(f"{pipeline}/{purpose}/{state}", []).append(row)
    result = {}
    for group, members in groups.items():
        totals = {"rounds": len(members), "statuses": status_counts(members), "ledger_totals": {}}
        for key in ROUND_FIELDS:
            values = [numeric(r.get("budget", {}).get(key)) if isinstance(r.get("budget"), dict) else None
                      for r in members]
            totals["ledger_totals"][key] = {
                "known_total": sum(value for value in values if value is not None),
                "missing_rounds": sum(value is None for value in values),
            }
        result[group] = totals
    return list_coverage(rows, selected, 30) | {"groups_by_creation_time": result}


def intent_summary(data, scope, start, stop):
    rows = records(data)
    selected = scoped(rows, scope)
    updated = cohort(selected, "updated_at", start, stop)
    published_comments = [r for r in updated if r.get("status") == "published"
                          and r.get("kind") in ("top_level", "reply_public")]
    confirmed = [r for r in published_comments if comment_receipt(r)]
    return list_coverage(rows, selected, 100) | {
        "current_status_of_intents_created_in_window": status_counts(cohort(selected, "created_at", start, stop)),
        "current_status_of_intents_updated_in_window": status_counts(updated),
        "kinds_updated_in_window": dict(Counter(label(r.get("kind"), KINDS) for r in updated)),
        "updated_published_public_comments_with_receipt": len(confirmed),
        "unique_comment_receipt_ids_in_updated_sample": len({str(receipt(r)["rpid"]) for r in confirmed}),
        "updated_published_public_comments_without_verified_receipt_shape": len(published_comments) - len(confirmed),
        "recorded_visibility_of_receipted_comments": dict(Counter(label(r.get("visibility"), VISIBILITY)
                                                                  for r in confirmed)),
    }


def mention_summary(posts):
    """Count distinct delivery receipts, never report names, UIDs or post contents."""
    delivered, literal, verified = set(), set(), set()
    bindings = set()
    for post in posts:
        info = receipt(post)
        key = info.get("dynamic_id")
        if post.get("status") != "published" or type(key) not in (int, str) or not key:
            continue
        key = str(key)
        delivered.add(key)
        text = post.get("content")
        if isinstance(text, str) and "@" in text:
            literal.add(key)
        people = info.get("mention_uids")
        if info.get("mention_status") != "verified" or not isinstance(people, list):
            continue
        for uid in people:
            if type(uid) in (int, str) and str(uid).isascii() and str(uid).isdecimal() and str(uid).strip("0"):
                verified.add(key)
                bindings.add((key, str(uid)))
    return {
        "distinct_published_ids": len(delivered),
        "posts_with_literal_at": len(literal),
        "posts_with_verified_mentions": len(verified),
        "posts_with_literal_at_without_verified_mentions": len(literal - verified),
        "verified_post_recipient_pairs": len(bindings),
        "distinct_verified_recipients": len({uid for _, uid in bindings}),
    }


def dynamic_summary(data, scope, start, stop, status):
    rows = records(data)
    selected = scoped(rows, scope)
    clock = "published_at" if status == "published" else "updated_at"
    observed = cohort(selected, clock, start, stop)
    return list_coverage(rows, selected, 100) | {
        "clock": clock, "records_in_window": len(observed),
        **({"mentions": mention_summary(observed)} if status == "published" else {}),
        "current_statuses": status_counts(observed),
        "with_recorded_dynamic_id": sum(bool(receipt(r).get("dynamic_id")) for r in observed),
        "manual": sum(r.get("manual") is True or r.get("manual") == 1 for r in observed),
    }


def source_key(row, platform="platform", kind="source_kind"):
    return label(row.get(platform), PLATFORMS) + "/" + label(row.get(kind), SOURCES)


def inbox_totals(data):
    if "inbound_counts" not in data:
        return None  # A legacy deployment cannot supply these totals.
    result = {}
    for row in records(data["inbound_counts"]):
        group = result.setdefault(source_key(row), Counter())
        for key in ("messages", "conversations", "historical"):
            count = row.get(key)
            if type(count) is not int or count < 0:
                raise ValueError("invalid inbox count")
            group[key] += count
    return result


def private_summary(data, scope, start, stop):
    data = object_value(data)
    if (str(data.get("account_id") or ""), data.get("character_id")) != scope[:2] or not all(scope):
        raise ValueError("scope mismatch")
    rows = records(data.get("drafts"))
    selected = scoped(rows, scope)
    updated = cohort(selected, "updated_at", start, stop)
    failures = [r for r in updated if r.get("status") == "failed"]
    replies = [r for r in updated if r.get("source_kind") == "message"]
    policy = object_value(data.get("policy", {}))
    recent = [r for r in records(data.get("users", [])) if numeric(r.get("recent")) is not None]
    return list_coverage(rows, selected, 100) | {
        "policy": flags(policy, ("enabled", "auto_poll", "auto_send")),
        "account_character_inbox_all_time": inbox_totals(data),
        "latest_inbox_sample": {
            "returned": len(recent), "route_limit": 100, "possibly_truncated": len(recent) >= 100,
            "conversations_with_latest_in_window": dict(Counter(
                source_key(row) for row in cohort(recent, "recent", start, stop)
            )),
        } if "users" in data else None,
        "reply_drafts_updated_in_window_by_inbound": dict(Counter(
            source_key(r, kind="inbound_kind") for r in replies
        )),
        "historical_reply_drafts_updated_in_window": sum(r.get("historical") is True for r in replies)
        if "inbound_counts" in data else None,
        "current_status_of_drafts_updated_in_window": status_counts(updated),
        "failure_stages_in_updated_drafts": dict(Counter(label(r.get("failure_stage"), {"send", "generation"})
                                                         for r in failures)),
    }


def social_summary(data, start, stop):
    # Endpoint scope is the active operator identity. No channel IDs from
    # third-party plugins or remote account fields are emitted.
    policies = object_value(object_value(data.get("policy", {})).get("channels", {}))
    channels = []
    for item in records(data["channels"]):
        channel = label(object_value(item["profile"]).get("id"), SOCIAL_CHANNELS)
        access = object_value(policies.get(channel, {})) if channel in SOCIAL_CHANNELS else {}
        granted = access.get("capabilities")
        channels.append({
            "channel": channel,
            "state": label(item.get("state"), {"connected", "offline", "pending", "revoked"}),
            "mode": label(access.get("mode"), {"manual", "draft", "auto"}),
            "grants": {key: key in granted if isinstance(granted, list) else None
                       for key in ("direct", "group", "proactive_direct")},
            "owner_bound": bool(item.get("owner_uid")) if "owner_uid" in item else None,
            "last_sync_in_window": in_window(item.get("last_sync"), start, stop)
            if numeric(item.get("last_sync")) else None,
        } | flags(item, ("enabled",)))
    rows = records(data["conversations"])
    updated = cohort(rows, "updated_at", start, stop)

    def by_latest(items):
        return dict(Counter(source_key(row, "channel", "last_source_kind") for row in items))

    return {"channels": channels, "visible_conversations_by_last_source": by_latest(rows),
            "conversations_last_updated_in_window_by_last_source": by_latest(updated)}


def fault_summary(data, start, stop):
    # The mailbox returns current incident states, not an append-only event log.
    rows = records(data)
    updated = cohort(rows, "updated_at", start, stop)
    mail = [object_value(r["mail"]) for r in rows if r.get("mail") is not None]
    notifications = [r for r in cohort(mail, "notified_at", start, stop)
                     if label(r.get("decision"), NOTICE_RECEIPTS) in NOTICE_RECEIPTS]
    return {
        "returned": len(rows), "route_limit": 50, "possibly_truncated": len(rows) >= 50,
        "open_in_sample": sum("closed_at" in r and r["closed_at"] is None for r in rows),
        "current_states": dict(Counter(label(r.get("state"), FAULT_STATES) for r in rows)),
        "states_updated_in_window": dict(Counter(label(r.get("state"), FAULT_STATES) for r in updated)),
        "stages_updated_in_window": dict(Counter(label(r.get("stage"), {"sync", "read", "prepare", "submit"})
                                                for r in updated)),
        "without_mail_receipt": len(rows) - len(mail),
        "current_mail_decisions": dict(Counter(label(r.get("decision"), MAIL_DECISIONS) for r in mail)),
        "mail_received_in_window": len(cohort(mail, "received_at", start, stop)),
        "mail_read_in_window": len(cohort(mail, "read_at", start, stop)),
        "notice_receipts_in_window": dict(Counter(
            label(r.get("target"), NOTICE_TARGETS) + "/" + r["decision"] for r in notifications
        )),
    }


def backup_summary(data):
    data = object_value(data)
    rows = records(data.get("items"))
    return flags(data, ("available", "busy")) | numbers(data, ("total_bytes", "last_run")) | {
        "snapshots": len(rows), "verified": sum(r.get("verified") is True for r in rows),
        "protected": sum(r.get("pinned") is True for r in rows),
        "problems": sum(bool(r.get("problem")) for r in rows), "reported_error": bool(data.get("error")),
        "actions": dict(Counter(label(r.get("action"), {"keep", "compress", "verify", "remove", "blocked"})
                                for r in rows)),
    }


def history_summary(data):
    data = object_value(data)
    rows = records(data.get("items"))
    fields = ("eligible", "archived", "original_bytes", "stored_bytes", "prunable")
    # Plugin IDs and diagnostics are not trusted output strings.
    known = {"agent_tasks", "archived_events", "comment_visits"}
    return flags(data, ("busy", "automatic")) | numbers(data, (
        "database_bytes", "wal_bytes", "reusable_bytes", "last_run", "hot_days")) | {
        "reported_error": bool(data.get("error")),
        "domains": [{"domain": label(r.get("id"), known), "reported_error": bool(r.get("error"))}
                    | numbers(r, fields) for r in rows],
    }


def automation_summary(data):
    backlog = object_value(data.get("backlog", {}))
    return flags(data, ("automatic_sending_ready",)) | {
        "scope_bound": all(scope_of(data)),
        "state": label(data.get("state"), {"off", "running", "blocked", "starting", "draining", "stopping", "emergency"}),
        "startup_check": label(data.get("startup_check"), {"checking", "failed", "ready", "pending"}),
        "reported_error": any(bool(data.get(k)) for k in ("error", "last_error", "send_error")),
        "reconciliation_pending": data.get("reconciliation_pending",
                                           data.get("frozen_reason") == "reconciliation_pending") is True,
        "discovery": flags(object_value(data.get("discovery", {})), ("enabled",)),
        "inbox": flags(object_value(data.get("inbox", {})), ("enabled", "processing_allowed")),
        "active_round_count": len(records(data.get("active_rounds"))),
        "policy": flags(object_value(data.get("policy")), ("enabled", "emergency")),
        "daily_watch": numbers(object_value(data.get("daily_watch")), ("started", "limit", "remaining", "start_at", "next_at")),
        "backlog": numbers(backlog, ("total_heads", "ready_heads", "oldest_seconds", "oldest_ready_seconds", "waiting_comments")),
        "current_send_queue": numbers(object_value(backlog.get("sends", {})), ("queued", "deferred", "rejected", "reactions")),
        "current_uncertain_rows_by_channel": numbers(object_value(backlog.get("uncertain", {})), ("comments", "messages", "dynamics")),
    }


def system_summary(data):
    context = object_value(data.get("context"))
    return {"resources": numbers(object_value(data.get("resources")), (
        "cpu_percent", "ram_used_mb", "ram_total_mb", "process_mb")),
        "context": flags(context, ("verified",)) | numbers(context, (
            "server_tokens", "configured_tokens", "native_tokens")),
        "reported_error": bool(data.get("error")), "context_profile_error": bool(context.get("profile_error"))}


def day_summary(data, day, fields):
    if data.get("day") != day.isoformat():
        raise ValueError("business day mismatch")
    return {"day": day.isoformat(), "counts": numbers(object_value(data.get("counts")), fields)}


class Reader:
    def __init__(self, base, token, timeout):
        parsed = urlsplit(base)
        if (parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password
                or parsed.query or parsed.fragment):
            raise ValueError("invalid base URL")
        self.base = base.rstrip("/")
        self.headers = {"Accept": "application/json"}
        if token:
            self.headers["Authorization"] = f"Bearer {token}"
        self.timeout = timeout
        self.opener = build_opener(ProxyHandler({}), NoRedirect())
        self.checks = {}

    def check(self, name, path, project, *, optional=False):
        started = time.monotonic()
        try:
            with self.opener.open(Request(self.base + path, headers=self.headers, method="GET"),
                                  timeout=self.timeout) as response:
                raw = response.read(16 * 1024 * 1024 + 1)
                if len(raw) > 16 * 1024 * 1024:
                    raise ValueError("oversize response")
                data = json.loads(raw)
            result = {"ok": True, "summary": project(data)}
        except HTTPError as error:
            result = {"ok": False, "failure": "http", "http_status": error.code}
            if optional and error.code == 404:
                result = {"ok": True, "available": False, "http_status": 404, "summary": None}
            error.close()
        except (URLError, OSError, TimeoutError):
            result = {"ok": False, "failure": "transport_or_timeout"}
        except (ValueError, TypeError, KeyError, AttributeError, OverflowError):
            result = {"ok": False, "failure": "response_or_scope_invalid"}
        result["elapsed_ms"] = round((time.monotonic() - started) * 1000, 1)
        self.checks[name] = result


def collect(reader, start, stop, *, day=None, private=False):
    op = "/api/v1/operations"
    sys = "/api/v1/system"
    initial_scope = ()
    final_scope = ()

    def initial(data):
        nonlocal initial_scope
        initial_scope = scope_of(data)
        return automation_summary(data)

    def final(data):
        nonlocal final_scope
        final_scope = scope_of(data)
        return automation_summary(data)

    observed_start = time.time()
    reader.check("health", "/healthz", lambda d: {"healthy": d.get("status") == "ok"})
    reader.check("system", sys + "/status", system_summary)
    reader.check("automation", op + "/automation", initial)
    if reader.checks["automation"]["ok"] and initial_scope and all(initial_scope):
        reader.check("decisions", op + "/interactions", lambda d: decision_summary(d, start, stop))
        reader.check("rounds", op + "/rounds", lambda d: round_summary(d, initial_scope, start, stop))
        reader.check("intents", op + "/intents", lambda d: intent_summary(d, initial_scope, start, stop))
        for state in ("verify", "blocked"):
            reader.check("comments_" + state, op + f"/comments/workbench?view={state}&limit=1",
                         lambda d: numbers(d, ("total",)))
        for state in ("published", "failed", "publish_uncertain"):
            reader.check("dynamics_" + state, op + f"/dynamics/posts?status={state}&limit=100",
                         lambda d: dynamic_summary(d, initial_scope, start, stop, state))
        if private:
            reader.check("private_drafts", op + "/messages", lambda d: private_summary(d, initial_scope, start, stop))
            reader.check("social_access", op + "/social", lambda d: social_summary(d, start, stop), optional=True)
            reader.check("fault_letters", "/api/v1/agent/fault-letters?limit=50",
                         lambda d: fault_summary(d, start, stop), optional=True)
        if day is not None:
            reader.check("business_day_discovery", op + f"/discovery/history?day={day.isoformat()}&page_size=1",
                         lambda d: day_summary(d, day, ("videos", "watched", "fully_read", "partial", "replied", "skipped", "replies", "failed")))
            reader.check("business_day_comments", op + f"/activity?day={day.isoformat()}&kind=comments&page_size=1",
                         lambda d: day_summary(d, day, ("total", "sent", "sent_top_level", "sent_replies", "pending", "failed", "visibility_issues")))
    reader.check("backup_rotation", sys + "/backup-rotation", backup_summary)
    reader.check("history_storage", sys + "/history-storage", history_summary)
    reader.check("automation_end", op + "/automation", final)
    return {"scope_stable_at_endpoints": bool(reader.checks["automation"]["ok"] and reader.checks["automation_end"]["ok"]
                                              and initial_scope and all(initial_scope) and initial_scope == final_scope),
            "observed_epoch_start": observed_start, "observed_epoch_end": time.time(),
            "private_metrics_requested": private, "business_day_requested": day is not None,
            "checks": reader.checks}


def aware(value):
    result = datetime.fromisoformat(value)
    if result.utcoffset() is None:
        raise argparse.ArgumentTypeError("an explicit time zone offset is required")
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--since", required=True, type=aware)
    parser.add_argument("--until", required=True, type=aware)
    parser.add_argument("--revision", help="externally verified application Git revision")
    parser.add_argument("--day", type=date.fromisoformat, help="only when history scope is already initialized")
    parser.add_argument("--private-metrics", action="store_true")
    parser.add_argument("--timeout", type=float, default=10.0)
    args = parser.parse_args()
    if args.until <= args.since or not math.isfinite(args.timeout) or args.timeout <= 0:
        parser.exit(2, "Invalid window or timeout.\n")
    if args.revision and not re.fullmatch(r"[a-f0-9]{7,40}", args.revision):
        parser.exit(2, "Invalid Git revision.\n")
    try:
        reader = Reader(os.environ.get("TUBER_AUDIT_BASE_URL", ""),
                        os.environ.get("TUBER_AUDIT_ADMIN_TOKEN"), args.timeout)
    except (ValueError, TypeError):
        parser.exit(2, "Set a valid authorized base URL in TUBER_AUDIT_BASE_URL.\n")
    report = collect(reader, args.since.timestamp(), args.until.timestamp(), day=args.day, private=args.private_metrics)
    print(json.dumps({"source": "workstation_http_observation", "revision_from_operator": args.revision,
                      "window": {"since": args.since.isoformat(), "until": args.until.isoformat()},
                      **report}, indent=2, ensure_ascii=False))
    return 0 if report["scope_stable_at_endpoints"] and all(v["ok"] for v in reader.checks.values()) else 1


if __name__ == "__main__":
    raise SystemExit(main())
