"""One creation budget for native Studio assets and finalized recording segments."""

from __future__ import annotations

import json
import math
import os
import shutil
import time
from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

import psutil

from ....core.storage_accounting import reserved_on
from ....core.storage_pressure import maintenance_reserve
from ....core.validation import linked
from .inventory import inventory, safe_file, usage
from .models import CleanupResult, SpaceCleanup, SpaceConflict, SpaceInsufficient, SpaceStatus

DEFAULT_QUOTA_GIB = 50


class CreativeSpace:
    def __init__(self, runtime):
        self.base = Path(runtime.settings.runtime)
        self.root = self.base / "creative_space"
        if linked(self.root):
            raise ValueError("创作空间不能使用链接目录")
        self.root.mkdir(exist_ok=True)
        self.store = runtime.store
        self.cache = getattr(runtime, "cache", None)
        self.owner = os.getpid()
        self.started = psutil.Process(self.owner).create_time()
        with self.store._lock:
            self.store.db.executescript("""
                CREATE TABLE IF NOT EXISTS creative_assets(
                    id TEXT PRIMARY KEY, path TEXT UNIQUE NOT NULL, category TEXT NOT NULL,
                    source TEXT NOT NULL, size INTEGER NOT NULL, mtime INTEGER NOT NULL,
                    expires REAL, protected INTEGER NOT NULL);
                CREATE INDEX IF NOT EXISTS creative_expiry ON creative_assets(category, protected, expires);
                CREATE TABLE IF NOT EXISTS creative_references(
                    asset_id TEXT NOT NULL REFERENCES creative_assets(id) ON DELETE CASCADE,
                    reference TEXT NOT NULL, PRIMARY KEY (asset_id, reference));
                CREATE TABLE IF NOT EXISTS creative_reservations(
                    token TEXT PRIMARY KEY, amount INTEGER NOT NULL, purpose TEXT NOT NULL,
                    owner INTEGER NOT NULL, started REAL NOT NULL);
            """)
        if self.cache is not None:
            self.cache.creative_space = self
        # Character assets and derived media share the Studio store even when
        # their adapters are created independently by the workbench or a tool.
        self.store.creative_space = self
        self.recover()

    @contextmanager
    def transaction(self):
        # Keep the quota check and its mutation indivisible across writers and SQLite connections.
        with self.store._lock:
            db = self.store.db
            if db.in_transaction:
                yield db
            else:
                with db:
                    db.execute("BEGIN IMMEDIATE")
                    yield db

    def recover(self):
        """Release only orphaned holds. Partial files remain charged and visible for inspection."""
        with self.transaction() as db:
            for row in self.store.all("SELECT * FROM creative_reservations"):
                try:
                    if psutil.Process(row["owner"]).create_time() == row["started"]:
                        continue
                except psutil.NoSuchProcess:
                    pass
                except psutil.AccessDenied:
                    continue
                db.execute("DELETE FROM creative_reservations WHERE token=?", (row["token"],))

    def held_on(self, device):
        if self.base.stat().st_dev != device:
            return 0
        return self.store.one("SELECT COALESCE(SUM(amount),0) AS n FROM creative_reservations")["n"]

    def _capacity(self, used):
        quota = int(self.store.get("replay_policy", {}).get("quota_gib", DEFAULT_QUOTA_GIB)) * 1024**3
        held = self.held_on(self.base.stat().st_dev)
        free = shutil.disk_usage(self.base).free
        available = max(0, min(quota - used, free - maintenance_reserve(self.store, self.base) - reserved_on(self.base)) - held)
        return dict(
            quota_bytes=quota,
            used_bytes=used,
            reserved_bytes=held,
            disk_free_bytes=free,
            available_bytes=available,
            over_quota_bytes=max(0, used + held - quota),
        )

    def _snapshot(self):
        entries = inventory(self.base, self.store, self.cache, now=time.time())
        assets = sorted((item for item, _ in entries.values()), key=lambda item: (item.category, item.id))
        capacity = self._capacity(sum(item.size_bytes for item in assets))
        # A missing or replaced registration may indicate a broken mount or
        # incomplete restore. Keep every asset until the inventory is consistent.
        if any(item.state in {"missing", "changed"} for item in assets):
            for item in assets:
                item.reclaimable = False
        # A cleanup approval must not apply to a replaced file or a newly acquired reference.
        revision = sha256(str(capacity["quota_bytes"]).encode())
        for item in assets:
            file = entries[item.id][1]
            revision.update(item.model_dump_json().encode())
            if file is not None:
                revision.update(json.dumps(file.stamp).encode())
        return SpaceStatus(
            revision=revision.hexdigest(),
            **capacity,
            assets=assets,
            protected_bytes=sum(a.size_bytes for a in assets if not a.can_delete),
            reclaimable_bytes=sum(a.size_bytes for a in assets if a.reclaimable),
            missing_count=sum(a.state == "missing" for a in assets),
            unclassified_count=sum(a.state in {"unclassified", "changed"} for a in assets),
        ), entries

    def status(self) -> SpaceStatus:
        with self.store._lock:
            return self._snapshot()[0]

    def automatic_cleanup_allowed(self) -> bool:
        """Apply the same consistency guard to automatic eviction in the legacy cache."""
        with self.store._lock:
            if not self.store.one("SELECT 1 FROM creative_assets LIMIT 1"):
                return True
            return not any(asset.state in {"missing", "changed"} for asset in self.status().assets)

    def reserve(self, size_bytes: int, *, purpose: str) -> str:
        if type(size_bytes) is not int or size_bytes <= 0 or not purpose.strip():
            raise ValueError("预留需要正整数大小和用途")
        with self.transaction() as db:
            capacity = self._capacity(usage(self.base))
            if capacity["available_bytes"] < size_bytes:
                raise SpaceInsufficient(
                    f"创作空间不足，需 {size_bytes} 字节，可用 {capacity['available_bytes']} 字节"
                )
            token = uuid4().hex
            db.execute(
                "INSERT INTO creative_reservations VALUES(?,?,?,?,?)",
                (token, size_bytes, purpose, self.owner, self.started),
            )
            return token

    def release(self, token: str):
        with self.transaction() as db:
            db.execute(
                "DELETE FROM creative_reservations WHERE token=? AND owner=? AND started=?",
                (token, self.owner, self.started),
            )

    def commit(
        self,
        token: str,
        path: Path,
        *,
        category: str,
        source: str,
        protected: bool = False,
        expires_at: float | None = None,
    ) -> str:
        path = Path(path)
        if (
            not category.strip()
            or type(protected) is not bool
            or (expires_at is not None and not math.isfinite(expires_at))
        ):
            raise ValueError("素材类别、保护或到期时间无效")
        with self.transaction() as db:
            reservation = self.store.one(
                "SELECT * FROM creative_reservations WHERE token=? AND owner=? AND started=?",
                (token, self.owner, self.started),
            )
            if not reservation:
                raise SpaceConflict("写入预留已失效")
            info = safe_file(self.root, path)
            if info.st_size > reservation["amount"]:
                raise SpaceInsufficient("素材超过本次预留空间，请重新预留")
            relative = path.relative_to(self.base).as_posix()
            if self.store.one("SELECT id FROM creative_assets WHERE path=?", (relative,)):
                raise SpaceConflict("已登记的素材不能覆盖")
            asset_id = uuid4().hex
            db.execute(
                "INSERT INTO creative_assets VALUES(?,?,?,?,?,?,?,?)",
                (
                    asset_id,
                    relative,
                    category,
                    source,
                    info.st_size,
                    info.st_mtime_ns,
                    expires_at,
                    int(protected),
                ),
            )
            db.execute("DELETE FROM creative_reservations WHERE token=?", (token,))
            return asset_id

    def path(self, asset_id: str) -> Path:
        row = self.store.one("SELECT path,size,mtime FROM creative_assets WHERE id=?", (asset_id,))
        if not row:
            raise ValueError("未找到素材")
        path = self.base / row["path"]
        info = safe_file(self.root, path)
        if (info.st_size, info.st_mtime_ns) != (row["size"], row["mtime"]):
            raise SpaceConflict("素材内容发生变化，请重新核对")
        return path

    def reference(self, asset_id: str, ref: str, active: bool = True):
        if not ref.strip() or type(active) is not bool:
            raise ValueError("引用标识无效")
        with self.transaction() as db:
            if active:
                self.path(asset_id)
                db.execute("INSERT OR IGNORE INTO creative_references VALUES(?,?)", (asset_id, ref))
            else:
                db.execute(
                    "DELETE FROM creative_references WHERE asset_id=? AND reference=?", (asset_id, ref)
                )

    def protect(self, asset_id: str, protected: bool, *, revision: str | None = None):
        if type(protected) is not bool:
            raise ValueError("保护状态无效")
        with self.transaction() as db:
            if revision is not None and self.status().revision != revision:
                raise SpaceConflict("素材清单已变更，请刷新后再设置保护")
            self.path(asset_id)
            db.execute("UPDATE creative_assets SET protected=? WHERE id=?", (int(protected), asset_id))

    def expire_at(self, asset_id: str, timestamp: float):
        if not math.isfinite(timestamp):
            raise ValueError("录播期限无效")
        with self.transaction() as db:
            updated = db.execute(
                "UPDATE creative_assets SET expires=? WHERE id=? AND category='recording'",
                (timestamp, asset_id),
            )
            if not updated.rowcount:
                raise ValueError("未找到整场录播素材")

    def maintain(self) -> CleanupResult:
        with self.transaction():
            pending = self.store.one(
                "SELECT 1 FROM creative_assets a WHERE protected=0 AND "
                "(category='temporary' OR (category='recording' AND expires<=?)) "
                "AND NOT EXISTS(SELECT 1 FROM creative_references r WHERE r.asset_id=a.id) LIMIT 1",
                (time.time(),),
            )
            if not pending:
                return CleanupResult(freed_bytes=0, skipped=[], removed=[])
            return self._clean(None)

    def cleanup(self, body: SpaceCleanup) -> CleanupResult:
        """Only the authenticated owner endpoint may submit a scoped confirmation."""
        if not body.confirm:
            raise ValueError("请确认本次要清理的素材")
        with self.transaction():
            return self._clean(body)

    def _clean(self, body):
        status, entries = self._snapshot()
        if body is not None and status.revision != body.revision:
            raise SpaceConflict("素材清单已变更，请重新确认清理范围")
        selected = body.asset_ids if body else [a.id for a in status.assets if a.reclaimable]
        result = CleanupResult(freed_bytes=0, skipped=[], removed=[])
        for key in selected:
            entry = entries.get(key)
            if entry is None or not entry[0].can_delete or entry[1] is None:
                result.skipped.append(key)
                continue
            asset, file = entry
            try:
                info = safe_file(self.base, file.path)
                if (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns) != file.stamp:
                    raise ValueError("素材已更换")
                file.path.unlink()
            except (ValueError, OSError):
                result.skipped.append(key)
                continue
            self.store.db.execute("DELETE FROM creative_assets WHERE id=?", (key,))
            result.freed_bytes += asset.size_bytes
            result.removed.append(key)
        return result


@contextmanager
def budget(owner, size_bytes: int, *, purpose: str):
    """Hold capacity for a domain-owned file group, which remains visible via inventory."""
    space = getattr(owner, "creative_space", None)
    token = space.reserve(size_bytes, purpose=purpose) if space is not None else None
    try:
        yield
    finally:
        if token:
            space.release(token)
