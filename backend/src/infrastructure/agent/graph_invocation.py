"""Publish the executing graph's checkpoint before handling its result or interruption."""

from collections.abc import Mapping
from pathlib import Path

from langgraph.errors import GraphInterrupt

from src.infrastructure.agent.file_backed_saver import write_snapshot


async def invoke_graph(graph, value, config):
    try:
        result = await graph.ainvoke(value, config)
    except GraphInterrupt:
        _publish_checkpoint(graph, config)
        raise
    _publish_checkpoint(graph, config)
    if isinstance(result, Mapping) and (pending := result.get("__interrupt__")):
        raise GraphInterrupt(pending)
    return result


def _publish_checkpoint(graph, config):
    settings = config.get("configurable", {})
    if path := settings.get("checkpointer_file"):
        write_snapshot(getattr(graph, "checkpointer", None), Path(path), settings.get("thread_id"))
