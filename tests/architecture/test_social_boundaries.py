"""State ownership must remain independent of the Chat entry point."""

import ast
from pathlib import Path

SRC = Path(__file__).resolve().parents[2] / "src/tuber_studio"


def test_social_state_has_one_sql_owner_and_no_chat_dependency():
    for directory in ("operations", "persona", "agent/social", "live/session"):
        for path in (SRC / directory).rglob("*.py"):
            relative = path.relative_to(SRC).as_posix()
            source = path.read_text("utf8")
            for node in ast.walk(ast.parse(source)):
                if isinstance(node, (ast.ImportFrom, ast.Import)):
                    imports = [getattr(node, "module", "") or ""] + [n.name for n in node.names]
                    assert not any("chat" in name.split(".") for name in imports), relative
                if not isinstance(node, ast.Constant) or not isinstance(node.value, str):
                    continue
                sql = node.value.lower()
                if any(
                    table in sql
                    for table in ("interaction_proposals", "interaction_decisions", "interaction_styles")
                ):
                    assert relative == "persona/interaction_ledger.py", relative
                if "public_expression_claims" in sql:
                    assert relative == "operations/kernel/public_expression.py", relative
                if "meme_preferences" in sql:
                    assert relative in {"persona/assets/memes.py", "persona/assets/meme_curation.py"}, relative
                if "meme_grants" in sql:
                    assert relative in {
                        "persona/assets/memes.py", "persona/assets/meme_curation.py", "persona/assets/gallery_search.py",
                    }, relative
                if "operator_chat_turns" in sql or "operator_conversation:" in sql:
                    assert not relative.startswith(("operations/", "persona/interaction", "agent/social/")), (
                        relative
                    )


def test_core_keeps_decision_types_without_policy_or_database():
    for file in ("core/interaction.py", "core/expression.py"):
        tree = ast.parse((SRC / file).read_text("utf8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute):
                assert node.attr not in {"db", "execute", "executescript", "commit", "decide"}, file
            if isinstance(node, ast.ClassDef):
                assert node.name != "Interaction", file


def test_operate_in_fresh_interpreter_without_loading_chat(tmp_path):
    import subprocess
    import sys

    subprocess.run(
        [
            sys.executable,
            "-c",
            """
import json, sys
from pathlib import Path
from tuber_studio.core.config import ROOT
from tuber_studio.core.store import Store
from tuber_studio.operations.kernel.control import OperationsControl
from tuber_studio.operations.kernel.public_expression import reserve_expression, public_history
from tuber_studio.persona.interaction import Interaction
store = Store(Path(sys.argv[1]), json.loads((ROOT / "config/characters.json").read_text("utf8")))
character = store.character()
control = OperationsControl(store)
service = Interaction(store)
scope = dict(account="local", character=character["id"], resource="sample")
body = "独立的发送记录"
decision = service.decide(**scope, channel="sample", thread="root", actor="peer", event="event",
                          text="有什么新发现？", reply=body, defer=True)
token = control.reserve("local", character, "source", "comments", admission_hook=lambda t:
    reserve_expression(store, t, **scope, text=body, decision=decision.id))
control.finish(token, "published", receipt={"rpid": "1"})
service.confirm(decision.id, public_body=body)
next_turn = service.decide(**scope, channel="sample", thread="different", actor="peer2",
    event="another", text="你也来说说？", reply=body, history=public_history(store, **scope))
assert next_turn.action == "silence" and "相同表达" in next_turn.reason
assert not any(k.startswith("tuber_studio.agent.chat") for k in sys.modules)
store.close()
""",
            str(tmp_path / "without_chat.sqlite3"),
        ],
        check=True,
    )


def test_fault_notifications_and_private_reflections_are_event_consumers():
    # The producer and the private consumers communicate via narrow callbacks.
    # No concrete channel import, Chat bootstrap, foreign ledger scan or polling.
    for name, foreign in (
        ("agent/fault_mail.py", ("delivery_faults", "dm_inbox", "dm_drafts")),
        ("agent/day_review.py", ("operation_schedules", "dynamic_posts", "dm_inbox")),
        ("operations/kernel/delivery_faults.py", ("agent_fault_mail", "operator_chat_turns")),
    ):
        tree = ast.parse((SRC / name).read_text("utf8"))
        for node in ast.walk(tree):
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                modules = [getattr(node, "module", "") or "", *(n.name for n in node.names)]
                for module in modules:
                    assert not {"chat", "platforms"}.intersection(module.split(".")), name
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                assert not any(table in node.value.lower() for table in foreign), name
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                assert node.func.attr != "sleep", name
