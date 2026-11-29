"""Tests for save_checkpoint_node."""

import json
from typing import Annotated, TypedDict

from langgraph.checkpoint.memory import MemorySaver
from langgraph.constants import CONFIG_KEY_CHECKPOINTER
from langgraph.graph import END, StateGraph

from src.infrastructure.agent.file_backed_saver import FileBackedSaver
from src.infrastructure.agent.save_checkpoint_node import save_checkpoint_node


class _TestState(TypedDict):
    messages: Annotated[list, lambda x, y: x + y]
    turn: int


def _step(state):
    return {"messages": [f"turn_{state['turn'] + 1}"], "turn": state["turn"] + 1}


class TestSaveCheckpointNode:
    """Tests for save_checkpoint_node function."""

    def test_node_returns_empty_update(self, tmp_path):
        """Node should not modify AgentState."""
        file_path = str(tmp_path / "checkpointer.json")
        state = {"messages": [], "turn": 0}
        config = {"configurable": {
            "thread_id": "t1", "checkpoint_ns": "",
            "checkpointer_file": file_path,
        }}

        result = save_checkpoint_node(state, config)
        assert result == {}

    def test_node_serializes_checkpointer_to_file(self, tmp_path):
        """A directly invoked node can export the explicitly supplied saver."""
        path = tmp_path / "checkpointer.json"
        saver = MemorySaver()
        builder = StateGraph(_TestState)
        builder.add_node("step", _step)
        builder.set_entry_point("step")
        builder.add_edge("step", END)
        graph = builder.compile(checkpointer=saver)
        config = {"configurable": {"thread_id": "t1"}}
        graph.invoke({"messages": [], "turn": 0}, config)
        assert not path.exists()

        result = save_checkpoint_node({}, {"configurable": {
            "thread_id": "t1", "checkpointer_file": str(path), CONFIG_KEY_CHECKPOINTER: saver,
        }})
        assert result == {}
        assert set(json.loads(path.read_text())["storage"]) == {"t1"}
        restored = FileBackedSaver(file_path=str(path)).get_tuple(config)
        assert restored.checkpoint["channel_values"]["turn"] == 1
