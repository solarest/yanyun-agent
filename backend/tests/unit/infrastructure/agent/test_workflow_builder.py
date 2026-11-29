from unittest.mock import AsyncMock

import pytest
from langchain_core.messages import AIMessageChunk, HumanMessage, ToolMessage
from langgraph.checkpoint.base import empty_checkpoint
from langgraph.checkpoint.memory import MemorySaver
from langgraph.graph import END, START

from src.application.agent_loop.stream_event import StreamEventService
from src.domain.tools import ToolResult
from src.infrastructure.agent.file_backed_saver import FileBackedSaver
from src.infrastructure.agent.save_checkpoint_node import save_checkpoint_node
from src.infrastructure.agent.workflow_builder import AgentWorkflowBuilder


@pytest.fixture
def builder():
    AgentWorkflowBuilder.reset()
    yield AgentWorkflowBuilder
    AgentWorkflowBuilder.reset()


def test_default_cache_explicit_savers_and_direct_checkpoint_node(builder, tmp_path):
    cached = builder.build()
    explicit_saver = MemorySaver()
    explicit = builder.build_with_checkpointer(explicit_saver)
    assert builder.build() is cached
    assert explicit is not builder.build_with_checkpointer(explicit_saver)
    assert explicit.checkpointer is explicit_saver
    assert explicit_saver is not cached.checkpointer

    config = {"configurable": {"thread_id": "chat", "checkpoint_ns": ""}}
    saved = cached.checkpointer.put(config, empty_checkpoint(), {}, {})
    path = tmp_path / "checkpointer.json"
    assert save_checkpoint_node({}, {"configurable": {
        "thread_id": "chat", "checkpointer_file": str(path),
    }}) == {}
    restored = FileBackedSaver(file_path=str(path)).get_tuple(config)
    assert restored.config == saved

    builder.reset()
    fresh = builder.build()
    assert fresh is not cached
    assert fresh.checkpointer is not cached.checkpointer
    assert fresh.checkpointer.get_tuple(config) is None
    assert builder.build() is fresh


class RespondAfterTool:
    async def astream(self, messages, config):
        if isinstance(messages[-1], ToolMessage):
            yield AIMessageChunk(content=messages[-1].content)
        else:
            yield AIMessageChunk(
                content="", tool_calls=[{"id": "call", "name": "read", "args": {}}]
            )


@pytest.mark.parametrize("use_default", [True, False], ids=["default", "injected"])
async def test_compiled_workflow_routes_a_tool_through_the_checkpoint(builder, use_default, tmp_path):
    graph = builder.build() if use_default else builder.build_with_checkpointer(MemorySaver())
    view = graph.get_graph()
    assert set(view.nodes) == {
        START, "context_compact", "save_checkpoint", "llm_call", "tool_execute", END,
    }
    assert {(edge.source, edge.target, edge.conditional) for edge in view.edges} == {
        (START, "context_compact", False),
        ("context_compact", "save_checkpoint", False),
        ("save_checkpoint", "llm_call", False),
        ("llm_call", "tool_execute", True),
        ("llm_call", "context_compact", True),
        ("llm_call", END, True),
        ("tool_execute", "context_compact", True),
        ("tool_execute", END, True),
    }

    registry = AsyncMock()
    registry.execute.return_value = ToolResult(output="tool answer")
    path = tmp_path / "checkpointer.json"
    config = {"configurable": {
        "thread_id": "chat", "checkpointer_file": str(path),
        "llm": RespondAfterTool(), "tool_registry": registry, "event_emitter": StreamEventService(),
    }}
    state = {"messages": [HumanMessage(content="hello")], "task_id": "chat", "max_turns": 3}
    updates = [step async for step in graph.astream(state, config, stream_mode="updates")]
    assert [node for step in updates for node in step] == [
        "context_compact", "save_checkpoint", "llm_call", "tool_execute",
        "context_compact", "save_checkpoint", "llm_call",
    ]
    registry.execute.assert_awaited_once()
    assert updates[-1]["llm_call"]["messages"][-1].content == "tool answer"
    assert FileBackedSaver(file_path=str(path)).get_tuple(config) is not None
