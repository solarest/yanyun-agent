"""生产工作流使用的 LangGraph 状态。"""

from typing import Annotated, Any, Dict

from langgraph.graph.message import add_messages

from src.domain.agent_loop.state import AgentStateFields


class AgentState(AgentStateFields):
    """按消息 ID 更新或删除消息，工具节点提供当前完整的结果映射。"""

    messages: Annotated[list, add_messages]
    tool_results: Dict[str, Dict[str, Any]]
