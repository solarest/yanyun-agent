"""Repository ports used by the message use case and its isolated sub-agents."""

from dataclasses import dataclass

from src.domain.agent import IAgentRepository
from src.domain.session import ISessionMessageRepository, ISessionRepository
from src.domain.skills import ISkillRepository
from src.domain.task import ITaskRepository


@dataclass(frozen=True)
class MessageRepositories:
    agents: IAgentRepository
    sessions: ISessionRepository
    messages: ISessionMessageRepository
    tasks: ITaskRepository
    skills: ISkillRepository
