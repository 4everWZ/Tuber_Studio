"""A new domain can participate without routing edits, field lists or a running Chat."""

import ast
from pathlib import Path
from types import SimpleNamespace

from tuber_studio.agent.control.registry import ControlRegistry
from tuber_studio.agent.control.resources import ResourceService
from tuber_studio.agent.tasks.identity import TaskIdentity
from tuber_studio.app.plugin_wiring import build_runtime_plugin_hub
from tuber_studio.core.control_plane import ControlFieldSpec
from tuber_studio.core.plugins import PluginMeta
from tuber_studio.core.resource_plugins import (
    ResourceChange,
    ResourceDesign,
    ResourceField,
    ResourcePlan,
    ResourceRevision,
    ResourceSnapshot,
)

ROOT = Path(__file__).resolve().parents[2] / "src" / "tuber_studio"


def test_shared_resource_code_does_not_depend_on_a_concrete_editor_or_chat():
    paths = [
        *sorted((ROOT / "agent/control").glob("resource*.py")),
        ROOT / "core/resource_plugins.py", ROOT / "app/routes/resources.py",
        ROOT / "agent/skills/resource_command.py", ROOT / "agent/observations/resource_changes.py",
    ]
    for path in paths:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                assert not {"characters", "chat"} & set((node.module or "").split(".")), path
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                assert node.value not in {"character_card", "speaking_style", "card.edit"}, path
                assert "character_versions" not in node.value and "operator_chat_turns" not in node.value, path


class ExampleEditor:
    meta = PluginMeta(id="example", domain="resource", name="测试文档")
    keywords = ("测试文档",)

    def __init__(self):
        self.current = ResourceSnapshot(resource_id="note", title="测试文档", revision="1", values={"text": "旧"})
        self.revisions = []

    def active_resource_id(self):
        return self.current.resource_id

    def fields(self):
        return [ResourceField(path="text", label="正文")]

    def control_spec(self):
        return ControlFieldSpec(
            domain="persona", target="note.edit", title="修改文档", description="测试",
            risk_tier="T1", kind="action", model_binding="ResourceProposal.id",
            value_schema={"type": "string"}, allowed_scopes=["persistent"],
        )

    def snapshot(self, resource_id):
        return self.current

    def history(self, resource_id):
        return self.revisions

    def preview(self, resource_id, patch, **kwargs):
        return ResourcePlan(changes=[
            ResourceChange(path="text", label="正文", before=self.current.values["text"], after=patch["text"]),
        ])

    async def apply(self, resource_id, patch, *, verify, expected_revision, proposal_id, **kwargs):
        verify()
        assert expected_revision == self.current.revision
        change = self.preview(resource_id, patch)
        row = ResourceRevision(
            proposal_id=proposal_id, previous_revision=expected_revision, revision="2",
            created_at=1, changes=change.changes,
        )
        self.current = self.current.model_copy(update={"revision": row.revision, "values": patch})
        self.revisions.append(row)
        return row

    async def expire(self):
        pass


async def test_new_resource_can_be_approved_without_a_chat_entry_point(store):
    char = {"id": "fixture", "version": 1}
    identity = TaskIdentity(store, lambda: char["id"], lambda: ["", char["id"], 1, None])
    store.db.execute("CREATE TABLE IF NOT EXISTS agent_tasks(scope TEXT)")
    identity.install()
    runtime = SimpleNamespace(store=store, character=char, tasks=SimpleNamespace(identity=identity))
    runtime.plugins = build_runtime_plugin_hub(runtime)
    svc = ResourceService(runtime, command_id="absent")
    registry = runtime.plugins.get_registry("resource")
    # An unconfigured skill must not prevent the authenticated workbench from operating.
    editor = ExampleEditor()
    registry.register(editor)
    assert any(entry.id == "example" for entry in svc.catalog())
    item = await svc.design(
        "example", "note", ResourceDesign(
            goal="按原文改", request_id="one", expected_revision="1", fields=["text"], exact={"text": "新"},
        ), verify=lambda: None, model=None, origin="workbench",
    )
    assert item.status == "pending" and not editor.revisions
    applied = await svc.confirm(item.id, verify=lambda: None)
    state = svc.state("example", "note")
    assert applied.revision == state.history[0].revision == state.snapshot.revision == "2"
    assert state.snapshot.values == {"text": "新"}
    assert svc.audit.get_batch(applied.batch_id)["max_risk_tier"] == "T1"
    # No equivalent raw control operation may be fabricated through the ordinary command catalog.
    general = ControlRegistry.for_runtime(runtime)
    for plugin in registry.enabled_plugins():
        spec = plugin.control_spec()
        assert spec.risk_tier == "T1" and spec.kind == "action"
        assert general.spec_for(spec.domain, spec.target) is None
