"""Codex hook adapter. Only trusted policy names and a commit id enter the model context."""

import hashlib
import re
import time
from dataclasses import asdict

from .checks import POLICY
from .review import Snapshot, cache, confirmed, load, route, save


def output(event, skills):
    if not skills:
        return {}
    return {
        "hookSpecificOutput": {
            "hookEventName": event,
            "additionalContext": "按改动匹配技能 "
            + " ".join("$" + s for s in skills)
            + "。按实际任务读取已安装的技能，匹配不授予部署、巡检或发送权限。",
        }
    }


def hook(root, payload):
    event = payload.get("hook_event_name")
    if event not in {"UserPromptSubmit", "PostToolUse", "Stop"} or not payload.get("session_id"):
        return {}
    folder = cache(root)
    session = hashlib.sha256(payload["session_id"].encode()).hexdigest()
    path = folder / (session + ".turn")
    turn = payload.get("turn_id")
    data = load(path)
    if event == "UserPromptSubmit":
        for stale in folder.glob("*.turn"):
            try:
                if stale.stat().st_mtime < time.time() - 7 * 86400:
                    stale.unlink(missing_ok=True)
            except FileNotFoundError:
                continue  # Another session finished.
        if not data or not turn or turn != data.get("turn"):
            data = {"turn": turn, "start": asdict(Snapshot.capture(root)), "notified": []}
        # Only explicit repository paths. Do not classify natural language or persist the prompt.
        prompt = payload.get("prompt", "").replace("\\", "/").replace(root.as_posix() + "/", "")
        mentioned = re.findall(r"[a-zA-Z0-9_./-]+\.[a-zA-Z0-9]+", prompt)
        skills, _ = route([p.removeprefix("./") for p in mentioned if "/" in p or (root / p).is_file()])
        new = sorted(set(skills) - set(data["notified"]))
        save(path, data | {"notified": data["notified"] + new})
        return output(event, new)
    if data and turn and data.get("turn") and data["turn"] != turn:
        return {}
    if not data or payload.get("stop_hook_active"):
        path.unlink(missing_ok=True)
        return {}
    initial = Snapshot(**data["start"])
    final = Snapshot.capture(root)
    skills, _ = route(final.since(root, initial))
    if event == "PostToolUse":
        new = sorted(set(skills) - set(data["notified"]))
        if new:
            save(path, data | {"notified": data["notified"] + new})
        return output(event, new)
    path.unlink(missing_ok=True)
    if not skills or confirmed(root, initial, final):
        return {}
    return {
        "decision": "block",
        "reason": "本轮有尚未复核的改动。请由主 Agent 按 $"
        + POLICY["review"]["skill"]
        + f" 运行 uv run --locked python -m tools.ci.doc_guard review --base {initial.head}，"
        "核对最终差异和验收证据后按输出确认。保留他人修改，无法确认时报告缺口。",
    }
