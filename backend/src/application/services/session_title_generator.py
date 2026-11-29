"""应用层 - 会话标题生成服务

使用 LLM 为会话自动生成简洁标题。
"""

import logging
from typing import Optional

from src.domain.interfaces.llm_provider import ILLMProvider
from src.domain.session.entity import Session
from src.domain.repositories.session_repository import ISessionRepository

logger = logging.getLogger(__name__)


class SessionTitleGenerator:
    """使用 LLM 自动生成会话标题。

    在用户发送首条消息时异步调用，不阻塞主流程。
    如果 LLM 生成失败，降级为截取用户消息前段作为标题。
    """

    def __init__(
        self,
        llm_provider: Optional[ILLMProvider],
        session_repo: ISessionRepository,
    ):
        self.llm_provider = llm_provider
        self.session_repo = session_repo

    async def generate(self, session_id: str, user_message: str) -> None:
        """使用 LLM 生成会话标题。

        Args:
            session_id: 会话 ID
            user_message: 用户的第一条消息
        """
        try:
            from langchain_core.prompts import PromptTemplate

            if not self.llm_provider:
                logger.warning(
                    "LLM Provider not configured, skipping title generation")
                return

            # 创建 LLM 实例（不绑定工具）
            llm = self.llm_provider.create_chat_model()

            # 构建提示词
            prompt = PromptTemplate.from_template(
                "Generate a concise session title based on the user's message "
                "(max 15 Chinese characters or 30 English characters).\n"
                "Rules:\n"
                "1. Accurately summarize the user's core need or intent\n"
                "2. Keep it concise, suitable as a session list display title\n"
                "3. Follow the user's language: if the user writes in Chinese, "
                "respond in Chinese; if in English, respond in English\n"
                "4. Return only the title text, no explanations or extra content\n\n"
                "User message: {message}\n\n"
                "Title:"
            )

            # 调用 LLM
            # 限制输入长度
            response = await llm.ainvoke(prompt.format(message=user_message[:500]))

            # 提取标题（去除前后空白和可能的引号）
            title = response.content.strip().strip('"').strip("'")

            # 限制标题长度
            if len(title) > 30:
                title = title[:30].rstrip()

        except Exception as e:
            logger.exception("Failed to generate session title: %s", e)
            title = Session.title_from_message(user_message)

        if await self.session_repo.set_generated_title(session_id, title):
            logger.info("Generated session title: %s", title)
