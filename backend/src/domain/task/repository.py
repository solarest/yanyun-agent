"""领域层 - TaskRepository 接口"""

from abc import ABC, abstractmethod
from contextlib import asynccontextmanager
from typing import List, Optional

from src.domain.task.entity import Task


class ITaskRepository(ABC):
    """任务仓储接口"""

    @asynccontextmanager
    async def completion_scope(self, task_id, messages, sessions):
        """Read the current task and bind its terminal writes to the available repositories."""
        yield await self.get_by_id(task_id), self, messages, sessions

    @abstractmethod
    async def get_by_id(self, task_id: str) -> Optional[Task]:
        """根据 ID 获取任务"""
        pass

    @abstractmethod
    async def add(self, task: Task) -> Task:
        """添加任务"""
        pass

    @abstractmethod
    async def update(self, task: Task) -> Task:
        """更新任务"""
        pass

    @abstractmethod
    async def remove(self, task_id: str) -> bool:
        """删除任务"""
        pass

    @abstractmethod
    async def list_all(self, limit: int = 100, offset: int = 0) -> List[Task]:
        """获取任务列表"""
        pass

    @abstractmethod
    async def get_active_by_session_id(
        self, session_id: str, agent_id: str
    ) -> List[Task]:
        """获取指定 session 下所有活跃任务（用于页面刷新后恢复）"""
        pass
