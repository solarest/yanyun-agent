"""领域层 - AgentState (LangGraph State)"""

from typing import Annotated, Any, Dict, List, Optional

from typing_extensions import TypedDict


def _merge_messages(left: list, right: list) -> list:
    """Reducer that concatenates two message lists.

    Preserve every update in the append-only state contract.
    """
    return left + right


def _merge_tool_results(left: dict, right: dict) -> dict:
    """Reducer that merges two tool_results dicts.

    Right-hand values overwrite left-hand on key conflict so that repeated
    tool_call_ids in the same turn use the latest result.
    """
    return {**left, **right}


class AgentStateFields(TypedDict):
    """两种运行图共享的状态字段。各公开类型自行声明带更新语义的通道。"""

    # === 任务上下文 ===
    task_id: str
    workspace: str
    user_message: str
    task_start_message_count: int
    model: str
    """LLM 模型名称（如 gpt-4, qwen-plus 等）"""

    # === 控制流 ===
    current_turn: int
    max_turns: int
    phase: str
    should_end: bool
    is_complete: bool

    # === 工具调用 ===
    pending_tool_calls: List[Dict[str, Any]]
    awaiting_user_input: bool
    last_executed_tool_call_ids: List[str]

    # === 流式输出 ===
    current_llm_text: str

    # === 系统提示词 ===
    system_prompt: str

    # === 深度思考 ===
    thinking_text: str
    """LLM 深度思考/推理内容（如 DeepSeek reasoning_content）"""

    # === 结果 ===
    final_result: Optional[str]
    error: Optional[str]

    # === 上下文管理 ===
    max_context_tokens: int
    """当前模型上下文窗口 Token 数上限"""
    context_token_estimate: int
    """当前 messages 的 Token 估算值"""
    context_token_baseline: Optional[int]
    """最近一次成功 LLM 调用返回的 prompt_tokens"""
    context_token_baseline_message_count: int
    """baseline 对应的消息数量，用于增量估算"""
    context_compaction_attempts: int
    """连续紧急压缩次数"""
    emergency_compact_requested: bool
    """LLM 调用发生上下文超限后置为 True"""
    last_context_strategy: Optional[str]
    """最近一次实际执行的压缩策略"""

    # === Sub-Agent 状态 ===
    is_sub_agent: bool
    """是否为子Agent"""

    parent_task_id: Optional[str]
    """父Agent的task_id(子Agent用)"""


class AgentState(AgentStateFields):
    """追加全部消息，并按工具调用 ID 合并结果。"""

    messages: Annotated[list, _merge_messages]
    tool_results: Annotated[Dict[str, Dict[str, Any]], _merge_tool_results]
