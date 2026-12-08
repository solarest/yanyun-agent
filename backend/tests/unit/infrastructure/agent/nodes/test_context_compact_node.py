"""Tests for ContextCompactNode._build_result boundary maintenance.

压缩移除边界（task_start_message_count）之前的种子历史消息时，
必须同步下调该边界，保证终态持久化按边界切片时仍只取本轮新增消息。
"""

from unittest.mock import AsyncMock

import pytest
from langchain_core.messages import AIMessage, HumanMessage, RemoveMessage, SystemMessage

from src.infrastructure.agent.nodes.base_node import NodeContext
from src.infrastructure.agent.nodes.compaction.strategy import CompactionResult
from src.infrastructure.agent.nodes.context_compact_node import ContextCompactNode


def _make_state() -> dict:
    """seeded 4 条（system + 2 轮对话）+ 本轮 2 条，显式 id 避免依赖 id 生成。"""
    return {
        "messages": [
            SystemMessage(content="system", id="msg-0"),
            HumanMessage(content="帮我看看近期的新闻", id="msg-1"),
            AIMessage(content="**Question**: 哪方面新闻？", id="msg-2"),
            HumanMessage(content="科技", id="msg-3"),
            AIMessage(
                content="检索中",
                tool_calls=[{"id": "tc1", "name": "web_search", "args": {}}],
                id="msg-4",
            ),
            AIMessage(content="以下是科技新闻汇总", tool_calls=[], id="msg-5"),
        ],
        "task_start_message_count": 4,
    }


def _make_context() -> NodeContext:
    return NodeContext(
        agent_id="agent-1",
        task_id="task-1",
        current_turn=1,
        event_emitter=AsyncMock(),
        previous_phase="thinking",
    )


@pytest.mark.asyncio
async def test_build_result_lowers_boundary_when_history_removed():
    """移除边界前的历史消息时，边界按移除数量下调。"""
    node = ContextCompactNode(strategies=[])
    state = _make_state()
    messages = state["messages"]

    compaction_result = CompactionResult(
        strategy="micro_compact",
        messages=[
            RemoveMessage(id=messages[1].id),
            RemoveMessage(id=messages[2].id),
            messages[0],
            messages[5],
        ],
        token_estimate=100,
        removed_count=2,
    )

    update = await node._build_result(
        state,
        compaction_result.messages,
        compaction_result.token_estimate,
        max_tokens=1000,
        context=_make_context(),
        strategy="micro_compact",
        compaction_result=compaction_result,
    )

    assert update["task_start_message_count"] == 2


@pytest.mark.asyncio
async def test_build_result_keeps_boundary_when_only_run_messages_removed():
    """仅移除本轮新增消息时，边界保持不变（不下调、不写入）。"""
    node = ContextCompactNode(strategies=[])
    state = _make_state()
    messages = state["messages"]

    compaction_result = CompactionResult(
        strategy="emergency_compact",
        messages=[
            RemoveMessage(id=messages[4].id),
            messages[0],
            messages[5],
        ],
        token_estimate=50,
        removed_count=1,
    )

    update = await node._build_result(
        state,
        compaction_result.messages,
        compaction_result.token_estimate,
        max_tokens=1000,
        context=_make_context(),
        strategy="emergency_compact",
        compaction_result=compaction_result,
    )

    assert "task_start_message_count" not in update


@pytest.mark.asyncio
async def test_build_result_skip_has_no_boundary_update():
    """skip 策略不修改 messages，也不触碰边界。"""
    node = ContextCompactNode(strategies=[])
    state = _make_state()

    update = await node._build_result(
        state,
        state["messages"],
        100,
        max_tokens=1000,
        context=_make_context(),
        strategy="skip",
        compaction_result=None,
    )

    assert "messages" not in update
    assert "task_start_message_count" not in update
