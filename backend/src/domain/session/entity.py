"""领域层 - Session 实体

会话容器，属于某个 Agent，包含多轮消息。
"""

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum

from src.domain.entities.base import Entity


class SessionStatus(str, Enum):
    ACTIVE = "active"
    ARCHIVED = "archived"


@dataclass
class Session(Entity):
    """Agent 会话实体"""

    agent_id: str = ""
    title: str = ""
    status: SessionStatus = SessionStatus.ACTIVE
    message_count: int = 0
    last_message_preview: str = ""
    created_at: datetime = field(default_factory=datetime.now)
    updated_at: datetime | None = None

    @staticmethod
    def message_preview(content: str) -> str:
        return content[:100] if content else ""

    @staticmethod
    def title_from_message(first_message: str) -> str:
        title = first_message[:50].strip()
        return title + "..." if len(first_message) > 50 else title

    def update_metadata(self, content: str, *, message_time: datetime | None = None) -> None:
        """Count this message, preserving a later visible preview during history recovery."""
        self.message_count += 1
        if message_time is not None and self.updated_at is not None and message_time < self.updated_at:
            return
        self.last_message_preview = self.message_preview(content)
        self.updated_at = message_time or datetime.now()

    def auto_title(self, first_message: str) -> None:
        """从首条消息自动生成标题"""
        if not self.title:
            self.title = self.title_from_message(first_message)

    def archive(self) -> None:
        """归档会话"""
        self.status = SessionStatus.ARCHIVED
        self.updated_at = datetime.now()

    @classmethod
    def create(cls, agent_id: str, title: str = "") -> "Session":
        """创建新会话（工厂方法）"""
        return cls(
            agent_id=agent_id,
            title=title,
            status=SessionStatus.ACTIVE,
        )
