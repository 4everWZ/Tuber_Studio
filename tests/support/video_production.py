"""Offline planner and synthetic cut for Studio HTTP and browser workflows."""

import hashlib

from tuber_studio.core.store import dump


def script(_messages, _schema, packet):
    return {
        "title": packet["topic"][:80],
        "summary": "观察同一张纸上两次对折的差异",
        "tags": ["观察"],
        "sources": [{"source_id": "topic", "kind": "operator_topic"}],
        "include_avatar": False,
        "line_pause_seconds": packet["line_pause_seconds"],
        "scene_pause_seconds": packet["scene_pause_seconds"],
        "scenes": [
            {
                "scene_id": "a",
                "template": "TitleCard",
                "heading": "折叠",
                "lines": [{"text": "一张纸。"}, {"text": "对折。"}],
            },
            {
                "scene_id": "b",
                "template": "QuoteSpotlight",
                "heading": "展开",
                "lines": [{"text": "看折痕。"}],
            },
        ],
    }


def ready(rt, job_id, payload=b"encoded"):
    skill = rt.remotion_skill
    path = skill.renders_root / job_id / "output.mp4"
    path.parent.mkdir(exist_ok=True, parents=True)
    path.write_bytes(payload)
    skill._update_job(
        job_id,
        project_dir=str(path.parent),
        output_path=str(path),
        status="ready_for_review",
        content_hash=hashlib.sha256(payload).hexdigest(),
        qc_json=dump({"passed": True, "render_version": "unit"}),
    )
    return skill.get_job(job_id)
