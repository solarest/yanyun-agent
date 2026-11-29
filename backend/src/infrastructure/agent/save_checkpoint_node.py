"""Save checkpointer state before each LLM call.

This node is placed between context_compact and llm_call in the agent
workflow. It serializes the current MemorySaver state to checkpointer.json.
"""

from pathlib import Path

from langgraph.constants import CONFIG_KEY_CHECKPOINTER
from langgraph.types import RunnableConfig

from src.infrastructure.agent.file_backed_saver import write_snapshot
from src.infrastructure.agent.workflow_builder import _default_checkpointer


def save_checkpoint_node(state: dict, config: RunnableConfig | None = None) -> dict:
    """Save the current checkpointer state to file.

    Reads ``checkpointer_file`` from ``config["configurable"]`` and
    serializes the checkpointer's internal state (storage, writes, blobs)
    to JSON at that path.

    This node does NOT modify AgentState.

    Args:
        state: Current AgentState (unused).
        config: LangGraph RunnableConfig.

    Returns:
        Empty dict (no state changes).
    """
    if config is None:
        return {}

    configurable = config.get("configurable", {})
    file_path = configurable.get("checkpointer_file")

    thread_id = configurable.get("thread_id")
    if not file_path or thread_id is None:
        return {}

    # LangGraph injects the saver used to compile this graph into its node config.
    # Direct calls outside a graph retain the default in-process saver.
    saver = configurable.get(CONFIG_KEY_CHECKPOINTER)
    if saver is None:
        saver = _default_checkpointer()
    write_snapshot(saver, Path(file_path), thread_id)
    return {}
