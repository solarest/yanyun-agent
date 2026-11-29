"""基础设施层 - TaskRepository SQLite 实现"""

from collections.abc import Callable
from contextlib import asynccontextmanager
from typing import List, Optional

from anyio import CancelScope
from anyio.lowlevel import checkpoint_if_cancelled
from sqlalchemy import false, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from src.domain.task import CostTracker, ITaskRepository, Task, TaskConfig, TaskStatus
from src.infrastructure.database.models.agent_model import TaskModel
from src.infrastructure.repositories.sqlite_session_message_repo import SQLiteSessionMessageRepository
from src.infrastructure.repositories.sqlite_session_repo import SQLiteSessionRepository


async def read_sqlite_task(task_id: str, *, sessions: Callable[[], AsyncSession]) -> Task | None:
    """Finish one task-row read and return its connection when an SSE client disconnects."""
    with CancelScope(shield=True):
        async with sessions() as db:
            task = await SQLiteTaskRepository(db).get_by_id(task_id)
    # Honour a disconnect before the caller looks for files or starts recovery.
    await checkpoint_if_cancelled()
    return task


class SQLiteTaskRepository(ITaskRepository):
    """SQLite 任务仓储实现"""

    def __init__(self, session: AsyncSession):
        self.session = session

    @asynccontextmanager
    async def completion_scope(self, task_id, messages, sessions):
        # Keep independently supplied stores on their own ports.
        if any(
            repo is not None and (not isinstance(repo, kind) or repo.session is not self.session)
            for repo, kind in ((messages, SQLiteSessionMessageRepository), (sessions, SQLiteSessionRepository))
        ):
            async with super().completion_scope(task_id, messages, sessions) as repositories:
                yield repositories
            return

        try:
            connection = await self.session.connection()
            # Zero-row DML obtains SQLite's writer lock before reading the task, including
            # in sqlite3 legacy transaction mode. No row or update trigger is touched.
            await connection.execute(update(TaskModel).where(false()).values(status=TaskModel.status))
            # The usual repository commits release savepoints inside this write transaction.
            # Only the owning session publishes its combined changes to other connections.
            async with AsyncSession(bind=connection, join_transaction_mode="create_savepoint") as db:
                tasks = SQLiteTaskRepository(db)
                yield (
                    await tasks.get_by_id(task_id), tasks,
                    SQLiteSessionMessageRepository(db) if messages is not None else None,
                    SQLiteSessionRepository(db) if sessions is not None else None,
                )
            await self.session.commit()
        except BaseException:
            await self.session.rollback()
            raise

    async def get_by_id(self, task_id: str) -> Optional[Task]:
        """根据 ID 获取任务"""
        result = await self.session.execute(select(TaskModel).where(TaskModel.id == task_id))
        model = result.scalar_one_or_none()
        if not model:
            return None
        return self._to_entity(model)

    async def add(self, task: Task) -> Task:
        """添加任务"""
        model = self._to_model(task)
        self.session.add(model)
        await self.session.commit()
        await self.session.refresh(model)
        return self._to_entity(model)

    async def update(self, task: Task) -> Task:
        """更新任务"""
        result = await self.session.execute(select(TaskModel).where(TaskModel.id == task.id))
        model = result.scalar_one_or_none()
        if not model:
            raise ValueError(f"Task {task.id} not found")

        # 更新字段
        model.message = task.message
        model.workspace = task.workspace
        model.status = task.status.value
        model.model = task.model
        model.config = {
            "max_turns": task.config.max_turns,
            "temperature": task.config.temperature,
        }
        model.current_turn = task.current_turn
        model.max_turns = task.max_turns
        model.result = task.result
        model.error = task.error
        model.cost = task.cost.to_dict()
        model.started_at = task.started_at
        model.completed_at = task.completed_at
        model.agent_id = task.agent_id
        model.session_id = task.session_id

        await self.session.commit()
        await self.session.refresh(model)
        return self._to_entity(model)

    async def remove(self, task_id: str) -> bool:
        """删除任务"""
        result = await self.session.execute(select(TaskModel).where(TaskModel.id == task_id))
        model = result.scalar_one_or_none()
        if not model:
            return False

        await self.session.delete(model)
        await self.session.commit()
        return True

    async def list_all(self, limit: int = 100, offset: int = 0) -> List[Task]:
        """获取任务列表"""
        result = await self.session.execute(
            select(TaskModel).order_by(TaskModel.created_at.desc()).limit(limit).offset(offset)
        )
        models = result.scalars().all()
        return [self._to_entity(m) for m in models]

    async def get_active_by_session_id(
        self, session_id: str, agent_id: str
    ) -> List[Task]:
        """获取指定 session 下所有活跃任务（状态为 running 或 paused）"""
        active_statuses = [TaskStatus.RUNNING.value, TaskStatus.PAUSED.value]
        result = await self.session.execute(
            select(TaskModel)
            .where(
                TaskModel.session_id == session_id,
                TaskModel.agent_id == agent_id,
                TaskModel.status.in_(active_statuses),
            )
            .order_by(TaskModel.created_at.desc())
        )
        models = result.scalars().all()
        return [self._to_entity(m) for m in models]

    def _to_entity(self, model: TaskModel) -> Task:
        """数据库模型转领域实体"""
        return Task(
            id=model.id,
            message=model.message,
            workspace=model.workspace,
            status=TaskStatus(model.status),
            model=model.model,
            config=TaskConfig(
                max_turns=model.config.get("max_turns", 100),
                temperature=model.config.get("temperature", 0.7),
            ),
            current_turn=model.current_turn,
            max_turns=model.max_turns,
            result=model.result,
            error=model.error,
            cost=CostTracker(**model.cost) if model.cost else CostTracker(),
            created_at=model.created_at,
            started_at=model.started_at,
            completed_at=model.completed_at,
            agent_id=model.agent_id,
            session_id=model.session_id,
        )

    def _to_model(self, entity: Task) -> TaskModel:
        """领域实体转数据库模型"""
        return TaskModel(
            id=entity.id,
            message=entity.message,
            workspace=entity.workspace,
            status=entity.status.value,
            model=entity.model,
            config={
                "max_turns": entity.config.max_turns,
                "temperature": entity.config.temperature,
            },
            current_turn=entity.current_turn,
            max_turns=entity.max_turns,
            result=entity.result,
            error=entity.error,
            cost=entity.cost.to_dict(),
            created_at=entity.created_at,
            started_at=entity.started_at,
            completed_at=entity.completed_at,
            agent_id=entity.agent_id,
            session_id=entity.session_id,
        )
