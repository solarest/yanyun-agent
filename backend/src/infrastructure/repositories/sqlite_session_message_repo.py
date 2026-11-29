"""基础设施层 - SessionMessageRepository SQLite 实现"""

from collections.abc import Callable
from typing import List, Optional

from sqlalchemy import delete, literal, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.domain.aggregates.session.session_message import (
    MessageStatus,
    SessionMessage,
    SessionMessageRole,
)
from src.domain.repositories.session_message_repository import (
    ISessionMessageRepository,
)
from src.infrastructure.database.models.agent_model import SessionMessageModel


class SQLiteSessionMessageRepository(ISessionMessageRepository):
    """SQLite 会话消息仓储实现"""

    def __init__(self, session: AsyncSession):
        self.session = session

    async def get_by_id(self, message_id: str) -> Optional[SessionMessage]:
        result = await self.session.execute(
            select(SessionMessageModel).where(SessionMessageModel.id == message_id)
        )
        model = result.scalar_one_or_none()
        if not model:
            return None
        return self._to_entity(model)

    async def add(self, entity: SessionMessage) -> SessionMessage:
        model = SessionMessageModel(**self._column_values(entity))
        self.session.add(model)
        await self.session.commit()
        await self.session.refresh(model)
        return self._to_entity(model)

    async def save_turn(self, user: SessionMessage, assistant: SessionMessage) -> SessionMessage:
        """Persist one deferred user/assistant pair, including retries of older task rows."""
        return await self.save_reply_with_artifacts(user, assistant)

    async def save_assistant(self, assistant: SessionMessage) -> SessionMessage:
        return await self.save_reply_with_artifacts(None, assistant)

    async def save_reply_with_artifacts(
        self, user: SessionMessage | None, assistant: SessionMessage,
        write_artifacts: Callable[[], None] | None = None,
    ) -> SessionMessage:
        if assistant.role != SessionMessageRole.ASSISTANT or not assistant.task_id:
            raise ValueError("A terminal assistant message must belong to a task")
        if user is not None and (
            user.role != SessionMessageRole.USER
            or (user.session_id, user.task_id) != (assistant.session_id, assistant.task_id)
        ):
            raise ValueError("A message pair must belong to the same session and task")
        first = user or assistant
        table = SessionMessageModel.__table__
        turn = (table.c.session_id == assistant.session_id, table.c.task_id == assistant.task_id)
        role_exists = select(table.c.id).where(*turn, table.c.role == first.role.value).exists()
        values = self._column_values(first)
        # INSERT ... SELECT ... WHERE NOT EXISTS acquires SQLite's writer lock
        # before checking the old rows. Concurrent finalizers then see the first commit.
        candidate = select(
            *(literal(value, type_=table.c[name].type) for name, value in values.items())
        ).where(~role_exists)
        try:
            first_insert = await self.session.execute(table.insert().from_select(list(values), candidate))
            inserted_assistant = user is None and first_insert.rowcount == 1
            stored = await self.session.scalar(
                select(SessionMessageModel)
                .where(*turn, table.c.role == assistant.role.value)
                .order_by(table.c.created_at, table.c.id)
                .limit(1)
            )
            if stored is None:
                stored = SessionMessageModel(**self._column_values(assistant))
                self.session.add(stored)
                await self.session.flush()
                inserted_assistant = True
            saved = self._to_entity(stored)
            if inserted_assistant and write_artifacts is not None:
                # The writer lock selects the owner before touching its public file names.
                write_artifacts()
            await self.session.commit()
            return saved
        except BaseException:
            await self.session.rollback()
            raise

    async def update(self, entity: SessionMessage) -> SessionMessage:
        result = await self.session.execute(
            select(SessionMessageModel).where(SessionMessageModel.id == entity.id)
        )
        model = result.scalar_one_or_none()
        if not model:
            raise ValueError(f"SessionMessage {entity.id} not found")

        model.content = entity.content
        model.thinking_content = entity.thinking_content
        model.tool_calls = entity.tool_calls
        model.tool_results = entity.tool_results
        model.segments = entity.segments
        model.status = entity.status.value
        model.error = entity.error
        model.cost = entity.cost
        model.task_id = entity.task_id

        await self.session.commit()
        await self.session.refresh(model)
        return self._to_entity(model)

    async def list_by_session(
        self, session_id: str, limit: int = 50, offset: int = 0
    ) -> List[SessionMessage]:
        result = await self.session.execute(
            select(SessionMessageModel)
            .where(SessionMessageModel.session_id == session_id)
            .order_by(SessionMessageModel.created_at.asc())
            .limit(limit)
            .offset(offset)
        )
        models = result.scalars().all()
        return [self._to_entity(m) for m in models]

    async def remove_by_session(self, session_id: str) -> int:
        result = await self.session.execute(
            delete(SessionMessageModel).where(SessionMessageModel.session_id == session_id)
        )
        await self.session.commit()
        return result.rowcount

    def _to_entity(self, model: SessionMessageModel) -> SessionMessage:
        return SessionMessage(
            id=model.id,
            session_id=model.session_id,
            task_id=model.task_id,
            role=SessionMessageRole(model.role),
            content=model.content,
            thinking_content=model.thinking_content or "",
            has_thinking=bool(model.thinking_content),
            tool_calls=model.tool_calls or [],
            tool_results=model.tool_results or [],
            segments=model.segments or [],
            status=MessageStatus(model.status),
            error=model.error,
            cost=model.cost or {},
            created_at=model.created_at,
        )

    @staticmethod
    def _column_values(entity: SessionMessage) -> dict:
        return {
            "id": entity.id,
            "session_id": entity.session_id,
            "task_id": entity.task_id,
            "role": entity.role.value,
            "content": entity.content,
            "thinking_content": entity.thinking_content,
            "tool_calls": entity.tool_calls,
            "tool_results": entity.tool_results,
            "segments": entity.segments,
            "status": entity.status.value,
            "error": entity.error,
            "cost": entity.cost,
            "created_at": entity.created_at,
        }
