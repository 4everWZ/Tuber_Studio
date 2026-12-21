"""Join public observations to the existing attempt ledger, including retries and reconciliation."""

from ...core.expression import repeated_expression
from ...core.models import content_hash
from ...persona.interaction import Interaction


def _tables(store):
    return {
        r[0]
        for r in store.db.execute(
            "SELECT name FROM sqlite_master WHERE name IN ('browsing_intents','drafts','comments','dynamic_posts','public_expression_claims','operation_write_attempts')"
        )
    }


def _scope(account, character, resource):
    return content_hash([str(account), character, str(resource)])


def _claims(store, tables, account, character, resource, *, sending=False, across_resources=False):
    if not {"public_expression_claims", "operation_write_attempts"} <= tables:
        return []
    status = "w.resolved_status IN ('sending','uncertain')" if sending else "w.resolved_status='published'"
    rows = store.all(
        """SELECT c.body,c.contribution,c.evidence,c.expression_pattern FROM public_expression_claims c
        JOIN operation_write_attempts w ON w.token=c.token
        WHERE c.scope=? AND """
        + status
        + " ORDER BY w.started_at DESC",
        (_scope(account, character, resource),),
    )
    if across_resources:
        rows.extend(store.all(
            "SELECT c.body,c.contribution,c.evidence,c.expression_pattern,1 AS cross_resource "
            "FROM public_expression_claims c JOIN operation_write_attempts w ON w.token=c.token "
            "WHERE c.scope<>? AND w.account_id=? AND w.character_id=? AND " + status +
            " ORDER BY w.started_at DESC LIMIT 64",
            (_scope(account, character, resource), str(account), character),
        ))
    return rows


def public_history(store, account, character, resource, *, across_resources=False, parent_id="", root_id=""):
    if not account or not character or not resource:
        return []
    tables = _tables(store)
    rows = _claims(store, tables, account, character, resource, across_resources=across_resources)
    # Pre-upgrade receipts have no decision metadata. Recover only role-authored public bodies.
    params = (str(account), character, str(resource))
    if "browsing_intents" in tables:
        rows.extend(
            store.all(
                """SELECT text AS body, COALESCE(json_extract(receipt,'$.rpid'),
                json_extract(receipt,'$.comment_id')) AS receipt_id,
                CASE WHEN kind='top_level' THEN COALESCE(json_extract(receipt,'$.rpid'),json_extract(receipt,'$.comment_id'))
                    ELSE json_extract(target,'$.root') END AS root_id
            FROM browsing_intents WHERE account_id=? AND character_id=?
            AND status='published' AND kind IN ('top_level','reply_public')
            AND COALESCE(NULLIF(json_extract(target,'$.bvid'),''),
                CASE WHEN json_extract(target,'$.resource_type')='article' OR json_extract(target,'$.type')=12
                THEN 'article:'||coalesce(json_extract(target,'$.article_id'),json_extract(target,'$.oid'))
                ELSE 'dynamic:'||coalesce(json_extract(target,'$.dynamic_id'),json_extract(target,'$.oid')) END)=?
            AND json_valid(receipt) AND COALESCE(json_extract(receipt,'$.rpid'),
                json_extract(receipt,'$.comment_id')) IS NOT NULL ORDER BY updated_at DESC""",
                params,
            )
        )
        if across_resources:
            rows.extend(store.all(
                """SELECT text AS body,1 AS cross_resource FROM browsing_intents WHERE account_id=? AND character_id=?
                AND status='published' AND kind IN ('top_level','reply_public') AND json_valid(receipt)
                AND COALESCE(json_extract(receipt,'$.rpid'),json_extract(receipt,'$.comment_id')) IS NOT NULL
                AND COALESCE(NULLIF(json_extract(target,'$.bvid'),''),
                CASE WHEN json_extract(target,'$.resource_type')='article' OR json_extract(target,'$.type')=12
                THEN 'article:'||coalesce(json_extract(target,'$.article_id'),json_extract(target,'$.oid'))
                ELSE 'dynamic:'||coalesce(json_extract(target,'$.dynamic_id'),json_extract(target,'$.oid')) END)<>?
                ORDER BY updated_at DESC LIMIT 64""", params))
    if {"drafts", "comments"} <= tables and "account_id" in {
        col[1] for col in store.db.execute("PRAGMA table_info(drafts)")
    }:
        rows.extend(
            store.all(
                """SELECT d.text AS body,json_extract(d.receipt,'$.rpid') AS receipt_id,c.thread_id AS root_id
            FROM drafts d JOIN comments c ON c.id=d.comment_id
            WHERE d.account_id=? AND d.character_id=? AND c.video_id=? AND d.status='published'
            AND json_valid(d.receipt) AND json_extract(d.receipt,'$.rpid') IS NOT NULL
            ORDER BY d.updated_at DESC""",
                params,
            )
        )
        if across_resources:
            rows.extend(store.all(
                """SELECT d.text AS body,1 AS cross_resource FROM drafts d JOIN comments c ON c.id=d.comment_id
                WHERE d.account_id=? AND d.character_id=? AND c.video_id<>? AND d.status='published'
                AND json_valid(d.receipt) AND json_extract(d.receipt,'$.rpid') IS NOT NULL
                ORDER BY d.updated_at DESC LIMIT 64""", params))
    if across_resources and "dynamic_posts" in tables and "account_id" in {
        col[1] for col in store.db.execute("PRAGMA table_info(dynamic_posts)")
    }:
        rows.extend(store.all(
            """SELECT content AS body,1 AS cross_resource FROM dynamic_posts WHERE account_id=? AND character_id=?
            AND status='published' AND json_valid(receipt) AND json_extract(receipt,'$.dynamic_id') IS NOT NULL
            ORDER BY published_at DESC LIMIT 64""", params[:2]))
    unique = {}
    for row in rows:
        receipt = row.pop("receipt_id", None)
        root = row.pop("root_id", None)
        if row["body"]:
            current = unique.get(row["body"])
            if current is None or current.get("cross_resource") and not row.get("cross_resource"):
                unique[row["body"]] = row
            if parent_id and receipt and str(receipt) == str(parent_id) and not row.get("cross_resource"):
                unique[row["body"]]["parent"] = True
            if root_id and root and str(root) == str(root_id) and not row.get("cross_resource"):
                unique[row["body"]]["same_thread"] = True
    if parent_id:
        return sorted(unique.values(), key=lambda r: not r.get("parent"))
    return list(unique.values())


def reserve_expression(
    store, ticket, *, account, character, resource, text, decision="", automatic=True,
    contribution="", evidence="", confirmed_reading=False,
):
    """Must run inside OperationsControl.reserve, sharing rollback with the write token."""
    if not resource or not text.strip():
        return
    if not store.db.in_transaction:
        raise RuntimeError("公开表达须与发送预约共用事务")
    store.db.execute("""CREATE TABLE IF NOT EXISTS public_expression_claims(
        token TEXT PRIMARY KEY,scope TEXT NOT NULL,body TEXT NOT NULL,
        contribution TEXT NOT NULL,evidence TEXT NOT NULL,expression_pattern TEXT NOT NULL)""")
    store.db.execute("CREATE INDEX IF NOT EXISTS expression_scope ON public_expression_claims(scope)")
    signals = Interaction.proposal(store, decision, text, account=account, character=character)
    if not decision and contribution:
        signals.contribution = contribution[:180]
        signals.evidence = evidence[:180]
        if confirmed_reading and signals.evidence:
            signals.novelty = True
    pending = _claims(store, _tables(store), account, character, resource, sending=True, across_resources=True)
    if repeated_expression(text, signals, pending, unresolved=True):
        raise ValueError("同一观点正在提交或待核对原回执")
    if automatic:
        reason = repeated_expression(text, signals, public_history(store, account, character, resource, across_resources=True))
        if reason:
            raise ValueError(reason)
    store.db.execute(
        "INSERT INTO public_expression_claims VALUES(?,?,?,?,?,?)",
        (
            ticket,
            _scope(account, character, resource),
            text,
            signals.contribution,
            signals.evidence,
            signals.expression_pattern,
        ),
    )
