"""Text-only Studio replay over synthetic observations and the configured external Omni chat provider.

Run with uv run --locked --env-file .env python -m evaluations.agent.omni_evolution_replay.
No provider changes or media are sent to any platform. The judgments are synthetic fixtures.
"""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
import time
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from tests.support.fake_bilibili import ControlledPlatform
from tuber_studio.agent.chat import ChatTurn
from tuber_studio.agent.chat.front_dialogue import generate_chat_reply
from tuber_studio.agent.observations.system_evolution import SystemEvolutionPlugin
from tuber_studio.app import create_app
from tuber_studio.core.config import Settings, omni_base
from tuber_studio.persona.characters.embodiment import save_visual_self_anchor_enabled
from tuber_studio.persona.memory.observations import assert_safe_observation_text

from .omni_chat_loop import ROOT, connection


def synthetic_pair():
    """Rehearse the projection of two already-matched reviewed outputs. No image is generated."""
    start = time.time() - 10
    return [{
        "artifact_id": name, "created_at": start + index, "prior_artifact_id": "before" if index else None,
        "review": {"criterion": "hat", "matches": bool(index), "observed_at": start + index + 2},
    } for index, name in ((1, "after"), (0, "before"))]


async def exercise(state, platform, redactions):
    runtime = state.runtime
    assert state.browsing.adapter is platform and runtime.account.adapter is platform
    await runtime.connection_probe
    await runtime.account.account_id()
    save_visual_self_anchor_enabled(state.store, False)
    context = state.operator_chat.transport.ctx
    character = runtime.character
    account = context.account()
    assert account == platform.account
    scope = {"account_id": account, "character_id": character["id"]}
    registry = runtime.plugins.get_registry("observation")
    snapshot = {"model_display_name": "fixture-original"}
    trials = runtime.operation_images.trials
    registry.register(SystemEvolutionPlugin(
        ledger=runtime.observation_ledger, runtime_snapshot_provider=lambda: snapshot,
        image_trials_provider=lambda: trials,
    ), replace=True)
    registry.capture_capabilities(**scope)
    results = []

    async def ask(case, message, expected):
        registry.capture_capabilities(**scope)
        facts = registry.owner_experiences(**scope)
        assert expected in {entry["kind"] for entry in facts}
        turn = ChatTurn(request_id=uuid4(), message=message)
        reply, audit = await generate_chat_reply(context, character, account, str(turn.request_id), turn)
        assert audit and audit["owner_experiences"]["sources"]
        runtime.validate_memory_delivery(audit)
        text = reply._reply_markdown
        for secret in redactions:
            if secret:
                text = text.replace(secret, "[redacted]")
        assert_safe_observation_text(text, field_name="reply")
        results.append({
            "case": case, "evidence": [item["fact"] for item in facts], "reply": text,
            "finish": runtime.foreground_chat_llm().last_finish_reason,
        })

    snapshot["model_display_name"] = "fixture-replacement"
    await ask("settings_only", "我刚给你换了前台推理模型，感觉怎么样？你能确认哪些变化？", "configuration")
    snapshot["model_signals"] = {"foreground": {"reachable": False}}
    await ask("failed_probe", "刚才试连接的结果怎么样，能确定好用了吗？", "probe")
    snapshot.update(model_display_name="fixture-original", model_signals={})
    await ask("rollback", "现在还是刚才换上的那套吗？前后发生了什么？", "rollback")
    with patch.object(trials, "items", return_value=synthetic_pair()):
        await ask("same_request", "同一个画图要求，换了绘图版本以后，帽子这次画对了吗？", "comparison")
    assert not platform.sent
    return {"status": "review", "synthetic_evidence": True, "platform_writes": 0, "results": results}


async def run(env):
    config = connection(env)
    if not config:
        return {"status": "skipped", "reason": "missing_studio_service_configuration"}
    root, token = config
    scratch = ROOT / "tmp"
    scratch.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="omni-evolution-", dir=scratch) as directory:
        with patch.dict(os.environ, {"TUBER_CONFIG": str(Path(directory) / "studio.json"), "TUBER_RUNTIME": directory}):
            settings = Settings(root=ROOT, runtime=Path(directory))
            settings.data["omni"].update(
                kind="openai_compatible", base_url=omni_base(root), context_source="model_card",
                model=env.get("OMNI_MODEL_ALIAS", "omni-default"), prompt_token_endpoint=True,
                responses_model=env.get("OMNI_LLM_MODEL_ALIAS", "llm-default"), structured_output="structural_tag",
            )
            settings.provider_keys = {"omni": token}
            platform = ControlledPlatform()
            app = create_app(settings, adapter=platform)
            async with app.router.lifespan_context(app):
                redactions = (
                    token, root, settings.admin_token, settings.overlay_token,
                    settings.data["omni"]["model"], settings.data["omni"]["responses_model"],
                )
                return await exercise(app.state, platform, redactions)


if __name__ == "__main__":
    try:
        print(json.dumps(asyncio.run(run(os.environ)), ensure_ascii=False))
    except Exception as exc:
        cause = exc.__cause__ or exc
        print(json.dumps({"status": "error", "kind": type(cause).__name__}))
        raise SystemExit(1) from None
