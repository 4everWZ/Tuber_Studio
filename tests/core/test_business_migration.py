import importlib.util
import json
import os
import shutil
import sqlite3
import subprocess
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest

from tuber_studio.core.authority import (
    BusinessAuthorityError,
    acquire_business_writer,
    assert_business_writer,
)

SPEC = importlib.util.spec_from_file_location(
    "business_migration", Path(__file__).resolve().parents[2] / "tools/deployment/migrate_business.py"
)
migration = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(migration)


def source_fixture(path):
    path.mkdir()
    for name, data in {
        "admin-token": b"private-session-key",
        "overlay-token": b"private-overlay-key",
        "bilibili-credentials.json": b'{"sessdata":"private-cookie"}',
        "studio.json": b'{"preserve":"operator"}',
        "browsing/source.json": b'{"quoted":"original context"}',
        "online_music/song.flac": b"fLaC-keep-original",
        "memes/upload.png": b"meme-asset",
        "models/main.gguf": b"model-do-not-copy",
        "tts/genie/voice/model.bin": b"voice-do-not-copy",
        "tts/ref/reference.wav": b"small-reference-digest-source",
        "engines/llama-server": b"engine-do-not-copy",
        "tmp/old-vlm-evaluation/raw.json": b"experiment-do-not-copy",
        "evaluations/old-run/report.json": b"archived-evaluation-do-not-copy",
        "backups/old/studio.sqlite3": b"old-backup-do-not-copy",
        "deployments/old/src/app.py": b"old-source-do-not-copy",
        "releases/app/program/archive.json": b"old-release-do-not-copy",
        "desktop/rehearsal/business/admin-token": b"retired-demo-token",
        "training_data/archive.jsonl": b"historical-corpus-do-not-copy",
        "inference-llm2b.log": b"inference-log-do-not-copy",
        "resource-minicpm-measurement.wav": b"old-test-audio-do-not-copy",
        "singing/output/temporary.wav": b"business-temporary-audio-keep",
    }.items():
        file = path / name
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(data)
    with sqlite3.connect(path / "studio.sqlite3") as connection:
        connection.executescript(
            "CREATE TABLE users(id INTEGER PRIMARY KEY, platform_uid TEXT);"
            "CREATE TABLE relations(user_id INTEGER, affinity INTEGER);"
            "CREATE TABLE comments(id INTEGER PRIMARY KEY, content TEXT);"
            "CREATE TABLE browsing_materials(id TEXT PRIMARY KEY,path TEXT);"
            "CREATE TABLE admin_sessions(id TEXT, token_hash TEXT);"
            "CREATE TABLE pending_actions(id TEXT,status TEXT);"
        )
        connection.execute("INSERT INTO users VALUES(1,'uid-123')")
        connection.execute("INSERT INTO relations VALUES(1,79)")
        connection.execute("INSERT INTO comments VALUES(1,?)", (str(path / "browsing/source.json"),))
        connection.execute(
            "INSERT INTO browsing_materials VALUES('source',?)", (str(path / "browsing/source.json"),)
        )
        connection.execute("INSERT INTO admin_sessions VALUES('session','hash')")
        connection.execute("INSERT INTO pending_actions VALUES('action','unknown')")
    return path


def test_snapshot_restore_keeps_business_identity_credentials_cache_and_unknown_actions(tmp_path):
    source = source_fixture(tmp_path / "source")
    bundle, target = tmp_path / "backup", tmp_path / "restored"
    snapshot = migration.snapshot(source, bundle)
    assert snapshot["database"]["tables"]["users"] == 1
    assert "private-cookie" not in json.dumps(snapshot)
    assert migration.verify(bundle)["verified"]
    result = migration.restore(bundle, target)
    assert result["state"] == "staged"
    assert not (target / "models").exists()
    assert not (target / "tts/genie").exists()
    assert (target / "tts/ref/reference.wav").read_bytes() == b"small-reference-digest-source"
    assert not (target / "engines").exists()
    for name in (
        "tmp",
        "evaluations",
        "backups",
        "deployments",
        "releases",
        "desktop",
        "training_data",
        "inference-llm2b.log",
        "resource-minicpm-measurement.wav",
    ):
        assert not (target / name).exists()
        assert (source / name).exists()
    assert (target / "singing/output/temporary.wav").read_bytes() == b"business-temporary-audio-keep"
    for name in (
        "admin-token",
        "overlay-token",
        "studio.json",
        "bilibili-credentials.json",
        "online_music/song.flac",
    ):
        assert (target / name).read_bytes() == (source / name).read_bytes()
    with sqlite3.connect(target / "studio.sqlite3") as connection:
        assert connection.execute("SELECT affinity FROM relations").fetchone() == (79,)
        assert connection.execute("SELECT status FROM pending_actions").fetchone() == ("unknown",)
        assert connection.execute("SELECT path FROM browsing_materials").fetchone() == (
            str(target / "browsing/source.json"),
        )
        # A path written in an actual comment is original user data, not a storage reference.
        assert connection.execute("SELECT content FROM comments").fetchone() == (
            str(source / "browsing/source.json"),
        )
    with pytest.raises(BusinessAuthorityError):
        assert_business_writer(target)
    assert not (source / "business-authority.json").exists()
    assert (source / "models/main.gguf").is_file()


def test_omni_profile_switch_is_confined_to_staged_business_data(tmp_path, monkeypatch):
    from deploy.omni.core_entrypoint import stage_omni
    from tuber_studio.core.config import Settings

    monkeypatch.setenv("TUBER_RUNTIME", str(tmp_path))
    monkeypatch.setenv("OMNI_GATEWAY_URL", "https://studio.example/proxy")
    monkeypatch.delenv("TUBER_CONFIG", raising=False)
    settings = Settings(runtime=tmp_path)
    legacy = {k: v for k, v in settings.data.items() if k not in {"voice_id", "omni"}}
    legacy.update(llm={"kind": "llama_cpp"}, tts={"kind": "gpt_sovits", "voice_id": "yaoyao_sovits_v2"},
                  inference_broker={"enabled": True}, work_mode_profiles={"live": {}}, operator_extension="keep")
    settings.path.write_text(json.dumps(legacy), encoding="utf-8")
    keys = {"tts": {"key": "old-test-key", "base_url": "https://old.test/tts"}}
    settings.credentials_path.write_text(json.dumps(keys), encoding="utf-8")
    with pytest.raises(RuntimeError, match="existing staged"):
        stage_omni()
    assert json.loads(settings.path.read_text()) == legacy
    assert json.loads(settings.credentials_path.read_text()) == keys
    migration.set_business_authority(tmp_path, "staged", migration_id="stage-profile")
    stage_omni()
    restored = Settings(runtime=tmp_path)
    assert restored.data["omni"]["base_url"] == "https://studio.example/proxy/v1"
    assert restored.data["voice_id"] == "yaoyao_reference" and restored.data["operator_extension"] == "keep"
    assert restored.responses_config["base_url"] == "https://studio.example/proxy/llm/v1"
    assert not restored.provider_keys and json.loads(restored.credentials_path.read_text()) == {}
    assert not {"tts", "llm", "work_mode_profiles", "inference_broker"}.intersection(json.loads(settings.path.read_text()))
    with pytest.raises(BusinessAuthorityError):
        assert_business_writer(tmp_path)


def test_sqlite_backup_includes_committed_wal_rows(tmp_path):
    source = source_fixture(tmp_path / "source")
    connection = sqlite3.connect(source / "studio.sqlite3")
    try:
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("PRAGMA wal_autocheckpoint=0")
        connection.execute("INSERT INTO users VALUES(2,'recent-wal-row')")
        connection.commit()
        migration.snapshot(source, tmp_path / "backup")
        data = tmp_path / "backup/data"
        expected = {
            item["path"] for item in json.loads((tmp_path / "backup/manifest.json").read_text())["files"]
        }
        assert {p.relative_to(data).as_posix() for p in data.rglob("*") if p.is_file()} == expected
        assert not (data / "studio.sqlite3-wal").exists()
        assert not (data / "studio.sqlite3-shm").exists()
        assert migration.verify(tmp_path / "backup")["database"]["tables"]["users"] == 2
        assert {p.relative_to(data).as_posix() for p in data.rglob("*") if p.is_file()} == expected
        assert not (data / "studio.sqlite3-wal").exists()
        assert not (data / "studio.sqlite3-shm").exists()
        with sqlite3.connect(tmp_path / "backup/data/studio.sqlite3") as copy:
            assert copy.execute("SELECT platform_uid FROM users WHERE id=2").fetchone() == ("recent-wal-row",)
    finally:
        connection.close()


def test_snapshot_refuses_running_service_and_existing_destinations(tmp_path):
    source = source_fixture(tmp_path / "source")
    with acquire_business_writer(source):
        with pytest.raises(BusinessAuthorityError, match="running writer"):
            migration.snapshot(source, tmp_path / "backup")
    with pytest.raises(ValueError, match="must not overlap"):
        migration.snapshot(source, source / "backup")
    migration.snapshot(source, tmp_path / "backup")
    with pytest.raises(ValueError, match="never overwritten"):
        migration.snapshot(source, tmp_path / "backup")
    with pytest.raises(ValueError, match="never overwritten"):
        migration.restore(tmp_path / "backup", source)


def test_corrupted_or_extra_snapshot_file_cannot_be_restored(tmp_path):
    source = source_fixture(tmp_path / "source")
    bundle = tmp_path / "backup"
    migration.snapshot(source, bundle)
    (bundle / "data/admin-token").write_bytes(b"changed-key")
    with pytest.raises(ValueError, match="integrity mismatch"):
        migration.restore(bundle, tmp_path / "target")
    assert not (tmp_path / "target").exists()


def test_cross_platform_rebinding_is_scoped_to_runtime_root_and_known_columns(tmp_path):
    source = source_fixture(tmp_path / "source")
    db = source / "studio.sqlite3"
    with sqlite3.connect(db) as connection:
        connection.execute("UPDATE browsing_materials SET path='/old/runtime/browsing/source.json'")
    changed = migration.rebind_runtime_paths(db, "/old/runtime", source)
    assert len(changed) == 1
    with sqlite3.connect(db) as connection:
        assert connection.execute("SELECT path FROM browsing_materials").fetchone() == (
            str(source / "browsing/source.json"),
        )
        assert connection.execute("SELECT content FROM comments").fetchone() == (
            str(source / "browsing/source.json"),
        )


def test_remotion_project_manifest_cover_and_render_reopen_without_mutating_sources(tmp_path):
    from tuber_studio.agent.skills.remotion_video import RemotionVideoSkill
    from tuber_studio.core.store import Store

    source, bundle, target = tmp_path / "studio", tmp_path / "backup", tmp_path / "copy"
    project = source / "video_renders" / "demo"
    (project / "public").mkdir(parents=True)
    files = {
        "audio_file": "public/narration.wav",
        "srt_file": "subtitles.srt",
        "vtt_file": "subtitles.vtt",
        "avatar_cues_file": "avatar_cues.json",
        "props_file": "props.json",
    }
    for name in (*files.values(), "output.mp4", "cover.png"):
        (project / name).write_bytes(name.encode())
    manifest = {key: str(project / name) for key, name in files.items()}
    manifest["sources"] = [{"quote": str(project / "props.json")}]
    original = json.dumps(manifest)
    (project / "manifest.json").write_text(original, encoding="utf-8")
    with closing(Store(source / migration.DATABASE, [])) as store:
        RemotionVideoSkill(SimpleNamespace(), store, renders_root=source)
        store.execute(
            "INSERT INTO remotion_video_jobs(id,status,plan_json,manifest_json,project_dir,cover_path,"
            "output_path,created_at,updated_at) VALUES('demo','ready_for_review','{}',?,?,?,?,1,2)",
            (original, str(project), str(project / "cover.png"), str(project / "output.mp4")),
        )
    migration.snapshot(source, bundle)
    result = migration.restore(bundle, target)
    assert {change["column"] for change in result["path_rebindings"]} == {
        "project_dir", "manifest_json", "output_path", "cover_path"
    }
    assert (project / "manifest.json").read_text(encoding="utf-8") == original
    assert migration.verify(bundle)["verified"]
    with closing(Store(target / migration.DATABASE, [])) as store:
        skill = RemotionVideoSkill(SimpleNamespace(), store, renders_root=target)
        job = skill.get_job("demo")
        assert job["updated_at"] == 2
        assert skill.resolve_job_media("demo", "video")[0].read_bytes() == b"output.mp4"
        assert skill.resolve_job_media("demo", "cover")[0].read_bytes() == b"cover.png"
        saved = json.loads(skill.resolve_job_media("demo", "manifest")[0].read_text(encoding="utf-8"))
        assert saved == job["manifest"]
        assert saved["sources"] == manifest["sources"]
        for key, name in files.items():
            assert Path(saved[key]) == target / "video_renders" / "demo" / name
            assert Path(saved[key]).read_bytes() == name.encode()


@pytest.mark.skipif(not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="需要 FFmpeg")
async def test_restored_highlight_retains_timeline_and_reopens_without_expired_recording(tmp_path, runtime):
    from tuber_studio.core.store import Store
    from tuber_studio.infra.media.creative_space import CreativeSpace
    from tuber_studio.infra.media.replay_codec import ReplayCodec
    from tuber_studio.live.replay.archive import initialize
    from tuber_studio.live.replay.models import ClipCreate
    from tuber_studio.live.replay.service import ReplayService

    source, bundle, target = tmp_path / "studio", tmp_path / "backup", tmp_path / "copy"
    source.mkdir()
    events = [{"kind": "emotion", "text": "surprise", "at_ms": 402, "parent_at_ms": 10402, "source_at_ms": 60402}]
    with closing(Store(source / migration.DATABASE, [])) as store:
        space = CreativeSpace(SimpleNamespace(settings=SimpleNamespace(runtime=source), store=store))
        initialize(store)
        clip = space.root / "highlights" / "scene.mp4"
        clip.parent.mkdir()
        token = space.reserve(1_000_000, purpose="高光")
        subprocess.run([
            "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=red:s=160x90:r=25:d=2",
            "-f", "lavfi", "-i", "sine=frequency=500:duration=2", "-c:v", "libx264", "-c:a", "aac", str(clip)
        ], check=True)
        asset = space.commit(token, clip, category="highlight", source="show", protected=True)
        space.reference(asset, "project:demo")
        store.execute("INSERT INTO replay_segments VALUES('s','show',1,0,16000,'expired','ready','')")
        store.execute("INSERT INTO replay_clips VALUES('h','show','candidate',?,'title',10000,12000,2000,?,0)",
                      (asset, json.dumps(events)))
    manifest = migration.snapshot(source, bundle)
    assert manifest["creations"] == {
        "assets": 1, "clips": 1, "segments": 0, "retired": 1
    }
    # A transfer may change destination mtimes without mutating bytes.
    os.utime(bundle / "data" / clip.relative_to(source), (10, 10))
    assert migration.restore(bundle, target)["creations"]["clips"] == 1
    migration.set_business_authority(source, "retired", migration_id=manifest["migration_id"])
    migration.set_business_authority(target, "active", migration_id=manifest["migration_id"])
    with closing(Store(target / migration.DATABASE, [])) as store:
        space = CreativeSpace(SimpleNamespace(settings=SimpleNamespace(runtime=target), store=store))
        path = space.path(asset)
        assert path == target / clip.relative_to(source)
        assert path.stat().st_mtime_ns == clip.stat().st_mtime_ns
        assert (await ReplayCodec().probe(path)).duration_ms == 2000
        assert store.one("SELECT protected FROM creative_assets")["protected"] == 1
        assert store.one("SELECT reference FROM creative_references")["reference"] == "project:demo"
        assert json.loads(store.one("SELECT events FROM replay_clips")["events"]) == events
        service = ReplayService(SimpleNamespace(
            store=store, creative_space=space, plugins=runtime.plugins, live=runtime.live,
        ))
        status = await service.save_clip(ClipCreate(
            recording_id="h", title="迁移后复剪", start_ms=150, end_ms=1800,
        ))
        recut = status.clips[0]
        assert recut.events[0].at_ms == 252 and recut.events[0].source_at_ms == 60402
        assert abs((await ReplayCodec().probe(service.media(recut.asset_id))).duration_ms - 1650) < 100
        assert store.one("SELECT reference FROM creative_references")["reference"] == "project:demo"
    assert migration.snapshot(target, tmp_path / "next")["creations"]["clips"] == 2


@pytest.mark.parametrize("problem", ["outside", "size", "mtime", "invalid_time"])
def test_snapshot_refuses_invalid_registered_creations(tmp_path, problem):
    source = source_fixture(tmp_path / "source")
    asset = source / "creative_space" / "asset.mp4"
    asset.parent.mkdir()
    asset.write_bytes(b"fixture")
    name = "../gone" if problem == "outside" else asset.relative_to(source).as_posix()
    with sqlite3.connect(source / migration.DATABASE) as db:
        db.execute("CREATE TABLE creative_assets(id TEXT,path TEXT,category TEXT,size INTEGER,mtime INTEGER)")
        db.execute("INSERT INTO creative_assets VALUES('a',?,'highlight',?,?)", (
            name, asset.stat().st_size + int(problem == "size"), asset.stat().st_mtime_ns + int(problem == "mtime")
        ))
        if problem == "invalid_time":
            db.execute("CREATE TABLE replay_clips(asset_id TEXT,start_ms INT,end_ms INT,duration_ms INT,events TEXT)")
            db.execute("INSERT INTO replay_clips VALUES('a',0,200,200,?)", (json.dumps([{"at_ms": 800}]),))
    with pytest.raises(ValueError, match="Registered creation|Invalid highlight"):
        migration.snapshot(source, tmp_path / "bundle")
    assert not (tmp_path / "bundle" / "manifest.json").exists()
    assert asset.read_bytes() == b"fixture"


@pytest.mark.parametrize("bad_path", ["../outside", ".", "C:/outside", "models/main.gguf"])
def test_manifest_cannot_restore_outside_business_boundary(tmp_path, bad_path):
    source = source_fixture(tmp_path / "source")
    bundle = tmp_path / "backup"
    migration.snapshot(source, bundle)
    manifest = json.loads((bundle / "manifest.json").read_text(encoding="utf-8"))
    manifest["files"][0]["path"] = bad_path
    (bundle / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(ValueError, match="Invalid or duplicate"):
        migration.restore(bundle, tmp_path / "target")
    assert not (tmp_path / "target").exists()


def test_environment_cache_links_are_excluded_without_following_or_weakening_business_paths(tmp_path):
    source = source_fixture(tmp_path / "source")
    external = tmp_path / "environment-cache-target"
    external.mkdir()
    (external / "environment-cache.bin").write_bytes(b"not-business")
    for root in ("uv-cache", ".nv"):
        directory = source / root
        directory.mkdir()
        try:
            (directory / "external-cache").symlink_to(external, target_is_directory=True)
        except OSError:
            pytest.skip("Directory symlinks unavailable")
    inventory = migration.inventory(source)
    assert inventory["top_levels"]["uv-cache"]["categories"]["inference_assets"]["files"] == 1
    bundle = tmp_path / "backup"
    migration.snapshot(source, bundle)
    assert not (bundle / "data/uv-cache").exists()
    assert not (bundle / "data/.nv").exists()
    (source / "browsing/external-cache").symlink_to(external, target_is_directory=True)
    with pytest.raises(ValueError, match="business symbolic links"):
        migration.snapshot(source, tmp_path / "forbidden-backup")
