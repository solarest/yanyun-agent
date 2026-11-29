"""Normalize LangGraph's returned and raised pauses at the execution boundary."""

from collections.abc import Mapping
from pathlib import Path

from langgraph.errors import GraphInterrupt

from src.infrastructure.agent.file_backed_saver import write_snapshot


async def invoke_graph(graph, value, config):
    try:
        result = await graph.ainvoke(value, config)
        if isinstance(result, Mapping) and (pending := result.get("__interrupt__")):
            raise GraphInterrupt(pending)
        return result
    except GraphInterrupt:
        settings = config.get("configurable", {})
        if path := settings.get("checkpointer_file"):
            write_snapshot(getattr(graph, "checkpointer", None), Path(path), settings.get("thread_id"))
        raise
