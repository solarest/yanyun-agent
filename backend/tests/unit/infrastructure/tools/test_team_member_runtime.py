from unittest.mock import AsyncMock

from sqlalchemy.ext.asyncio import create_async_engine

from src.application.services.agent_loop_runner import AgentLoopRunner
from src.domain.tools import ToolContext
from src.infrastructure.database import session as database
from src.infrastructure.database.models.agent_model import TaskModel
from src.infrastructure.tools.builtin.team_tools import assign_team_task
from src.infrastructure.tools.confirmation.pipeline import build_default_pipeline
from src.presentation.dependencies import create_tool_registry, get_llm_settings


async def test_member_uses_full_filtered_catalog_and_standard_pipeline(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'team.db'}")
    monkeypatch.setattr(database, "async_engine", engine)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("LLM_DEFAULT_MODEL", "isolated-member")
    get_llm_settings.cache_clear()
    observed = {}

    async def finish_member(self, *, task, team_role, model, workspace, **kwargs):
        registry = self._context._build_tool_registry(False, team_mode=True, team_role=team_role)
        observed["tools"] = [tool.name for tool in registry.list_tools()]
        observed["middleware"] = [type(step) for step in registry._pipeline._middlewares]
        observed["model"] = model
        observed["workspace"] = workspace
        task.complete("catalog inspected")
        await self._context._task_repo.update(task)

    monkeypatch.setattr(AgentLoopRunner, "run", finish_member)
    events = AsyncMock()
    try:
        async with engine.begin() as connection:
            await connection.run_sync(TaskModel.__table__.create)
        context = ToolContext(
            task_id="leader-run", workspace=str(tmp_path),
            extra={"team_id": "team", "team_message_bus": AsyncMock(), "event_emitter": events},
        )
        result = await assign_team_task({"agent_id": "member", "task_description": "inspect"}, context)
        assert result.success, result.error
        excluded = {
            "update_team_tasks", "assign_team_task", "check_team_reports",
            "session_spawn", "task_create", "task_update",
        }
        expected = [tool.name for tool in create_tool_registry().list_tools() if tool.name not in excluded]
        assert observed["tools"] == expected
        assert {"file_read", "report_team_task"} <= set(expected)
        assert observed["middleware"] == [type(step) for step in build_default_pipeline()._middlewares]
        assert observed["model"] == "isolated-member"
        assert observed["workspace"] == str(tmp_path)
        assert [call.args[1] for call in events.emit.await_args_list] == [
            "team:task:assigned", "team:task:reported",
        ]
    finally:
        get_llm_settings.cache_clear()
        await engine.dispose()
