"""Freeze an actual cut, compare one change and learn only an explicit preference."""

import copy
import math
import secrets
import time
from uuid import uuid4

from ....core.models import content_hash
from ..remotion_review import cut_version, file_digest
from .models import ExperimentView


def _changes(left, right):
    if type(left) is not type(right) and not (type(left) in {int, float} and type(right) in {int, float}):
        return 1
    if isinstance(left, dict):
        return sum(_changes(left.get(k), right.get(k)) for k in set(left) | set(right))
    if isinstance(left, list):
        return abs(len(left) - len(right)) + sum(_changes(a, b) for a, b in zip(left, right))
    return int(left != right)


def _fixed_inputs(job):
    """Compare the original inputs, excluding the mixed track and intentionally re-cut output."""
    manifest = job.get("manifest") or {}
    assets = (job.get("qc_report") or {}).get("asset_versions") or {}
    voices = tuple(
        (cue["line_id"], assets.get(cue["audio_file"]))
        for cue in manifest.get("cues", [])
        if cue.get("audio_file") and cue.get("line_id")
    )
    uploads = {k: v for k, v in assets.items() if k.startswith("uploads/")}
    speed = manifest.get("narration_speed", 1.0) if manifest.get("voice_key") else None
    return manifest.get("template_versions"), manifest.get("voice_key"), speed, voices, uploads


class Experiments:
    def _playable(self, job, *, verify=False):
        if not job or not (job.get("qc_report") or {}).get("passed"):
            return False
        try:
            self.assert_sources(job)
            self.skill.verify_original_media(job["plan"])
            path, _ = self.skill.resolve_job_media(job["id"], "video")
            return path.is_file() and (not verify or file_digest(path) == job["content_hash"])
        except (ValueError, OSError):
            return False

    def factors(self, job):
        result = {}
        if not self._playable(job):
            return result
        registry = self.registry("video_experiment")
        for plugin in registry.enabled_plugins():
            answer = registry.run_isolated(
                plugin.meta.id, plugin.factors, copy.deepcopy(job["plan"]), timeout_seconds=None
            )
            if answer.ok:
                for spec in answer.result:
                    result.setdefault(spec.id, (spec, plugin))
        return result

    def start_trial(self, job_id, body):
        job = self.owned(job_id)
        if job["content_hash"] != body.expected_content_hash or not self._playable(job, verify=True):
            raise ValueError("请刷新并选择通过质检的当前成片")
        if not body.hypothesis.strip():
            raise ValueError("请写明这次对照想验证什么")
        factor = self.factors(job).get(body.factor)
        if not factor:
            raise ValueError("这个版本不支持所选实验因素")
        spec, plugin = factor
        if not spec.min <= body.value <= spec.max or math.isclose(body.value, spec.value):
            raise ValueError("请在可用范围内选择不同的值")
        existing = self.store.one(
            "SELECT * FROM video_experiments WHERE base_job_id=? AND base_version=? "
            "AND factor=? AND trial=? AND choice='pending' ORDER BY created_at DESC LIMIT 1",
            (job_id, cut_version(job), body.factor, body.value),
        )
        if existing:
            variant = self.skill.get_job(existing["variant_job_id"])
            if (
                variant
                and content_hash(variant["plan"]) == existing["variant_plan"]
                and (not existing["variant_version"] or existing["variant_version"] == cut_version(variant))
            ):
                return variant
        answer = self.registry("video_experiment").run_isolated(
            plugin.meta.id,
            plugin.revise,
            copy.deepcopy(job["plan"]),
            body.factor,
            body.value,
            timeout_seconds=None,
        )
        if not answer.ok or _changes(job["plan"], answer.result) != 1:
            raise ValueError("实验必须只改一个因素，原始版本已保留")
        result = self.skill.fork_plan(job, answer.result)
        variant = self.owned(result["job_id"])
        if _changes(job["plan"], variant["plan"]) != 1:
            raise ValueError("分镜发生额外改动，已保留独立草稿但不能盲评")
        with self.store._lock, self.store.db:
            self.store.db.execute(
                "INSERT INTO video_experiments VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    uuid4().hex,
                    job_id,
                    variant["id"],
                    plugin.meta.id,
                    spec.id,
                    spec.label,
                    spec.value,
                    body.value,
                    body.hypothesis.strip(),
                    secrets.randbelow(2),
                    cut_version(job),
                    "",
                    content_hash(job["plan"]),
                    content_hash(variant["plan"]),
                    "pending",
                    "",
                    "",
                    time.time(),
                    None,
                ),
            )
            self.store.db.execute(
                "INSERT INTO video_lineage SELECT ?,topic_id,account_id,character_id,character_version "
                "FROM video_lineage WHERE job_id=?",
                (variant["id"], job_id),
            )
        return variant

    def _pair(self, row, *, verify=False):
        base = self.skill.get_job(row["base_job_id"])
        trial = self.skill.get_job(row["variant_job_id"])
        if not all(j and self.matches(j) and self._playable(j, verify=verify) for j in (base, trial)):
            return None
        if (
            _fixed_inputs(base) != _fixed_inputs(trial)
            or cut_version(base) != row["base_version"]
            or content_hash(base["plan"]) != row["base_plan"]
            or content_hash(trial["plan"]) != row["variant_plan"]
            or (row["variant_version"] and cut_version(trial) != row["variant_version"])
        ):
            return None
        return (base, trial) if row["base_first"] else (trial, base)

    def trials(self, job):
        rows = self.store.all(
            "SELECT * FROM video_experiments WHERE base_job_id=? OR variant_job_id=? "
            "ORDER BY created_at DESC",
            (job["id"], job["id"]),
        )
        views = []
        for row in rows:
            pair = self._pair(row)
            if pair and not row["variant_version"]:
                self.store.execute(
                    "UPDATE video_experiments SET variant_version=? WHERE id=? AND variant_version=''",
                    (cut_version(self.skill.get_job(row["variant_job_id"])), row["id"]),
                )
            url = f"/api/v1/operations/videos/{job['id']}/experiments/{row['id']}/play/"
            views.append(
                ExperimentView(
                    id=row["id"],
                    base_job_id=row["base_job_id"],
                    variant_job_id=row["variant_job_id"],
                    factor=row["label"],
                    hypothesis=row["hypothesis"],
                    note=row["note"],
                    choice=row["choice"],
                    a_url=url + "a" if pair else "",
                    b_url=url + "b" if pair else "",
                    created_at=row["created_at"],
                    can_vote=bool(pair and row["choice"] == "pending"),
                    winner_job_id=row["winner_job_id"],
                )
            )
        return views

    def comparison(self, job_id, key):
        self.owned(job_id)
        row = self.store.one(
            "SELECT * FROM video_experiments WHERE id=? AND (base_job_id=? OR variant_job_id=?)",
            (key, job_id, job_id),
        )
        if not row or not row["variant_version"] or not (pair := self._pair(row, verify=True)):
            raise ValueError("请先生成两个通过质检的版本并刷新，改稿后需重新对照")
        return row, pair

    def vote(self, job_id, key, body):
        row, pair = self.comparison(job_id, key)
        if not body.note.strip():
            raise ValueError("请记录实际复看意见")
        winner = {"a": pair[0]["id"], "b": pair[1]["id"], "neither": ""}[body.choice]
        with self.store._lock, self.store.db:
            updated = self.store.db.execute(
                "UPDATE video_experiments SET choice=?,note=?,winner_job_id=?,voted_at=? "
                "WHERE id=? AND choice='pending'",
                (body.choice, body.note.strip(), winner, time.time(), row["id"]),
            )
            if not updated.rowcount:
                raise ValueError("本次对照已有结论，请刷新")
        return self.state(job_id)

    def preferences(self, defaults):
        registry = self.registry("video_experiment")
        notes = []
        seen = set()
        for row in self.store.all(
            "SELECT e.* FROM video_experiments e JOIN remotion_video_jobs j ON j.id=e.base_job_id "
            "WHERE j.account_id=? AND j.character_id=? AND j.character_version=? AND e.choice<>'pending' "
            "ORDER BY e.voted_at DESC",
            self.scope().key(),
        ):
            if row["factor"] in seen:
                continue
            seen.add(row["factor"])
            if (
                not row["winner_job_id"]
                or not registry.get(row["provider"])
                or not registry.is_enabled(row["provider"])
            ):
                continue
            plugin = registry.get(row["provider"])
            value = row["trial"] if row["variant_job_id"] == row["winner_job_id"] else row["original"]
            draft = defaults.copy()
            applied = registry.run_isolated(
                row["provider"], plugin.apply, draft, row["factor"], value, timeout_seconds=None
            )
            if applied.ok and draft != defaults:
                defaults.update(draft)
                notes.append(f"{row['label']}采用盲评所选值 {value:g}，仅用于后续自主策划。")
        return notes
