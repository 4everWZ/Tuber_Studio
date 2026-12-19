"""Bind the exact public inputs to a project independently of mutable script metadata."""

from __future__ import annotations

import base64
import hashlib
import json
from pathlib import Path

from ...core.models import content_hash
from ...persona.home.ledger import HomeConflict
from ...persona.home.models import HomeTarget
from ...persona.memory.observations import ObservationLedger
from ...persona.memory.projection import validate_memory_projection
from . import remotion_assets as assets
from .remotion_review import file_digest


def check_observations(store, sources, *, character_id, account_id=None):
    for src in sources:
        if src.kind != "observation" and not src.source_id.startswith("obs:"):
            continue
        item = ObservationLedger.lookup(store, src.source_id)
        if (not item or item["scope"] != "public" or item["archived"] or item["fictional"]
                or item["kind"] == "fictional_story"
                or item["character_id"] not in ("", character_id)
                or account_id is not None and item["account_id"] not in ("", account_id)):
            raise ValueError("观察来源不可用或未获准公开，请重新选择素材")


def memory_ids(sources):
    return {src.source_id.removeprefix("memory:") for src in sources if src.kind == "public_memory"}


def memory_audit(projection, identities):
    if not identities:
        return {}
    saved = projection.audit.get("public_saved", {})
    stamps = saved.get("items", {})
    if identities - stamps.keys():
        raise ValueError("公开视频引用了未获授权的记忆，请重新选题")
    return projection.audit | {"public_saved": saved | {"items": {k: stamps[k] for k in identities}}}


def visual_bindings(public_dir, catalog, props, *, managed):
    entries = {item["id"]: item for item in catalog}
    staged = props["memeAssets"]
    for scene in props["scenes"]:
        selected = (scene.get("visual_props") or {}).get("meme_asset_id")
        if selected and selected not in staged:
            raise ValueError("分镜表情素材已失效，请重新选取")
    bindings, frames = {}, {}
    for group in ("memeAssets", "avatarAssets"):
        for key, asset in props[group].items():
            name = asset["file"]
            digest = file_digest(public_dir / name)
            info = entries.get(key) if group == "memeAssets" else None
            if group == "memeAssets" and (not info or info["sha256"] != digest):
                raise ValueError("工程生成期间图库表情已变化，请重新生成")
            bindings[name] = {"sha256": digest, "asset_id": (info or {}).get("asset_id")}
            for frame in asset.get("frames") or ():
                frames[frame] = file_digest(public_dir / frame)
    return {"managed": managed, "files": bindings, "frames_digest": content_hash(frames)}


def check_visual_bindings(catalog, character_id, bindings):
    if not bindings["files"]:
        return
    if bindings.get("managed") and not catalog:
        raise ValueError("图库授权服务不可用，无法复核视频素材")
    if not catalog:
        return
    blocked, digests = catalog.blocked_bundled_memes()
    for name, info in bindings["files"].items():
        digest = info["sha256"]
        if asset_id := info["asset_id"]:
            try:
                asset = catalog.resolve(asset_id, character_id)
            except (ValueError, OSError) as exc:
                raise ValueError("成片图库表情已停用、撤回或不可用，请重新选择素材") from exc
            if asset["usage_scope"] != "all_channels" or asset["sha256"] != digest:
                raise ValueError("成片图库表情用途或版本已变化，请重新选择素材")
        elif Path(name).name in blocked or Path(name).stem in blocked or digest in digests:
            raise ValueError("成片内置表情已停用、撤回或仅限互动，请重新生成")


class VideoSourceMixin:
    def scene_targets(self):
        selections = []
        current = self._current_character()
        for job in self.list_jobs(status="script_planned", limit=50):
            if (job["account_id"] != self._account_id() or job["character_id"] != current["id"]
                    or job["character_version"] != current["version"] or job["publish_mode"] != "preview_review"
                    or job["receipt"] or job["project_hash"] or job["planner_source"] == "operations_recap"):
                continue
            selections.append(HomeTarget(
                id=job["id"], title=job["title"][:64], revision=content_hash([job["updated_at"], job["content_hash"]]),
            ))
        return selections

    def add_scene(self, target, version, png, filename):
        if target not in self.scene_targets():
            raise HomeConflict("视频任务已变化，请重新选择")
        job = self._require_editable_job(target.id, "添加公开取景")
        self.verify_topic_source(job)
        self.runtime.home.require_version(job["character_id"], "video", version)
        if any(entry["filename"] == filename for entry in self.list_job_uploads(job)):
            raise HomeConflict("该版本画面已在素材区，请直接选用")
        # Bind first: an interrupted write must never leave an unguarded upload.
        digest = hashlib.sha256(png).hexdigest()
        self.store.execute(
            "INSERT INTO remotion_scene_sources VALUES(?,?,?,?)", (job["id"], filename, version, digest),
        )
        try:
            self.upload_job_image(
                job["id"], filename=filename, image_base64=base64.b64encode(png).decode(), mime_type="image/png",
            )
        except Exception:
            if not any(entry["filename"] == filename for entry in self.list_job_uploads(job["id"])):
                self.store.execute("DELETE FROM remotion_scene_sources WHERE job_id=? AND filename=?",
                                   (job["id"], filename))
            raise
        self.verify_scene_sources(self.get_job(target.id))

    def verify_scene_sources(self, job):
        bindings = self.store.all("SELECT * FROM remotion_scene_sources WHERE job_id=?", (job["id"],))
        if not bindings:
            return
        self._check_identity(job["account_id"], job["character_id"], job["character_version"])
        project = assets.resolve_controlled_job_dir(self.renders_root, job)
        for binding in bindings:
            self.runtime.home.require_version(job["character_id"], "video", binding["version"])
            path, _ = assets.resolve_job_upload_file(project, binding["filename"])
            if file_digest(path) != binding["digest"]:
                raise HomeConflict("家园素材与获准画面不一致，请重新取景")

    def _check_identity(self, account_id, character_id, version):
        char = self._current_character()
        if char.get("id") != character_id or int(char.get("version") or 1) != version:
            raise ValueError("当前角色与视频任务绑定版本不一致")
        if account_id and account_id != self._account_id():
            raise ValueError("当前登录账号与视频任务绑定账号不一致")

    def _check_memory(self, job_id, plan):
        check_observations(self.store, plan.sources, character_id=self._current_character()["id"],
                           account_id=self._account_id())
        row = self.store.one("SELECT audit FROM remotion_source_audits WHERE job_id=?", (job_id,))
        audit = json.loads(row["audit"]) if row else {}
        if memory_ids(plan.sources) - audit.get("public_saved", {}).get("items", {}).keys():
            raise ValueError("脚本缺少公开记忆授权记录，请重新策划")
        validate_memory_projection(self.runtime, audit)

    def verify_topic_source(self, job):
        if not job:
            return
        self._check_identity(job["account_id"], job["character_id"], job["character_version"])
        self.verify_scene_sources(job)
        if evolution := getattr(self.runtime, "video_evolution", None):
            evolution.assert_sources(job)
        plan = self._validate_plan(job["plan"])
        self._check_memory(job["id"], plan)
        return plan

    def verify_project_sources(self, job):
        plan = self.verify_topic_source(job)
        manifest = job.get("manifest") or {}
        if manifest.get("sources") and manifest["sources"] != job["plan"]["sources"]:
            self._validate_plan(job["plan"] | {"sources": manifest["sources"]})
        visuals = manifest.get("visual_bindings")
        if visuals is None:
            versions = (job.get("qc_report") or {}).get("asset_versions", {})
            if any(s.visual_props.meme_asset_id for s in plan.scenes) or any(
                name.startswith(("memes/", "avatar/")) for name in versions
            ):
                raise ValueError("旧工程缺少图库授权记录，请重新生成工程")
        else:
            check_visual_bindings(self._meme_catalog(), job["character_id"], visuals)
        originals = self._bind_originals(plan)
        saved = {
            scene["scene_id"]: {k: v for k, v in scene["original"].items() if k not in {"video_file", "stamp"}}
            for scene in manifest.get("scenes", []) if scene.get("original")
        }
        if content_hash(originals) != content_hash(saved):
            raise ValueError("原声高光与工程素材或时段不一致，请重新生成")
        return plan
