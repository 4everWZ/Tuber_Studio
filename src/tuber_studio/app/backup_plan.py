"""UTC retention buckets shared by manual previews and automatic maintenance."""

import hashlib
import json
from dataclasses import asdict
from datetime import UTC, datetime, timedelta

from ..core.backup_rotation import BackupFile, BackupItem, BackupPolicy


def keep_reasons(files: list[BackupFile], policy: BackupPolicy, now: float) -> dict[str, str]:
    """Pins are extra. Each calendar bucket independently selects its newest point."""
    today = datetime.fromtimestamp(now, UTC).date()
    monday = today - timedelta(days=today.weekday())
    reasons = {}
    seen = set()
    latest = policy.latest
    for item in sorted(files, key=lambda f: (f.created_at, f.id), reverse=True):
        if item.problem or item.created_at > now:
            continue
        if item.pinned:
            reasons[item.id] = "号主保护"
            continue
        date = datetime.fromtimestamp(item.created_at, UTC).date()
        slots = (
            ("日", (today - date).days, policy.daily),
            ("周", (monday - (date - timedelta(days=date.weekday()))).days // 7, policy.weekly),
            ("月", (today.year - date.year) * 12 + today.month - date.month, policy.monthly),
        )
        if latest:
            reasons[item.id] = "最近回退点"
            latest -= 1
        for label, offset, count in slots:
            if 0 <= offset < count and (label, offset) not in seen:
                reasons.setdefault(item.id, f"按{label}保留")
                seen.add((label, offset))
    return reasons


def projection(files: list[BackupFile], policy: BackupPolicy, now: float) -> list[BackupItem]:
    reasons = keep_reasons(files, policy, now)
    unsafe = any(f.problem or f.created_at > now for f in files)
    items = []
    for f in sorted(files, key=lambda f: (f.created_at, f.id), reverse=True):
        problem = f.problem or ("备份时间晚于当前时间" if f.created_at > now else "")
        reason = reasons.get(f.id, "")
        if problem:
            action, reason = "blocked", "保留原件，需检查"
        elif not f.compressed:
            action = "compress"
            reason = reason or "先压缩校验，本轮保留"
        elif not f.verified:
            action = "verify"
            reason = reason or "先验证还原，本轮保留"
        elif reason:
            action = "keep"
        elif unsafe:
            action, reason = "blocked", "存在异常备份，暂停清理"
        else:
            action, reason = "remove", "超出保留范围"
        items.append(BackupItem(
            id=f.id, created_at=f.created_at, revision=f.revision, size=f.size,
            compressed=f.compressed, verified=f.verified, pinned=f.pinned, problem=problem,
            action=action, reason=reason,
        ))
    return items


def version(files, policy, now, plugin_id, generation, sequence):
    content = [
        plugin_id, generation, sequence, policy.model_dump(), datetime.fromtimestamp(now, UTC).date().isoformat(),
        [asdict(f) for f in sorted(files, key=lambda f: f.id)],
    ]
    return hashlib.sha256(json.dumps(content, sort_keys=True).encode()).hexdigest()
