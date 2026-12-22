"""Account-scoped write admission, including authorized rejected-write revisions."""

import asyncio
import json
import time
from contextlib import asynccontextmanager
from uuid import uuid4

from pydantic import Field

from ...core.errors import SendLimitReached
from ...core.identity import owner_uids, resolve_actor_identity
from ...core.models import StrictModel
from ...core.storage_pressure import StoragePressure
from .autonomous_window import AutonomousWindow
from .claims import OperationClaims
from .models import BrowsingPolicy
from .overrides import OperationOverrideLayer, is_operation_t2_key
from .quotas import BrowsingQuotas
from .revisions import OperationRevisions


def social_lookup_for_account(host, account_id):
    """Return a safe `uid -> social_relation` lookup callable from a browsing or runtime host."""
    acc = str(account_id or "").strip()
    if not acc or host is None:
        return None
    social_graph = getattr(host, "social_graph", None)
    if social_graph is None and getattr(host, "runtime", None) is not None:
        social_graph = getattr(host.runtime, "social_graph", None)
    if social_graph is None and getattr(host, "browsing", None) is not None:
        social_graph = getattr(host.browsing, "social_graph", None)
    if social_graph is None or not callable(getattr(social_graph, "lookup", None)):
        return None
    return lambda uid: social_graph.lookup(acc, uid)


def trusted_uids_for_host(host, config=None) -> tuple:
    """Return configured `trusted_uids` from config or host effective policy."""
    if isinstance(config, dict):
        return tuple(config.get("trusted_uids") or ())
    browsing = host if hasattr(host, "effective") else getattr(host, "browsing", None)
    if browsing is not None and hasattr(browsing, "effective"):
        return tuple((browsing.effective() or {}).get("trusted_uids") or ())
    return ()


def resolve_operation_actor(host, account_id, uid, *, character=None, relationship_view=None, config=None) -> dict:
    """Resolve 6-tier actor identity for an operation speaker using host social graph & trusted_uids."""
    social_lookup = social_lookup_for_account(host, account_id)
    uid_str = str(uid or "").strip()
    social_rel = social_lookup(uid_str) if social_lookup and uid_str else None
    return resolve_actor_identity(
        "bilibili",
        uid_str,
        character=character,
        self_uid=str(account_id or "").strip() or None,
        social_relation=social_rel,
        relationship_view=relationship_view,
        trusted_uids=trusted_uids_for_host(host, config),
    )


class OperationsPolicy(StrictModel):
    enabled: bool = False
    emergency: bool = False
    max_per_hour: int = Field(default=5, ge=0)
    max_per_day: int = Field(default=20, ge=0)
    direct_quota_reserve: int = Field(default=2, ge=0)
    recipient_cooldown_seconds: int = Field(default=120, ge=0, le=86400)
    min_comment_interval_seconds: int = Field(default=45, ge=0, le=3600)
    min_reaction_interval_seconds: int = Field(default=8, ge=0, le=600)
    max_recoveries: int = Field(default=8, ge=0, le=64)


REACTION_CHANNELS = frozenset({"comment_likes", "video_likes", "video_favorites", "video_coins", "dynamic_likes",
                               "comment_dislikes", "video_dislikes"})
COMMENT_WRITE_FILTER = "COALESCE(CASE WHEN json_valid(intent) THEN json_extract(intent,'$[2]') END,'') NOT IN ('like','favorite','coin')"


AUTOMATIC_SWITCHES = {
    "comments": {"auto_reply"},
    "messages": {"auto_poll", "auto_send"},
    "browsing": {
        "discovery_enabled",
        "inbox_enabled",
        "mentions_enabled",
        "replies_enabled",
        "mention_reply_enabled",
    },
    "dynamics": {"enabled"},
}


PIPELINE_SCHEMA_VERSION = 2


def retire_comment_policy_fields(store):
    """Remove obsolete settings, never infer broad publishing rights from old exceptions."""
    saved = store.get("browsing_policy")
    retired = {"owner_mention_auto_publish", "auto_downgrade_on_error"}
    if not isinstance(saved, dict) or retired.isdisjoint(saved):
        return
    with store.db as db:
        db.execute("UPDATE kv SET value=json_remove(value,'$.owner_mention_auto_publish',"
                   "'$.auto_downgrade_on_error') WHERE key='browsing_policy'")
        if "owner_mention_auto_publish" in saved and db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='browsing_intents'"
        ).fetchone():
            db.execute(
                "UPDATE browsing_intents SET auto_authorized=0 "
                "WHERE kind='reply_public' AND status='pending_review' AND auto_authorized=1 "
                "AND json_extract(target,'$.owner_mention_reply') IS NOT NULL"
            )


def migrate_operations_pipeline_v2(store) -> bool:
    """Losslessly upgrade legacy single-switch KV/DB state to v2 dual-pipeline defaults.

    Preserves all quotas (including 0 = unlimited), cooldowns, filters, business timezone,
    and channel sub-permissions intact while forcing automatic master/pipeline toggles
    to False on first migration (M0 §5.4 upgrade safety). Idempotent when already v2.
    """
    version = store.get("operations_pipeline_schema_version")
    if isinstance(version, int) and not isinstance(version, bool) and version >= PIPELINE_SCHEMA_VERSION:
        return False
    raw_ops = store.get("operations_policy")
    raw_browsing = store.get("browsing_policy")
    db = store.db
    with db:
        if isinstance(raw_ops, dict):
            upgraded_ops = OperationsPolicy.model_validate(raw_ops | {"enabled": False}).model_dump()
            db.execute("INSERT OR REPLACE INTO kv VALUES('operations_policy',?)", (json.dumps(upgraded_ops),))
        if isinstance(raw_browsing, dict):
            upgraded_browsing = BrowsingPolicy.model_validate(
                raw_browsing | {"discovery_enabled": False, "inbox_enabled": False}
            ).model_dump()
            db.execute("INSERT OR REPLACE INTO kv VALUES('browsing_policy',?)", (json.dumps(upgraded_browsing),))
        for table in ("browsing_rounds", "browsing_intents"):
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone():
                cols = {row[1] for row in db.execute(f"PRAGMA table_info({table})")}
                if "source_pipeline" not in cols:
                    db.execute(f"ALTER TABLE {table} ADD COLUMN source_pipeline TEXT")
        db.execute(
            "INSERT OR REPLACE INTO kv VALUES('operations_pipeline_schema_version',?)",
            (json.dumps(PIPELINE_SCHEMA_VERSION),),
        )
    return True


def comment_resource(target):
    """Use the comment area ID for non-video dedup, preserving legacy dynamic keys."""
    if target.get("bvid"):
        return target["bvid"]
    prefix = "article:" if target.get("resource_type") == "article" else "dynamic:"
    return prefix + str(target["oid"])


def canonical_intent(platform, resource, source, character_id):
    """Stable across OC versions and public/private delivery of the same reply."""
    return json.dumps([str(platform), str(resource), str(source), str(character_id)], separators=(",", ":"))


def _reply_target(intent):
    """While a receipt is outstanding, changing OC or root topic cannot prove a new target."""
    try:
        parts = json.loads(intent)
    except (ValueError, TypeError):
        return None
    if not isinstance(parts, list) or len(parts) != 4 or not all(isinstance(part, str) for part in parts):
        return None
    platform, resource, source, _ = parts
    return platform, resource, "top-level" if source.startswith("top-level:") else source


class OperationsControl:
    def __init__(self, store):
        self.store = store
        self.storage_pressure = StoragePressure(store)
        self.agenda = None
        self.starting = False
        self.draining = False
        self.last_send_error = None
        self.on_reserved = None
        self._admitted = set()
        store.db.executescript("""
            CREATE TABLE IF NOT EXISTS account_writes(
                token TEXT PRIMARY KEY,account_id TEXT NOT NULL,character_id TEXT NOT NULL,
                character_version INTEGER NOT NULL,intent TEXT NOT NULL,channel TEXT NOT NULL,
                recipient TEXT NOT NULL,automatic INTEGER NOT NULL,epoch INTEGER NOT NULL,
                status TEXT NOT NULL,started_at REAL NOT NULL,receipt TEXT,error TEXT,
                UNIQUE(account_id,character_id,intent));
            CREATE INDEX IF NOT EXISTS account_writes_quota ON account_writes(account_id,started_at);
            DROP TABLE IF EXISTS operation_channel_blocks;
        """)
        self.revisions = OperationRevisions(store)
        self.browsing_quotas = BrowsingQuotas(store)
        self.claims = OperationClaims(store)
        self.overrides = OperationOverrideLayer(store)
        # No HTTP write is resumed after process loss, regardless of worker lease.
        with store.db:
            store.db.execute(
                "UPDATE account_writes SET status='uncertain',error='发送中重启，等待核对状态' WHERE status='sending'"
            )
            store.db.execute(
                "UPDATE operation_write_retries SET status='uncertain',error='发送中重启，等待核对状态' WHERE status='sending'"
            )
            policy = store.get("operations_policy", {})
            review = store.get("browsing_review_session", {})
            if policy.get("enabled") and (store.get("operation_stop_requested", False) or
                    review.get("state") in {"starting", "running", "paused"}):
                store.set("operation_send_resume_epoch", self.policy()["epoch"])
                policy["enabled"] = False
                store.set("operations_policy", policy)
            if review.get("state") in {"starting", "running"}:
                store.set("browsing_review_session", review | {"state": "paused", "paused_at": time.time()})
        retire_comment_policy_fields(store)
        migrate_operations_pipeline_v2(store)

    @property
    def accepting_work(self):
        policy = self.policy()
        return not (self.starting or self.draining or policy["emergency"]) and policy["enabled"]

    def autonomous_window(self):
        configured = (self.store.get("browsing_policy") or {}).get("autonomous_window", {})
        return AutonomousWindow.model_validate(configured)

    def autonomous_window_status(self, *, now=None):
        window = self.autonomous_window().status(now=now)
        pressure = self.storage_pressure.status()
        if pressure["state"] == "critical":
            window["open"] = False
        return window | {"storage_pressure": pressure}

    def autonomous_window_open(self, *, now=None):
        return self.autonomous_window_status(now=now)["open"]

    @property
    def admitted_work(self):
        return tuple(self._admitted)

    @asynccontextmanager
    async def automatic_work(self, *, receiving=False, owner=False, reconciliation=False):
        if not self.accepting_work or not (receiving or owner or reconciliation or self.autonomous_window_open()):
            yield False
            return
        done = asyncio.get_running_loop().create_future()
        self._admitted.add(done)
        try:
            yield True
        finally:
            self._admitted.discard(done)
            done.set_result(None)

    def base_policy(self):
        value = OperationsPolicy.model_validate(self.store.get("operations_policy", {})).model_dump()
        return value | self.store.get(
            "operations_binding",
            {
                "epoch": 0,
                "enabled_at": None,
                "account_id": None,
                "character_id": None,
                "character_version": None,
            },
        )

    def policy(self):
        base = self.base_policy()
        quotas_ov = self.overrides.effective_dict().get("quotas")
        if not isinstance(quotas_ov, dict) or not quotas_ov:
            return base
        safe_patch = {
            k: v
            for k, v in quotas_ov.items()
            if k in OperationsPolicy.model_fields and k not in {"enabled", "emergency"}
        }
        if not safe_patch:
            return base
        merged = {key: base[key] for key in OperationsPolicy.model_fields} | safe_patch
        validated = OperationsPolicy.model_validate(merged).model_dump()
        return base | {k: validated[k] for k in safe_patch}

    def effective_browsing_policy(self) -> dict:
        """Return Base BrowsingPolicy merged with OperationsControl limits and active overrides."""
        saved = self.store.get("browsing_policy") or {}
        base = BrowsingPolicy().model_dump() | saved if saved else BrowsingPolicy().model_dump()
        base_limits = self.base_account_limits()
        if isinstance(base_limits, dict):
            for k in ("max_per_hour", "max_per_day"):
                if k in base_limits:
                    base[k] = base_limits[k]
        ov = self.overrides.effective_dict()
        patch: dict = {}
        browsing_ov = ov.get("browsing")
        if isinstance(browsing_ov, dict):
            for k, v in browsing_ov.items():
                if k in BrowsingPolicy.model_fields and not is_operation_t2_key(k):
                    patch[k] = v
        pipelines_ov = ov.get("pipelines")
        if isinstance(pipelines_ov, dict):
            for k in ("discovery_enabled", "inbox_enabled"):
                if k in pipelines_ov:
                    patch[k] = bool(pipelines_ov[k])
        quotas_ov = ov.get("quotas")
        if isinstance(quotas_ov, dict):
            for k in ("max_per_hour", "max_per_day"):
                if k in quotas_ov:
                    patch[k] = quotas_ov[k]
        merged = base | patch
        try:
            return BrowsingPolicy.model_validate(merged).model_dump()
        except Exception:
            return merged

    def configure(self, patch, *, account_id=None, character=None):
        if not isinstance(patch, dict) or set(patch) - set(OperationsPolicy.model_fields):
            raise ValueError("未知自动化控制字段")
        old = self.base_policy()
        base = {key: old[key] for key in OperationsPolicy.model_fields}
        value = OperationsPolicy.model_validate(base | patch).model_dump()
        if value["emergency"] and patch.get("enabled") is True:
            raise ValueError("紧急停止仍有效，请先显式解除后再启用")
        if value["emergency"]:
            value["enabled"] = False
        binding = {
            key: old[key]
            for key in ("epoch", "enabled_at", "account_id", "character_id", "character_version")
        }
        if value["enabled"] and (not old["enabled"] or account_id is not None or character is not None):
            if not account_id or not character:
                raise ValueError("启用自动化前须核验账号与角色")
            binding.update(
                account_id=str(account_id),
                character_id=character["id"],
                character_version=character["version"],
                enabled_at=time.time(),
            )
        if value != base or (value["enabled"] and binding != {key: old[key] for key in binding}):
            binding["epoch"] += 1
        if value["emergency"]:
            value["enabled"] = False
        with self.store.db:
            self.store.db.execute(
                "INSERT OR REPLACE INTO kv VALUES('operations_policy',?)", (json.dumps(value),)
            )
            self.store.db.execute(
                "INSERT OR REPLACE INTO kv VALUES('operations_binding',?)", (json.dumps(binding),)
            )
            if patch.get("enabled") is True:
                self.store.db.execute("INSERT OR REPLACE INTO kv VALUES('operation_stop_requested','false')")
            if limits := {key: value[key] for key in ("max_per_hour", "max_per_day") if key in patch}:
                self.store.db.execute("INSERT OR REPLACE INTO kv VALUES('operation_explicit_account_limits',?)",
                                      (json.dumps(self.base_account_limits() | limits),))
                existing_browsing = self.store.get("browsing_policy")
                if isinstance(existing_browsing, dict):
                    synced_browsing = BrowsingPolicy.model_validate(existing_browsing | limits).model_dump()
                    self.store.db.execute(
                        "INSERT OR REPLACE INTO kv VALUES('browsing_policy',?)", (json.dumps(synced_browsing),)
                    )
        if self.agenda and (old["enabled"] != value["enabled"] or old["emergency"] != value["emergency"]):
            self.agenda.wake()
        return self.policy()

    def base_account_limits(self):
        return self.store.get("operation_explicit_account_limits", {})

    def account_limits(self):
        base = self.base_account_limits()
        quotas_ov = self.overrides.effective_dict().get("quotas")
        if not isinstance(quotas_ov, dict) or not quotas_ov:
            return base
        ov_limits = {k: quotas_ov[k] for k in ("max_per_hour", "max_per_day") if k in quotas_ov}
        return base | ov_limits

    def permits(self, capability):
        if capability == "exploration" and (
            not self.autonomous_window_open() or self.storage_pressure.status()["state"] != "normal"
        ):
            return False
        return not self.agenda or self.agenda.permits(capability)

    def effective(self, channel, base):
        result = dict(base)
        policy = self.policy()
        if not policy["enabled"] or policy["emergency"]:
            for key in AUTOMATIC_SWITCHES.get(channel, ()):
                if key in result:
                    result[key] = False
        else:
            if channel == "browsing" and not self.permits("exploration"):
                result["discovery_enabled"] = False
            if not self.permits("interaction"):
                for key in ("auto_reply", "auto_send", "mention_reply_enabled", "message_reply_enabled"):
                    if key in result:
                        result[key] = False
            if channel == "dynamics" and not self.permits("exploration"):
                result["enabled"] = False
        return result

    def assert_review_writable(self, account_id):
        """A running review can generate drafts, but cannot write to its account."""
        review = self.store.get("browsing_review_session", {})
        if review.get("state") in {"starting", "running"} and str(account_id) == review.get("account_id"):
            raise ValueError("当前为验收模式，草稿已保存，等待审核")

    def assert_scheduled_video_allowed(self, *, account_id, character):
        """Read-only admission shared by video readiness and the scheduled write transaction."""
        self.assert_review_writable(account_id)
        policy = self.policy()
        if policy["emergency"] or self.draining:
            raise ValueError("运营已急停或正在收尾，保留待发视频")
        if not self.autonomous_window_open():
            raise ValueError("当前不在每日自主运营窗口，保留待发视频")
        current = self.store.character()
        if (character["id"], character["version"]) != (current["id"], current["version"]):
            raise ValueError("定时视频的角色版本已变化")
        return policy

    def comments_cooldown_until(self, account):
        if not account:
            return 0.0
        try:
            return float(self.store.get(f"operation_comments_resume:{account}", 0) or 0)
        except (TypeError, ValueError):
            return 0.0

    def assert_allowed(self, *, automatic, channel, account_id, character, epoch=None, recipient=None,
                       verified_owner_contact=False):
        self.assert_review_writable(account_id)
        if automatic and not self.autonomous_window_open() and not (
            channel == "messages" and (verified_owner_contact or str(recipient or "") in owner_uids(character))
        ):
            raise ValueError("当前不在每日自主运营窗口，保留草稿")
        if automatic and channel == "comments" and (due := self.comments_cooldown_until(account_id)) > time.time():
            raise SendLimitReached("评论临时暂停，保留草稿", due)
        if automatic and self.agenda:
            # Both discovery and direct interaction can produce public comments.
            permitted = self.permits("exploration") if channel == "dynamics" else self.permits("interaction")
            if not permitted and not (channel == "comments" and self.permits("exploration")):
                raise ValueError("当前日程暂缓自动发送，保留草稿")
        if automatic and self.draining:
            raise ValueError("运营正在收尾，保留待发送草稿")
        return self.assert_authorized(automatic=automatic, channel=channel, account_id=account_id,
                                      character=character, epoch=epoch)

    def assert_authorized(self, *, automatic, channel, account_id, character, epoch=None):
        """Validate processing ownership; unlike write admission this permits review."""
        policy = self.policy()
        if automatic and policy["emergency"]:
            raise ValueError("紧急停止：禁止所有自动收发")
        if automatic and not policy["enabled"]:
            raise ValueError("自主运营已停止，禁止自动提交")
        if epoch is not None and (not policy["enabled"] or policy["epoch"] != epoch):
            raise ValueError("自动化授权版本已撤销，保留草稿")
        if (
            automatic
            and policy["enabled"]
            and (
                str(account_id) != policy["account_id"]
                or character["id"] != policy["character_id"]
                or character["version"] != policy["character_version"]
            )
        ):
            raise ValueError("自动化账号或角色版本已变化")
        current = self.store.character()
        # A manual approval can publish a retained draft from this OC's history.
        # Automatic work remains bound to the currently active version.
        if character["id"] != current["id"] or automatic and character["version"] != current["version"]:
            raise ValueError("当前账号任务的角色版本已变化")
        return policy

    def get_attempt(self, token):
        return self.revisions.get(token)

    def reply_pending(self, account_id, intent):
        """Use the resolved ledger, including retries, across public replies and private handoffs."""
        target = _reply_target(intent)
        if target is None:
            return False
        return any(
            _reply_target(row[0]) == target
            for row in self.store.db.execute(
                "SELECT intent FROM operation_write_attempts WHERE account_id=? "
                "AND channel IN ('comments','messages') AND resolved_status IN ('sending','uncertain')",
                (str(account_id),),
            )
        )

    def issue_revision_ticket(self, previous_token, *, binding, content_hash, automatic=None, epoch=None):
        with self.store.db:
            self.store.db.execute("BEGIN IMMEDIATE")
            previous = self.revisions.rejected_head(previous_token)
            automatic = bool(previous["automatic"]) if automatic is None else automatic
            character = {"id": previous["character_id"], "version": previous["character_version"]}
            policy = self.assert_allowed(
                automatic=automatic,
                channel=previous["channel"],
                account_id=previous["account_id"],
                character=character,
                epoch=epoch,
            )
            return self.revisions.issue(
                previous,
                binding=binding,
                content_hash=content_hash,
                automatic=automatic,
                epoch=policy["epoch"],
            )

    def reconcile_attempt(self, token, *, account_id, binding, receipt):
        with self.store.db:
            self.store.db.execute("BEGIN IMMEDIATE")
            self.revisions.resolve(token, account_id=account_id, binding=binding, receipt=receipt)
            self.browsing_quotas.settle_reply(token, "published", receipt=receipt)
        return self.get_attempt(token)

    def reserve(
        self,
        account_id,
        character,
        intent,
        channel,
        *,
        recipient="",
        automatic=False,
        limits=None,
        epoch=None,
        binding=None,
        revision_ticket=None,
        content_hash=None,
        admission_hook=None,
        scheduled_guard=None,
        exempt_recipient_cooldown=None,
    ):
        if not isinstance(intent, str) or not intent or len(intent) > 1000 or not str(account_id):
            raise ValueError("发送需要固定账号与来源意图")
        now, token = time.time(), str(uuid4())
        limits = limits or {}
        db = self.store.db
        # No await occurs in this transaction. Separate processes contend on
        # SQLite's write lock rather than racing independent in-memory locks.
        with db:
            db.execute("BEGIN IMMEDIATE")
            if scheduled_guard is None:
                policy = self.assert_allowed(
                    automatic=automatic, channel=channel, account_id=account_id, character=character, epoch=epoch,
                    recipient=recipient,
                )
            else:
                if channel != "video_publish" or not automatic or epoch is not None or revision_ticket is not None:
                    raise ValueError("定时授权仅用于许可窗口内的首次视频投稿")
                policy = self.assert_scheduled_video_allowed(account_id=account_id, character=character)
                scheduled_guard()
            previous = None
            # An unresolved turn blocks later sends to that inbox, including other entry points.
            if channel == "messages" and recipient and db.execute(
                "SELECT 1 FROM operation_write_attempts WHERE account_id=? AND channel='messages' "
                "AND recipient=? AND resolved_status IN ('sending','uncertain') LIMIT 1",
                (str(account_id), str(recipient)),
            ).fetchone():
                raise ValueError("同一私信会话有在途或待核对的发送")
            target = (binding or {}).get("target", {})
            if channel == "comments" and target.get("root") not in (None, "", "0", 0) and db.execute(
                "SELECT 1 FROM operation_write_attempts w JOIN operation_write_bindings b ON b.root_token=w.root_token "
                "WHERE w.account_id=? AND w.channel='comments' AND w.resolved_status IN ('sending','uncertain') "
                "AND json_extract(b.binding_json,'$.target.root')=? "
                "AND json_extract(b.binding_json,'$.target.resource_type')=? LIMIT 1",
                (str(account_id), str(target["root"]), target.get("resource_type")),
            ).fetchone():
                raise ValueError("同一评论楼有在途或待核对的发送")
            if revision_ticket is not None:
                previous = self.revisions.validate_ticket(
                    revision_ticket,
                    binding=binding,
                    content_hash=content_hash,
                    automatic=automatic,
                    epoch=policy["epoch"],
                    identity={
                        "account_id": str(account_id),
                        "character_id": character["id"],
                        "character_version": character["version"],
                        "intent": intent,
                        "channel": channel,
                        "recipient": str(recipient),
                    },
                )
            elif db.execute(
                "SELECT 1 FROM account_writes WHERE account_id=? AND intent=? AND "
                "(character_id=? OR (channel=? AND ? IN ('comment_likes','dynamic_likes')))",
                (str(account_id), intent, character["id"], channel, channel),
            ).fetchone():
                raise ValueError("此回应意图已尝试提交，禁止重复发送")
            if channel in {"comments", "messages"} and self.reply_pending(account_id, intent):
                raise ValueError("同一回应目标有在途或待核对的发送，禁止重复发送")
            blocks = []
            where = "account_id=? AND started_at>? AND channel=?"
            if channel == "comments":
                where += " AND " + COMMENT_WRITE_FILTER
            account_where = ("account_id=? AND started_at>? AND channel NOT IN (SELECT value FROM json_each(?)) "
                             f"AND (channel<>'comments' OR {COMMENT_WRITE_FILTER})")
            for detail, quotas, condition, channel_filter in (
                ("渠道", limits, where, channel),
                ("账号全渠道", self.account_limits() if channel not in REACTION_CHANNELS else {},
                 account_where, json.dumps(sorted(REACTION_CHANNELS))),
            ):
                for seconds, name, label in ((3600, "max_per_hour", "每小时"), (86400, "max_per_day", "滚动24小时")):
                    maximum = quotas.get(name, 0)
                    if not maximum:
                        continue
                    cutoff = db.execute(
                        f"SELECT started_at FROM operation_write_attempts WHERE {condition} "
                        "ORDER BY started_at DESC LIMIT 1 OFFSET ?",
                        (str(account_id), now - seconds, channel_filter, maximum - 1),
                    ).fetchone()
                    if cutoff:
                        blocks.append(SendLimitReached(f"达到{detail}{label}发送频率上限", cutoff[0] + seconds))
            if blocks:
                raise max(blocks, key=lambda error: error.next_at)
            cooldown = max(policy["recipient_cooldown_seconds"], limits.get("recipient_cooldown_seconds", 0))
            if exempt_recipient_cooldown is None:
                exempt_recipient_cooldown = bool(recipient and str(recipient).strip() in owner_uids(character))
            if recipient and cooldown and not exempt_recipient_cooldown:
                last = db.execute(
                    "SELECT MAX(started_at) FROM operation_write_attempts WHERE account_id=? "
                    "AND recipient=? AND started_at>? AND NOT(root_token=? AND resolved_status='rejected')",
                    (str(account_id), str(recipient), now - cooldown, previous["root_token"] if previous else ""),
                ).fetchone()[0]
                if last is not None:
                    raise SendLimitReached("该用户跨渠道回复仍在冷却中", last + cooldown)
            if admission_hook is not None:
                admission_hook(token)
            values = (
                token,
                str(account_id),
                character["id"],
                character["version"],
                intent,
                channel,
                str(recipient),
                int(automatic),
                policy["epoch"],
                now,
                None,
            )
            if previous is None:
                db.execute("INSERT INTO account_writes VALUES(?,?,?,?,?,?,?,?,?,'sending',?,?,NULL)", values)
                self.revisions.bind_initial(token, binding)
            else:
                self.revisions.insert_retry(revision_ticket, previous, values)
        if self.on_reserved:
            self.on_reserved()
        return token

    def finish(self, token, status, *, receipt=None, error=None):
        if status not in {"published", "rejected", "uncertain", "cancelled"}:
            raise ValueError("无效发送结果")
        with self.store.db:
            row = self.get_attempt(token)
            if row is None:
                raise ValueError("发送预约不存在")
            if row["status"] != "sending":
                raise ValueError("发送结果已终结，不能重写")
            table = "account_writes" if row["previous_token"] is None else "operation_write_retries"
            self.store.db.execute(
                f"UPDATE {table} SET status=?,receipt=?,error=? WHERE token=?",
                (status, json.dumps(receipt, ensure_ascii=False) if receipt else None, error, token),
            )
            self.browsing_quotas.settle_reply(token, status, receipt=receipt)

    def status(self):
        return {
            "policy": self.policy(),
            "channel_blocks": [],
            "attempts": self.store.all(
                "SELECT account_id,channel,resolved_status AS status,COUNT(*) AS count "
                "FROM operation_write_attempts GROUP BY account_id,channel,resolved_status"
            ),
        }
