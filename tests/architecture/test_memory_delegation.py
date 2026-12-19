"""The L3 adapters must use Persona authorization and memory contracts even without Chat."""
from tuber_studio.agent.chat import l2_bridge as chat
from tuber_studio.operations.kernel import l2_bridge as operations
from tuber_studio.persona.context import tree
from tuber_studio.persona.memory import recall, unified


def test_operations_uses_persona_instead_of_parallel_memory_tools():
    assert operations.execute_saved_memory_tool is unified.execute_saved_memory_tool
    assert operations.save_memory is unified.save_memory
    assert operations.saved_memory_tool_schemas is unified.saved_memory_tool_schemas
    assert operations.recall_history is recall.recall_history
    assert operations.build_base_node is tree.build_base_node
    assert operations.DEFAULT_MEMORY_LIMIT == chat.DEFAULT_MEMORY_LIMIT == unified.DEFAULT_MEMORY_LIMIT


def test_missing_persona_entry_does_not_fall_back_to_unscoped_sql(monkeypatch):
    import pytest

    monkeypatch.delattr(recall, "recall_history")
    with pytest.raises(AttributeError, match="recall_history"):
        chat.recall_owner_history(object(), query="test", character_id="c", account_id="a")
