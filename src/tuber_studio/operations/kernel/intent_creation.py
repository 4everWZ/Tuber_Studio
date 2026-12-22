"""Create scoped browsing intents shared by autonomous work and explicit assignments."""

import time
from contextlib import nullcontext
from uuid import uuid4

from ...core.identity import runtime_identity
from ...core.store import dump
from ...core.text import comment_body_issue
from ...persona.interaction import public_appreciation, public_disapproval
from .comment_topics import plan_topic
from .control import canonical_intent
from .draft_governance import register_draft
from .generation import generation_requires_review
from .repository import infer_round_pipeline

_COMMENT_KINDS = {"top_level", "reply_public"}


class IntentCreationMixin:
    def _intent(
        self,
        row,
        kind,
        target,
        response,
        material_keys,
        evidence_ids,
        *,
        transaction_owned=False,
        source_pipeline=None,
        owner_mention=False,
    ):
        store = self.browsing.store
        delegated = bool(target.get("delegation_id"))
        if delegated and not (transaction_owned and store.db.in_transaction):
            raise ValueError("委派主评须在委派事务内创建")
        if delegated:
            existing = store.one(
                "SELECT * FROM browsing_intents WHERE account_id=? AND character_id=? "
                "AND json_extract(target,'$.delegation_id')=? LIMIT 1",
                (row["account_id"], row["character_id"], target["delegation_id"]),
            )
            if existing:
                return self.browsing.repo.decode(existing)
        character = self.browsing.store.character(row["character_id"], row["character_version"])
        target = target | {
            "generation_identity": getattr(response, "_generation_identity", None)
            or runtime_identity(self.browsing.runtime, character, row["account_id"])
        }
        if response._generation_id:
            target["generation_continuation_id"] = response._generation_id
        if response._interaction_id:
            target["interaction_id"] = response._interaction_id
        like_basis_verified = True
        if kind in {"comment_like", "dynamic_like"}:
            like_basis_verified = bool(public_appreciation(response.interaction, target.get("source_text") or ""))
            if like_basis_verified:
                target["like_basis"] = response.interaction.model_dump(include={"appreciation", "appreciation_quote"})
        elif kind == "comment_dislike":
            like_basis_verified = bool(public_disapproval(response.interaction, target.get("source_text") or ""))
            if like_basis_verified:
                target["dislike_basis"] = response.interaction.model_dump(include={"disapproval", "disapproval_quote"})
        target.update(getattr(response, "_mention_selection", {}))
        if response._memory_audit:
            self.browsing.runtime.validate_memory_delivery(response._memory_audit)
            target["memory_audit"] = response._memory_audit
        resource = target.get("bvid") or "dynamic:" + str(target["oid"])
        materials = [
            self.browsing.evidence.load(k, touch=False) if transaction_owned else self.browsing.evidence.load(k)
            for k in material_keys
        ]
        topic_plan = None
        if kind == "top_level":
            segments = [
                {k: segment[k] for k in ("id", "cid", "start", "end", "text") if k in segment}
                for evidence in materials
                if evidence["metadata"]["bvid"] == resource
                and str(evidence["metadata"].get("aid")) == str(target["oid"])
                for segment in self.browsing._segments(evidence)
                if segment["id"] in evidence_ids or (delegated and response.topic and not evidence_ids)
            ]
            topic_plan = plan_topic(self.browsing, row, target, response, segments)
            if not topic_plan:
                return None
            kind, source, target = topic_plan.kind, topic_plan.source, topic_plan.target
            if delegated and not evidence_ids and target["topic"]:
                evidence_ids = [target["topic"]["evidence_id"]]
        elif kind == "video_like":
            source = "like"
        elif kind == "video_fav":
            source = "favorite"
        elif kind == "video_coin":
            source = "coin"
        else:
            source = str(target.get("parent", "0"))
        source_key = (
            self._comment_like_key(target)
            if kind == "comment_like"
            else self._comment_dislike_key(target)
            if kind == "comment_dislike"
            else self._dynamic_like_key(target["dynamic_id"])
            if kind == "dynamic_like"
            else canonical_intent("bilibili", resource, source, row["character_id"])
        )
        if kind == "reply_public":
            # Delegations retain the draft if over quota. Publication checks and
            # reserves the live quota in the same transaction as the grant.
            if self.source_intent(row, source_key):
                return None
            if not delegated and target.get("bvid") and self.browsing.repo.video_reply_limit_reached(row, target["bvid"]):
                return None
        if kind == "top_level" and not delegated:
            def public_material():
                return {"bvid": target["bvid"], "public_comment": target.get("source_text", ""), "evidence": segments}

            image_ref = self._channel("queue_image")(
                self.browsing.runtime, "browsing", row | {"kind": kind, "target": target}, public_material, response.text
            )
            if image_ref:
                target = target | {"image_ref": image_ref}
        identity, now = str(uuid4()), time.time()
        body_issue = (
            comment_body_issue(response.text, recipient_name=target.get("recipient_name") or "")
            if kind in _COMMENT_KINDS
            else None
        )
        target.pop("owner_mention_reply", None)
        if owner_mention and kind == "reply_public" and source_pipeline == "inbox":
            target["owner_mention_reply"] = str(row["account_id"])
        candidate = row | {"kind": kind, "target": target, "source_pipeline": source_pipeline}
        auto = (
            not row["preview"]
            and not delegated
            and not body_issue
            and like_basis_verified
            and not target.get("pending_mentions")
            and self.browsing.operations.policy()["enabled"]
            and self.browsing.operations.policy()["epoch"] == row["epoch"]
            and self.automatic_allowed(candidate, self.browsing.effective())
            and not generation_requires_review(self.browsing.store, getattr(response, "_generation_id", None))
        )
        pipeline = infer_round_pipeline(
            row.get("config") or {},
            bool(row.get("preview")),
            explicit=source_pipeline or row.get("source_pipeline"),
        )
        covered_ids = response.covered_comments if kind == "reply_public" else []
        coverage = [
            canonical_intent("bilibili", resource, value, row["character_id"])
            for value in covered_ids
            if value != source
        ]
        if covered_ids:
            target["covered_comment_ids"] = covered_ids
        with nullcontext() if transaction_owned else store.db:
            if not transaction_owned and kind in _COMMENT_KINDS:
                store.db.execute("BEGIN IMMEDIATE")
            if coverage or topic_plan:
                if not transaction_owned and kind not in _COMMENT_KINDS:
                    store.db.execute("BEGIN IMMEDIATE")
                if topic_plan and not topic_plan.unchanged(self.browsing, row):
                    return None
                if any(self.source_intent(row, key) for key in [source_key, *coverage]):
                    return None
            inserted = store.db.execute(
                "INSERT OR IGNORE INTO browsing_intents(id,account_id,character_id,character_version,source_key,"
                "kind,round_id,epoch,auto_authorized,status,text,reason,target,evidence,material_keys,"
                "input_version,receipt,visibility,error,created_at,updated_at,source_pipeline) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    identity,
                    row["account_id"],
                    row["character_id"],
                    row["character_version"],
                    source_key,
                    kind,
                    row["id"],
                    row["epoch"],
                    int(auto),
                    "private_handoff" if kind == "private_handoff" else "pending_review",
                    "" if kind in {"private_handoff", "comment_like", "comment_dislike", "dynamic_like"} else response.text.strip(),
                    response.explanation.strip() or response.reason,
                    dump(target),
                    dump(sorted(evidence_ids)),
                    dump(material_keys),
                    dump([material["source_version"] for material in materials]),
                    None,
                    "not_checked",
                    body_issue,
                    now,
                    now,
                    pipeline,
                ),
            )
            if inserted.rowcount:
                if kind in _COMMENT_KINDS and register_draft(store.db, "browsing", identity,
                        autonomous=not (delegated or row["preview"])):
                    return None
                if topic_plan:
                    topic_plan.link(store.db, identity)
                store.db.executemany(
                    "INSERT INTO browsing_reply_coverage VALUES(?,?,?,?) "
                    "ON CONFLICT(account_id,character_id,source_key) DO UPDATE SET intent_id=excluded.intent_id",
                    [(row["account_id"], row["character_id"], key, identity) for key in coverage],
                )
        return self.browsing.repo.decode(
            self.browsing.store.one(
                "SELECT * FROM browsing_intents WHERE account_id=? AND character_id=? AND source_key=?",
                (row["account_id"], row["character_id"], source_key),
            )
        )
