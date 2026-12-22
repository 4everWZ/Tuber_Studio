"""Quota, deletion authority and recovery across legacy media and new recordings."""

import os
import time
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from tuber_studio.infra.media.creative_space import (
    CreativeSpace,
    SpaceCleanup,
    SpaceConflict,
    SpaceInsufficient,
)


@pytest.fixture
def space(runtime):
    return runtime.creative_space


def asset(space, name, *, category="recording", size=12, **options):
    token = space.reserve(size, purpose="unit")
    path = space.root / name
    path.write_bytes(bytes(size))
    return space.commit(token, path, category=category, source="test", **options)


def approval(space, *ids):
    return SpaceCleanup(revision=space.status().revision, asset_ids=list(ids), confirm=True)


def test_old_assets_count_once_and_unowned_files_survive_overage(runtime, space):
    base = runtime.settings.runtime
    before = space.status()
    assert before.quota_bytes == 50 * 1024**3
    unknown = space.root / "interrupted.ts"
    unknown.write_bytes(b"interrupted")
    library = base / "memes/library"
    library.mkdir(parents=True, exist_ok=True)
    image = library / "catalog.png"
    image.write_bytes(b"abc")
    os.link(image, space.root / "duplicate.png")
    outsider = base / "unmanaged"
    outsider.write_bytes(b"do not count")
    measured = CreativeSpace(runtime).status()
    assert measured.used_bytes - before.used_bytes == len(b"interruptedabc")
    assert measured.unclassified_count >= 2
    assert not space.maintain().removed
    assert not space.cleanup(approval(space, *(a.id for a in measured.assets))).removed
    assert image.exists() and unknown.exists() and outsider.exists()
    runtime.store.set("replay_policy", {"quota_gib": 1})
    with (space.root / "too-large").open("wb") as f:
        f.truncate(1024**3)
    assert space.status().over_quota_bytes > 0
    with pytest.raises(SpaceInsufficient):
        space.reserve(1, purpose="new")
    assert unknown.exists()


def test_expiry_preserves_selected_highlights_and_references(space):
    now = time.time()
    kept = asset(space, "hot.mp4", category="highlight", protected=True, expires_at=now - 1)
    waiting = asset(space, "waiting.mp4", expires_at=now - 1)
    expired = asset(space, "old.mp4", expires_at=now - 1)
    pending = asset(space, "pending.mp4", expires_at=now + 86400)
    temporary = asset(space, "scratch.bin", category="temporary")
    for ref in ("extract:hot", "render:recap", "review:owner"):
        space.reference(waiting, ref)
    assert len(next(a for a in space.status().assets if a.id == waiting).references) == 3
    assert space.status().reclaimable_bytes == 24
    result = space.maintain()
    assert result.freed_bytes == 24 and set(result.removed) == {expired, temporary}
    assert space.path(kept).exists() and space.path(waiting).exists()
    for ref in ("extract:hot", "render:recap"):
        space.reference(waiting, ref, active=False)
        assert not space.maintain().removed
    space.expire_at(waiting, now + 86400)
    space.reference(waiting, "review:owner", active=False)
    assert not space.maintain().removed
    space.expire_at(waiting, now - 1)
    assert space.maintain().removed == [waiting]
    assert space.path(pending).exists()


def test_cleanup_scope_confirmation_version_and_protection(space):
    a = asset(space, "primary.mp4", category="highlight", protected=True)
    b = asset(space, "other.mp4", category="highlight")
    assert space.cleanup(approval(space, a)).skipped == [a]
    stale = approval(space, a)
    space.protect(a, False, revision=stale.revision)
    with pytest.raises(SpaceConflict):
        space.cleanup(stale)
    fresh = approval(space, a)
    space.reference(a, "in-use")
    with pytest.raises(SpaceConflict):
        space.cleanup(fresh)
    assert space.cleanup(approval(space, a)).skipped == [a]
    space.reference(a, "in-use", active=False)
    with pytest.raises(ValueError):
        space.cleanup(approval(space, a).model_copy(update={"confirm": False}))
    assert space.cleanup(approval(space, a)).freed_bytes == 12
    assert space.path(b).exists()


def test_commit_boundary_missing_file_and_replacement(space, runtime):
    token = space.reserve(3, purpose="test")
    outside = runtime.settings.runtime / "outside"
    outside.write_bytes(b"abc")
    with pytest.raises(ValueError):
        space.commit(token, outside, category="recording", source="x")
    path = space.root / "linked"
    os.link(outside, path)
    with pytest.raises(ValueError):
        space.commit(token, path, category="recording", source="x")
    path.unlink()
    path.write_bytes(b"abcd")
    with pytest.raises(SpaceInsufficient):
        space.commit(token, path, category="recording", source="x")
    path.write_bytes(b"abc")
    key = space.commit(token, path, category="recording", source="x")
    with pytest.raises(SpaceConflict):
        space.commit(token, path, category="recording", source="x")
    selected = approval(space, key)
    path.write_bytes(b"changed")
    with pytest.raises(SpaceConflict):
        space.cleanup(selected)
    assert space.cleanup(approval(space, key)).skipped == [key]
    path.unlink()
    assert space.status().missing_count >= 1


def test_cache_cannot_spend_database_maintenance_space(space, runtime, monkeypatch):
    from types import SimpleNamespace

    from tuber_studio.core.storage_pressure import maintenance_reserve
    from tuber_studio.infra.media.creative_space import service

    room = maintenance_reserve(runtime.store, space.base)
    assert room > 0
    monkeypatch.setattr(service.shutil, "disk_usage", lambda root: SimpleNamespace(free=room + 512))
    assert space.status().available_bytes == 512
    with pytest.raises(SpaceInsufficient):
        space.reserve(513, purpose="cache")
    other = SimpleNamespace(stat=lambda: SimpleNamespace(st_dev=-1))
    assert maintenance_reserve(runtime.store, other) == 0


def test_concurrent_holds_disk_exhaustion_and_orphan_recovery(space, runtime, monkeypatch):
    from types import SimpleNamespace

    from tuber_studio.infra.media.creative_space import service

    # Leave exactly 2 GiB of budget for two simultaneous 1.5 GiB jobs.
    gib = 1024**3
    monkeypatch.setattr(service.shutil, "disk_usage", lambda root: SimpleNamespace(free=100 * gib))
    earlier = space.reserve(space.status().available_bytes - 2 * gib, purpose="earlier")
    barrier = Barrier(2)

    def compete(_):
        barrier.wait()
        try:
            return space.reserve(3 * gib // 2, purpose="contender")
        except SpaceInsufficient:
            return None

    with ThreadPoolExecutor(max_workers=2) as workers:
        holds = [x for x in workers.map(compete, range(2)) if x]
    assert len(holds) == 1
    assert space.status().available_bytes == gib // 2
    space.release(earlier)
    monkeypatch.setattr(service.shutil, "disk_usage", lambda root: SimpleNamespace(free=3 * gib // 2 + 20))
    with pytest.raises(SpaceInsufficient):
        space.reserve(21, purpose="disk")
    assert CreativeSpace(runtime).status().reserved_bytes == 3 * gib // 2
    runtime.store.execute("UPDATE creative_reservations SET started=0")
    residual = space.root / "incomplete"
    residual.write_bytes(b"still charged")
    before = space.status().used_bytes
    space.recover()
    after = space.status()
    assert not after.reserved_bytes and after.used_bytes == before
    assert residual.exists()


async def test_cache_shares_hold_and_releases_on_failure(runtime, space):
    hold = space.reserve(space.status().available_bytes, purpose="other")
    with pytest.raises(SpaceInsufficient):
        async with runtime.cache.write("speech", 42):
            pytest.fail("write must be denied")
    space.release(hold)
    with pytest.raises(RuntimeError):
        async with runtime.cache.write("speech", 42):
            assert space.status().reserved_bytes == 42
            raise RuntimeError("cancel")
    assert not space.status().reserved_bytes


@pytest.mark.parametrize(
    "phase",
    ["credential_check", "publishing", "publish_uncertain", "scheduled", "rendering", "preparing", "playback"],
)
def test_active_project_blocks_stale_and_fresh_owner_cleanup(space, runtime, phase):
    job = "rem_approval"
    path = runtime.settings.runtime / "video_renders" / job / "output.mp4"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"approved")
    runtime.store.execute(
        "INSERT INTO remotion_video_jobs(id,status,plan_json,created_at,updated_at) VALUES(?,?,?,?,?)",
        (job, "ready_for_review", "{}", 1.0, 1.0),
    )
    selected = next(a for a in space.status().assets if a.source == job)
    assert selected.can_delete and not selected.reclaimable
    pending = approval(space, selected.id)
    if phase == "credential_check":
        runtime.remotion_skill.active_publication_ids.add(job)
    elif phase == "preparing":
        runtime.remotion_skill.active_job_ids.add(job)
    elif phase == "playback":
        runtime.cache.touch(path, seconds=60)
    else:
        runtime.store.execute("UPDATE remotion_video_jobs SET status=? WHERE id=?", (phase, job))
    with pytest.raises(SpaceConflict):
        space.cleanup(pending)
    assert space.cleanup(approval(space, selected.id)).skipped == [selected.id]
    assert path.read_bytes() == b"approved"


@pytest.mark.parametrize("change", ["missing", "changed"])
def test_mismatch_freezes_automatic_deletion_but_owner_can_review_scoped_cleanup(space, runtime, change):
    keep = asset(space, "damaged.mp4", category="highlight", protected=True)
    temporary = asset(space, "scratch.bin", category="temporary")
    expired = asset(space, "expired.mp4", expires_at=time.time() - 10)
    stale = approval(space, expired)
    path = space.path(keep)
    if change == "missing":
        path.unlink()
    else:
        path.write_bytes(b"replacement")
    assert not space.status().reclaimable_bytes
    assert not space.maintain().removed
    assert space.path(temporary).is_file() and space.path(expired).is_file()
    wav = runtime.settings.audio / ("7" * 64 + ".wav")
    wav.parent.mkdir(parents=True, exist_ok=True)
    wav.write_bytes(b"cache")
    with pytest.raises(ValueError, match="暂停自动清理"):
        runtime.cache.enforce("speech", policy={"speech_limit_mib": 0})
    assert wav.exists()
    with pytest.raises(SpaceConflict):
        space.cleanup(stale)
    assert space.cleanup(approval(space, expired)).removed == [expired]
    assert space.path(temporary).exists()
