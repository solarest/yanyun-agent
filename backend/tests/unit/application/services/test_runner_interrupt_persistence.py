"""Drive a real paused LangGraph through the runner and its registered callback."""

import asyncio
import logging
from typing import TypedDict
from unittest.mock import AsyncMock

import pytest
from langgraph.checkpoint.memory import MemorySaver
from langgraph.errors import GraphInterrupt
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from src.application.agent_loop.stream_event import StreamEventService
from src.application.services.agent_loop_runner import AgentLoopRunner
from src.application.services.session_file_storage import SessionFileStorage
from src.application.services.task_completion_service import TaskCompletionService
from src.domain.task.entity import Task, TaskStatus
from src.infrastructure.agent import graph_resume_manager as resume
from src.infrastructure.agent.file_backed_saver import FileBackedSaver
from src.infrastructure.agent.graph_invocation import invoke_graph
from src.infrastructure.agent.save_checkpoint_node import save_checkpoint_node
from src.infrastructure.agent.workflow_builder import AgentWorkflowBuilder
from src.infrastructure.database.models.agent_model import TaskModel
from src.infrastructure.repositories.sqlite_task_repo import SQLiteTaskRepository


class ApprovalState(TypedDict):
    first: str
    final_result: str


def approval_graph():
    def finish(state):
        answer = interrupt("second?")
        if answer == "fail":
            raise RuntimeError("turn failed")
        return {"final_result": state["first"] + "/" + answer}

    builder = StateGraph(ApprovalState)
    builder.add_node("snapshot", save_checkpoint_node)
    builder.add_node("first_question", lambda state: {"first": interrupt("first?")})
    builder.add_node("second_question", finish)
    builder.add_edge(START, "snapshot")
    builder.add_edge("snapshot", "first_question")
    builder.add_edge("first_question", "second_question")
    builder.add_edge("second_question", END)
    return builder


class RaisingGraph:
    """Expose the same real graph's interrupts through the older exception API."""

    def __init__(self, graph):
        self.graph = graph
        self.checkpointer = graph.checkpointer

    async def ainvoke(self, value, config):
        result = await self.graph.ainvoke(value, config)
        if pending := result.get("__interrupt__"):
            raise GraphInterrupt(pending)
        return result


def observe_resumptions(manager, monkeypatch):
    registered, finished = asyncio.Queue(), asyncio.Event()
    register, remove = manager.register, manager.remove

    async def record_registration(task_id, context):
        await register(task_id, context)
        registered.put_nowait(context)

    async def record_finished(task_id, **kwargs):
        await remove(task_id, **kwargs)
        finished.set()

    monkeypatch.setattr(manager, "register", record_registration)
    monkeypatch.setattr(manager, "remove", record_finished)
    return registered, finished


@pytest.mark.parametrize("raised", [False, True], ids=["returned", "raised"])
async def test_two_interrupts_preserve_the_registered_run_and_cold_checkpoint(tmp_path, monkeypatch, raised):
    storage = SessionFileStorage(str(tmp_path / "sessions"))
    task = Task(session_id="session", message="choose")
    task_dir = storage.create_task_dir(task.session_id, task.id)
    path = task_dir / "checkpointer.json"
    events = StreamEventService(storage)
    events.set_task_dir(task.id, task_dir)
    tasks, messages = AsyncMock(), AsyncMock()
    messages.add.side_effect = lambda message: message
    completion = TaskCompletionService(messages, tasks, file_storage=storage)
    runner = AgentLoopRunner(
        agent_repo=None, llm_provider=None, prompt_context=None, message_repo=messages,
        skill_repo=None, task_repo=tasks, session_repo=None, event_emitter=events,
        tool_registry=None, workflow_builder=None, task_completion_service=completion,
        file_storage=storage,
    )
    manager = resume.GraphResumeManager()
    monkeypatch.setattr(resume, "get_default_resume_manager", lambda: manager)
    registered, finished = observe_resumptions(manager, monkeypatch)
    config = {"configurable": {"thread_id": task.id, "event_emitter": events, "checkpointer_file": str(path)}}
    builder = approval_graph()
    graph = builder.compile(checkpointer=MemorySaver())
    if raised:
        graph = RaisingGraph(graph)
    runner._context.build_all = AsyncMock(return_value=(graph, config, {"first": "", "final_result": ""}))
    await runner.run(
        agent_id="agent", session_id=task.session_id, task=task, content="choose", model=None,
        max_turns=2, workspace=str(tmp_path), task_dir=str(task_dir),
    )

    assert await manager.get(task.id) is not None
    registered.get_nowait()
    assert task.status is TaskStatus.RUNNING
    assert messages.add.await_count == 0
    first_disk = builder.compile(checkpointer=FileBackedSaver(file_path=str(path), thread_id=task.id))
    assert (await first_disk.aget_state(config)).tasks[0].interrupts[0].value == "first?"

    assert await manager.resume(task.id, "A")
    await asyncio.wait_for(registered.get(), 3)
    assert task.status is TaskStatus.RUNNING
    assert messages.add.await_count == 0
    assert not finished.is_set()

    # Start a separate process-equivalent graph from the on-disk second pause.
    copy = tmp_path / "restarted.json"
    copy.write_bytes(path.read_bytes())
    cold = builder.compile(checkpointer=FileBackedSaver(file_path=str(copy), thread_id=task.id))
    cold_config = {"configurable": {"thread_id": task.id}}
    assert (await cold.aget_state(cold_config)).tasks[0].interrupts[0].value == "second?"
    cold_result = await cold.ainvoke(Command(resume="B"), cold_config)
    assert cold_result["final_result"] == "A/B"

    assert await manager.resume(task.id, "B")
    await asyncio.wait_for(finished.wait(), 3)
    assert await manager.get(task.id) is None
    assert task.status is TaskStatus.COMPLETED
    assert messages.add.await_count == 1
    terminal = [event["type"] for event in storage.read_events(task_dir) if event["type"].startswith("task:")]
    assert terminal == ["task:started", "task:completed"]


@pytest.mark.parametrize("decision, terminal", [("B", TaskStatus.COMPLETED), ("fail", TaskStatus.FAILED)])
async def test_cold_resume_manager_keeps_second_decision_pending(tmp_path, monkeypatch, caplog, decision, terminal):
    caplog.set_level(logging.INFO, logger=resume.__name__)
    task = Task(session_id="session", message="choose", status=TaskStatus.RUNNING)
    storage = SessionFileStorage(str(tmp_path / "sessions"))
    path = storage.create_task_dir(task.session_id, task.id) / "checkpointer.json"
    builder = approval_graph()
    initial = builder.compile(checkpointer=FileBackedSaver(file_path=str(path), thread_id=task.id))
    config = {"configurable": {"thread_id": task.id, "checkpointer_file": str(path)}}
    await initial.ainvoke({"first": "", "final_result": ""}, config)

    monkeypatch.setattr(AgentWorkflowBuilder, "build_with_checkpointer", lambda saver: builder.compile(checkpointer=saver))
    manager = resume.GraphResumeManager()
    registered, finished = observe_resumptions(manager, monkeypatch)
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'tasks.db'}")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(TaskModel.__table__.create)
        async with async_sessionmaker(engine)() as db:
            repo = SQLiteTaskRepository(db)
            await repo.add(task)
            assert await manager.resume(task.id, "A", storage, repo)
            await asyncio.wait_for(registered.get(), 3)
            assert (await repo.get_by_id(task.id)).status is TaskStatus.RUNNING
            assert "interrupted again" in caplog.text
            assert not finished.is_set()
            assert await manager.resume(task.id, decision)
            await asyncio.wait_for(finished.wait(), 3)
            stored = await repo.get_by_id(task.id)
            assert stored.status is terminal
            if terminal is TaskStatus.COMPLETED:
                assert stored.result == "A/B"
            else:
                assert stored.error == "turn failed"
    finally:
        await engine.dispose()


@pytest.mark.parametrize("result", [None, {}, {"__interrupt__": ()}])
async def test_empty_results_are_not_interrupts(result):
    graph = AsyncMock()
    graph.ainvoke.return_value = result
    assert await invoke_graph(graph, {}, {}) is result
