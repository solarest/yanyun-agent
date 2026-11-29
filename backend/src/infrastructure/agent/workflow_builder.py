"""基础设施层 - Agent 工作流构建器实现

编译 LangGraph StateGraph，将领域层路由逻辑与基础设施层节点组合在一起。
使用 MemorySaver checkpointer 支持 interrupt() 暂停/恢复（人在回路确认）。

每轮 LLM 调用依次经过上下文压缩和检查点保存，之后按领域路由继续执行。
"""

from langgraph.graph import END, StateGraph
from langgraph.graph.state import CompiledStateGraph

from src.domain.aggregates.agent.agent_state import AgentState
from src.domain.interfaces.agent_workflow import IAgentWorkflowBuilder
from src.domain.services.agent_routing import (
    route_after_llm,
    route_after_tool_execute,
)
from src.infrastructure.agent.file_backed_saver import get_default_checkpointer
from src.infrastructure.agent.nodes.context_compact_node import context_compact_node
from src.infrastructure.agent.nodes.llm_call_node import llm_call_node
from src.infrastructure.agent.nodes.tool_execute_node import tool_execute_node
from src.infrastructure.agent.save_checkpoint_node import save_checkpoint_node

REQUIRES_LIVE_CONTEXT = "requires_live_context"


class AgentWorkflowBuilder(IAgentWorkflowBuilder):
    """为默认执行与指定 checkpointer 的恢复执行编译同一 Agent 工作流。"""

    _compiled: CompiledStateGraph | None = None

    @classmethod
    def build(cls) -> CompiledStateGraph:
        if cls._compiled is None:
            cls._compiled = cls.build_with_checkpointer(get_default_checkpointer())
        return cls._compiled

    @classmethod
    def build_with_checkpointer(cls, checkpointer) -> CompiledStateGraph:
        """Compile a fresh workflow with the caller's checkpointer."""
        workflow = StateGraph(AgentState)
        workflow.add_node("llm_call", llm_call_node, metadata={REQUIRES_LIVE_CONTEXT: True})
        workflow.add_node("tool_execute", tool_execute_node, metadata={REQUIRES_LIVE_CONTEXT: True})
        workflow.add_node("context_compact", context_compact_node)
        workflow.add_node("save_checkpoint", save_checkpoint_node)
        workflow.set_entry_point("context_compact")
        workflow.add_conditional_edges(
            "llm_call", route_after_llm,
            {"tool_execute": "tool_execute", "context_compact": "context_compact", END: END},
        )
        workflow.add_conditional_edges(
            "tool_execute", route_after_tool_execute,
            {"context_compact": "context_compact", END: END},
        )
        workflow.add_edge("context_compact", "save_checkpoint")
        workflow.add_edge("save_checkpoint", "llm_call")
        return workflow.compile(checkpointer=checkpointer)

    @classmethod
    def reset(cls) -> None:
        """重置默认图及其 checkpointer。"""
        cls._compiled = None
        get_default_checkpointer.cache_clear()
