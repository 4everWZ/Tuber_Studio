"""Run the project skill against the actual router with isolated credentials."""

import json
import runpy
import time
from pathlib import Path

from tests.support.agenda_browser import run_browser_studio
from tests.support.fake_comment_assignment import Channel, bind_studio


def test_real_router_and_skill_agree_on_read_endpoints(settings, monkeypatch):
    script = Path(__file__).resolve().parents[2] / ".agents/skills/tuber-operations-audit/scripts/audit.py"
    audit = runpy.run_path(str(script))
    channel = Channel()

    def check(origin, token):
        reader = audit["Reader"](origin, token, 10)
        result = audit["collect"](reader, time.time() - 3600, time.time(), private=True)
        assert token not in json.dumps(result)
        failed = {k: v for k, v in result["checks"].items() if not v["ok"]}
        assert not failed, failed
        assert result["scope_stable_at_endpoints"]
        assert result["checks"]["health"]["summary"]["healthy"]
        assert "private_drafts" in result["checks"]
        assert "decisions" in result["checks"]

    def bind(state, adapter, patch):
        bind_studio(state, adapter, patch)
        state.browsing.account = adapter.account

    run_browser_studio(settings, monkeypatch, channel, check, bind=bind)
    assert not channel.sent
