"""Regression tests for AgentState message reducer semantics."""

from langchain_core.messages import HumanMessage, RemoveMessage

from src.domain.aggregates.agent.agent_state import add_messages


def test_add_messages_removes_message_for_remove_message_update() -> None:
    """A compaction RemoveMessage must delete the matching state message."""
    existing = [HumanMessage(content="obsolete", id="msg-obsolete")]

    merged = add_messages(existing, [RemoveMessage(id="msg-obsolete")])

    assert merged == []


def test_add_messages_assigns_ids_to_idless_messages() -> None:
    """Messages need stable IDs so compaction updates replace instead of duplicate."""
    merged = add_messages([], [HumanMessage(content="hello")])

    assert len(merged) == 1
    assert merged[0].id


def test_same_message_id_and_tool_results_follow_each_public_graph_contract():
    from langgraph.graph import END, START, StateGraph
    from src.domain.agent_loop import AgentState as LoopState
    from src.domain.aggregates.agent import AgentState as RuntimeState

    original = HumanMessage(content="original", id="same")
    updated = HumanMessage(content="updated", id="same")
    removed = RemoveMessage(id="old")
    initial = {
        "messages": [original, HumanMessage(content="obsolete", id="old")],
        "tool_results": {"earlier": {"output": "one"}},
    }
    delta = {"messages": [updated, removed], "tool_results": {"next": {"output": "two"}}}
    for schema in (RuntimeState, LoopState):
        graph = StateGraph(schema)
        graph.add_node("update", lambda state: delta)
        graph.add_edge(START, "update")
        graph.add_edge("update", END)
        result = graph.compile().invoke(initial)
        if schema is RuntimeState:
            assert result["messages"] == [updated]
            assert result["tool_results"] == delta["tool_results"]
        else:
            assert result["messages"] == initial["messages"] + [updated, removed]
            assert result["tool_results"] == {**initial["tool_results"], **delta["tool_results"]}


def test_both_public_state_types_inherit_every_non_reducer_field():
    from typing import get_type_hints
    from typing_extensions import get_original_bases, is_typeddict

    from src.domain.agent_loop import AgentState as LoopState
    from src.domain.aggregates.agent import AgentState as RuntimeState

    shared = set(get_original_bases(LoopState)).intersection(get_original_bases(RuntimeState))
    common = [base for base in shared if is_typeddict(base)]
    assert len(common) == 1, "Define common graph fields once"
    fields = get_type_hints(common[0], include_extras=True)
    for schema in (RuntimeState, LoopState):
        all_fields = get_type_hints(schema, include_extras=True)
        assert all_fields.keys() - fields.keys() == {"messages", "tool_results"}
        assert fields == {name: all_fields[name] for name in fields}
        assert schema.__required_keys__ == all_fields.keys()
