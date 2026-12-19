"""Local gallery policy and role preferences. Delivery and the resulting preference commit together."""

from __future__ import annotations

import time
from contextlib import nullcontext

from .gallery_search import sync_gallery_fts_asset
from .meme_policy import CurationCommand, access_view, allowed
from .meme_selection import auto_curate


def install_curation(store):
    store.db.executescript("""
        CREATE TABLE IF NOT EXISTS meme_grants(
            asset_id TEXT PRIMARY KEY REFERENCES meme_assets(asset_id),
            tier TEXT NOT NULL, max_scope TEXT NOT NULL, source_id TEXT NOT NULL DEFAULT '',
            audience TEXT NOT NULL DEFAULT '', character_id TEXT NOT NULL DEFAULT '',
            restriction TEXT NOT NULL DEFAULT '');
        CREATE INDEX IF NOT EXISTS meme_grant_source_idx ON meme_grants(source_id);
        CREATE TABLE IF NOT EXISTS meme_preferences(
            character_id TEXT NOT NULL, asset_id TEXT NOT NULL REFERENCES meme_assets(asset_id),
            favorite INTEGER NOT NULL, managed_by TEXT NOT NULL, reason TEXT NOT NULL, category TEXT NOT NULL,
            updated_at REAL NOT NULL, PRIMARY KEY(character_id,asset_id));
        CREATE INDEX IF NOT EXISTS meme_usage_role_idx ON meme_usage_log(character_id,asset_id,used_at);
        CREATE INDEX IF NOT EXISTS meme_asset_digest_idx ON meme_assets(sha256);
    """)
    if not any(r["name"] == "owner" for r in store.all("PRAGMA table_info(meme_rejected_hashes)")):
        store.execute("ALTER TABLE meme_rejected_hashes ADD COLUMN owner TEXT NOT NULL DEFAULT ''")


def attach_grant(db, asset_id, grant):
    if grant is not None:
        db.execute(
            """INSERT INTO meme_grants(asset_id,tier,max_scope,source_id,audience,character_id)
               VALUES(?,?,?,?,?,?)""",
            (asset_id, grant.tier, grant.usage_scope, grant.source_id, grant.audience, grant.character_id),
        )


def _preference(row=None, counts=None):
    row, counts = row or {}, counts or {}
    return dict(
        favorite=bool(row.get("favorite")), managed_by=row.get("managed_by", "none"),
        reason=row.get("reason", ""), group=row.get("category", ""),
        uses=counts.get("uses", 0), together=counts.get("together") or 0,
        last_used_at=counts.get("last_used_at"),
    )


def _pair(row):
    return row.get("channel", ""), row.get("account_id", ""), row.get("session_key", "")


class GalleryCuration:
    """MemeCatalog methods sharing its store, validated asset lookups and lock."""

    def _project(self, assets, character_id, audience=None):
        if not assets:
            return assets
        preferences = {row["asset_id"]: row for row in self.store.all(
            "SELECT * FROM meme_preferences WHERE character_id=?", (character_id,),
        )}
        stats = {row["asset_id"]: row for row in self.store.all(
            """SELECT asset_id,COUNT(*) AS uses,MAX(used_at) AS last_used_at,
               SUM(channel=? AND account_id=? AND session_key=? AND session_key<>'') AS together
               FROM meme_usage_log WHERE character_id=? AND receipt_key IS NOT NULL GROUP BY asset_id""",
            (*_pair(audience or {}), character_id),
        )}
        for item in assets:
            key = item["asset_id"]
            item["curation"] = _preference(preferences.get(key), stats.get(key))
        return assets

    def blocked_bundled_memes(self) -> tuple[set[str], set[str]]:
        """The on-disk pack cannot reinstate withdrawn, private or interaction-only entries."""
        rows = self.store.all(
            """SELECT a.blob_name,a.sha256,a.enabled,a.deleted,a.usage_scope,
                      g.restriction,g.audience,g.max_scope
               FROM meme_assets a LEFT JOIN meme_grants g USING(asset_id)
               WHERE a.storage_kind='existing_user_assets'"""
        )
        blocked = [row for row in rows if row["deleted"] or row["usage_scope"] != "all_channels"
                   or not allowed(row)]
        return {row["blob_name"] for row in blocked}, {row["sha256"] for row in blocked}

    def public_picker(self, character, *, usage_scope=None):
        role = self._character(character)
        return self._project(self.list(role, usage_scope=usage_scope), role)

    def management(self, character, *, usage_scope=None):
        role = self._character(character)
        return self._project(self.list(role, include_disabled=True, usage_scope=usage_scope, management=True), role)

    def eligible(self, character, *, character_id, account_id, channel, session_key, private=False):
        if self._character(character) != character_id:
            raise ValueError("角色已切换，请重新选择素材")
        audience = dict(character_id=character_id, account_id=account_id, channel=channel,
                        session_key=session_key, private=private)
        return self._project(self.list(character, audience=audience), character_id, audience)

    def require_usage(self, asset_id, *, character_id, account_id, channel, session_key, private=False):
        audience = dict(character_id=character_id, account_id=account_id, channel=channel,
                        session_key=session_key, private=private)
        return self.read(asset_id, character_id, audience=audience)["asset"]

    def _set_preference(self, role, asset_id, manager, favorite, reason, group, now):
        self.store.db.execute(
            """INSERT INTO meme_preferences VALUES(?,?,?,?,?,?,?)
               ON CONFLICT(character_id,asset_id) DO UPDATE SET
               favorite=excluded.favorite,managed_by=excluded.managed_by,reason=excluded.reason,
               category=excluded.category,updated_at=excluded.updated_at""",
            (role, asset_id, int(favorite), manager, reason[:160], group.strip()[:60], now),
        )

    def _save_preference(self, role, asset_id, action, group):
        if action == "release":
            self.store.db.execute(
                "DELETE FROM meme_preferences WHERE character_id=? AND asset_id=?", (role, asset_id),
            )
            return
        previous = _preference(self.store.one(
            "SELECT * FROM meme_preferences WHERE character_id=? AND asset_id=?", (role, asset_id),
        ))
        self._set_preference(
            role, asset_id, "owner", previous["favorite"] if action == "organize" else action == "favorite",
            {"favorite": "号主收藏", "unfavorite": "号主取消收藏", "organize": "号主整理"}[action],
            group if action == "organize" else (group or previous["group"]), time.time(),
        )

    def _on_delivery(self, asset_id, audience, used_at, curation):
        role = audience["character_id"]
        if not role:
            return
        # A late receipt is still counted, but cannot restore permissions or revive an owner decision.
        row = self.store.one(
            """SELECT a.enabled,a.usage_scope,a.deleted,g.audience,g.max_scope,g.restriction
               FROM meme_assets a LEFT JOIN meme_grants g USING(asset_id) WHERE asset_id=?""", (asset_id,),
        )
        if not row or row["deleted"] or not allowed(row, audience):
            return
        recent = self.store.all(
            """SELECT u.asset_id,COUNT(*) AS uses,MAX(u.used_at) AS last_used_at,
               SUM(u.channel=? AND u.account_id=? AND u.session_key=? AND u.session_key<>'') AS together,
               p.favorite,p.managed_by,p.reason,p.category
               FROM meme_usage_log u LEFT JOIN meme_preferences p USING(character_id,asset_id)
               WHERE u.character_id=? AND u.receipt_key IS NOT NULL
               AND (u.asset_id=? OR (p.managed_by='aqua' AND p.favorite=1))
               GROUP BY u.asset_id""", (*_pair(audience), role, asset_id),
        )
        for stats in recent:
            key = stats["asset_id"]
            delivered = key == asset_id
            if stats["managed_by"] == "owner" or stats["last_used_at"] > used_at:
                continue
            asset = {"asset_id": key, "curation": _preference(stats if stats["managed_by"] else {}, stats)}
            decision = (curation if delivered else None) or auto_curate(asset, now=used_at, delivered=delivered)
            if isinstance(decision, dict) and type(decision.get("favorite")) is bool:
                self._set_preference(role, key, "aqua", decision["favorite"], str(decision.get("reason") or ""),
                                     str(decision.get("group") or ""), used_at)

    def _restriction(self, asset_id, restriction):
        self.store.db.execute(
            """INSERT INTO meme_grants(asset_id,tier,max_scope,restriction)
               VALUES(?,'legacy','all_channels',?)
               ON CONFLICT(asset_id) DO UPDATE SET restriction=excluded.restriction""",
            (asset_id, restriction),
        )
        self.store.db.execute("UPDATE meme_assets SET enabled=? WHERE asset_id=?", (int(not restriction), asset_id))

    def revoke_source(self, source_id):
        if not source_id:
            raise ValueError("缺少要撤销的来源")
        with self.store._lock, nullcontext() if self.store.db.in_transaction else self.store.db:
            rows = self.store.all(
                "SELECT asset_id FROM meme_grants WHERE source_id=? AND restriction<>'blocked'", (source_id,),
            )
            for row in rows:
                self._restriction(row["asset_id"], "revoked")
            if self.store.one("SELECT 1 FROM sqlite_master WHERE name='meme_gallery_fts'"):
                self.store.db.executemany("DELETE FROM meme_gallery_fts WHERE asset_id=?",
                                          [(row["asset_id"],) for row in rows])
        return len(rows)

    def undo_rejection(self, sha256, *, owner):
        if not owner:
            raise ValueError("缺少明确的禁止记录")
        with self.store._lock, nullcontext() if self.store.db.in_transaction else self.store.db:
            return bool(self.store.db.execute(
                "DELETE FROM meme_rejected_hashes WHERE sha256=? AND owner=?", (sha256, owner),
            ).rowcount)

    def curate(self, asset_id, command: CurationCommand, *, source_authorized=None):
        role, action = self._character(command.character_id), command.action
        with self.store._lock, self.store.db:
            row = self._row(asset_id)
            if row.get("audience") and row.get("grant_character") != role:
                raise ValueError("不能管理其他角色的私图")
            status = access_view(row)["status"]
            if action in ("block", "revoke"):
                if status == "blocked" and action != "block":
                    raise ValueError("已禁止的素材须先解除禁止")
                if action == "block":
                    self.record_rejected(row["sha256"], row["dhash"], owner="asset:" + asset_id)
                self._restriction(asset_id, "blocked" if action == "block" else "revoked")
            elif action == "restore":
                if status not in {"blocked", "revoked", "disabled", "limited"}:
                    raise ValueError("此素材无需恢复")
                if row.get("grant_source") and (
                    not source_authorized or not source_authorized(row["grant_source"])
                ):
                    raise ValueError("来源已停用或移除，无法恢复使用")
                if status == "blocked":
                    self.undo_rejection(row["sha256"], owner="asset:" + asset_id)
                if status == "limited":
                    self.store.db.execute(
                        "UPDATE meme_assets SET usage_scope=? WHERE asset_id=?",
                        (row.get("max_scope") or "all_channels", asset_id),
                    )
                self._restriction(asset_id, "")
            elif action == "limit":
                self.store.db.execute(
                    "UPDATE meme_assets SET usage_scope='interaction_only' WHERE asset_id=?", (asset_id,),
                )
            else:
                self._save_preference(role, asset_id, action, command.group)
            result = self._public(self._row(asset_id))
        sync_gallery_fts_asset(self.store, result)
        return self._project([result], role)[0]

    def _match_import(self, digest, grant, asset_id=None):
        """Deduplication can reuse bytes, never a wider audience or another authorization."""
        rows = self.store.all(
            """SELECT a.asset_id,g.audience,g.restriction,a.usage_scope,g.source_id,a.deleted FROM meme_assets a
               LEFT JOIN meme_grants g USING(asset_id)
               WHERE a.sha256=? ORDER BY a.created_at""", (digest,),
        )
        for row in rows:
            if asset_id and row["asset_id"] != asset_id:
                continue
            if row["restriction"] or (row.get("audience") and row["audience"] != grant.audience):
                raise ValueError("该素材已有受限授权，不能通过再次导入扩大范围")
            if row["deleted"]:
                if row["usage_scope"] == "interaction_only" and grant.usage_scope == "all_channels":
                    raise ValueError("不能通过重新登记扩大已有授权")
                continue
            if grant.audience != (row.get("audience") or ""):
                continue
            if (row["usage_scope"] == "all_channels" and grant.usage_scope == "interaction_only"
                    or (row.get("source_id") or "") != grant.source_id):
                raise ValueError("重复素材的授权范围不同，原记录未变更")
            return self._public(self._row(row["asset_id"]))
        return None
