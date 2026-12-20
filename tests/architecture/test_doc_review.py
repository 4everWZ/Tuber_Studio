"""Exercise full-turn integration with real Git changes, never the developer's repository."""

import json
import subprocess
from pathlib import Path

import pytest

from tools.ci.doc_guard.hooks import hook
from tools.ci.doc_guard.review import (
    Snapshot,
    cache,
    confirm,
    confirmed,
    files,
    linked_work,
    report,
    route,
)


def git(root, *args):
    subprocess.run(["git", *args], cwd=root, capture_output=True, check=True)


def commit(root, message):
    git(root, "add", "--all")
    git(
        root,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.invalid",
        "-c",
        "commit.gpgSign=false",
        "commit",
        "-m",
        message,
    )


@pytest.fixture
def repo(tmp_path, monkeypatch):
    for name in ("GIT_DIR", "GIT_INDEX_FILE", "GIT_WORK_TREE"):
        monkeypatch.delenv(name, raising=False)
    git(tmp_path, "init")
    (tmp_path / "docs/plans").mkdir(parents=True)
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests/test_a.py").write_text("original")
    (tmp_path / "docs/plans/current.md").write_text(
        "|id|state|scope|check|\n|--|--|--|--|\n|A|pending|a|[proof](../../tests/test_a.py)|"
    )
    commit(tmp_path, "start")
    return tmp_path


def event(repo, name, **fields):
    return hook(repo, {"session_id": "test", "hook_event_name": name, **fields})


def test_routes_compose_and_do_not_grant_authority():
    skills, owners = route(["src/tuber_studio/operations/control_specs.py", "deploy/omni/app-compose.yml"])
    assert "tuber-docs-review" in skills and "tuber-control-plane" in skills
    assert "tuber-workstation-release" in skills
    assert "docs/specs/foundation/control-plane.md" in owners
    assert route(["tmp/ignored.log"]) == ([], [])
    assert "tuber-plugin-development" in route(["connectors/new/handler.ts"])[0]
    assert "managing-project-docs" in route(["docs/specs/new.md"])[0]


def test_steering_preserves_start_and_a_late_stop_cannot_erase_a_new_turn(repo):
    first = event(repo, "UserPromptSubmit", turn_id="one", prompt=f"更新{repo}/docs/handoff.md")
    assert "managing-project-docs" in first["hookSpecificOutput"]["additionalContext"]
    (repo / "tests/test_a.py").write_text("early change")
    assert not event(repo, "UserPromptSubmit", turn_id="one", prompt="继续")
    assert not event(repo, "Stop", turn_id="previous")
    assert event(repo, "Stop", turn_id="one")["decision"] == "block"
    event(repo, "UserPromptSubmit", turn_id="two")
    assert not event(repo, "Stop", turn_id="two")


def test_route_after_edit_without_prompt_storage_or_repeated_hints(repo):
    info = event(repo, "UserPromptSubmit", prompt="DO_NOT_STORE docs/handoff.md")
    assert "tuber-workstation-release" in info["hookSpecificOutput"]["additionalContext"]
    assert all("DO_NOT_STORE" not in p.read_text() for p in cache(repo).iterdir())
    (repo / "src").mkdir()
    (repo / "src/control_specs.py").write_text("draft")
    hints = event(repo, "PostToolUse")
    assert "tuber-control-plane" in hints["hookSpecificOutput"]["additionalContext"]
    assert not event(repo, "PostToolUse")
    assert not event(repo, "SubagentStop")
    assert event(repo, "Stop")["decision"] == "block"
    assert not event(repo, "Stop", stop_hook_active=True)


def test_unchanged_dirty_file_does_not_interrupt_question(repo):
    p = repo / "tests/test_a.py"
    p.write_text("preexisting")
    assert not event(repo, "UserPromptSubmit", prompt="What does the policy mean?")
    assert not event(repo, "Stop")
    event(repo, "UserPromptSubmit")
    p.write_text("same length")
    assert event(repo, "Stop")["decision"] == "block"


def test_integrated_review_covers_committed_edits_deletions_and_new_files(repo, capsys):
    original = Snapshot.capture(repo)
    event(repo, "UserPromptSubmit")
    (repo / "tests/test_a.py").write_text("agent one")
    commit(repo, "first contribution")
    (repo / "docs/b.md").write_text("agent two")
    commit(repo, "second contribution")
    (repo / "docs/b.md").unlink()
    (repo / "tests/test_b.py").write_text("untracked")
    assert "docs/b.md" not in files(repo)
    state = Snapshot.capture(repo)
    assert state.since(repo, original) == {"tests/test_a.py", "docs/b.md", "tests/test_b.py"}
    assert list(linked_work(repo, {"tests/test_a.py"}))
    report(repo, original.head, state)
    assert "A (pending)" in capsys.readouterr().out
    ticket = state.ticket(original.head)
    confirm(repo, ticket)
    assert not event(repo, "Stop")
    (repo / "tests/test_b.py").write_text("late result")
    with pytest.raises(ValueError):
        confirm(repo, ticket)
    assert not confirmed(repo, original, Snapshot.capture(repo))


def test_late_commit_or_staging_invalidates_review_and_head_only_cannot_cover_turn(repo):
    start = Snapshot.capture(repo)
    p = repo / "tests/test_a.py"
    p.write_text("late")
    state = Snapshot.capture(repo)
    report(repo, start.head, state)
    git(repo, "add", "tests/test_a.py")
    with pytest.raises(ValueError):
        confirm(repo, state.ticket(start.head))
    p.write_text("new")
    with pytest.raises(ValueError, match="Staged"):
        report(repo, start.head, Snapshot.capture(repo))
    commit(repo, "late")
    now = Snapshot.capture(repo)
    report(repo, now.head, now)
    confirm(repo, now.ticket(now.head))
    assert not confirmed(repo, start, now)
    assert not event(repo, "Stop", stop_hook_active=True)


def test_configured_events_are_valid_json_and_respect_hook_boundaries():
    path = Path(__file__).resolve().parents[2] / ".codex/hooks.json"
    events = json.loads(path.read_text("utf-8"))["hooks"]
    assert set(events) == {"UserPromptSubmit", "PostToolUse", "Stop"}
    for definitions in events.values():
        command = definitions[0]["hooks"][0]
        assert command["type"] == "command" and command["timeout"] > 0
        assert all("doc_guard" in command[key] for key in ["command", "commandWindows"])
