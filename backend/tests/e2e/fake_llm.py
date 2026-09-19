"""A deterministic chat model that replays a scripted response queue.

Substituted for `LLMProviderImpl.create_chat_model` so E2E flows exercise the real
agent loop without network access or token spend.
"""

import asyncio
import json
from typing import Any, AsyncIterator, Iterator, Optional

from langchain_core.callbacks import CallbackManagerForLLMRun
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, AIMessageChunk, BaseMessage
from langchain_core.outputs import ChatGeneration, ChatGenerationChunk, ChatResult

_SCRIPT: list[AIMessage] = []
_DELAY_SECONDS: float = 0.0


def set_llm_delay(seconds: float) -> None:
    """Hold each LLM response for `seconds`, keeping tasks in the running state."""
    global _DELAY_SECONDS
    _DELAY_SECONDS = seconds


def clear_llm_delay() -> None:
    global _DELAY_SECONDS
    _DELAY_SECONDS = 0.0


def script_responses(messages: list[AIMessage]) -> None:
    """Replace the queue of canned responses for subsequent LLM calls."""
    _SCRIPT.clear()
    _SCRIPT.extend(messages)


def clear_script() -> None:
    _SCRIPT.clear()


def text_response(text: str) -> AIMessage:
    return AIMessage(content=text)


def tool_call_response(name: str, args: dict[str, Any], call_id: str = "call_1") -> AIMessage:
    return AIMessage(
        content="",
        tool_calls=[{"name": name, "args": args, "id": call_id, "type": "tool_call"}],
    )


def _next_response() -> AIMessage:
    if _SCRIPT:
        return _SCRIPT.pop(0)
    return AIMessage(content="Task complete.")


class ScriptedChatModel(BaseChatModel):
    """Fake chat model. Streaming replays the script; `bind_tools` marks loop models.

    The agent loop always binds tools (the registry auto-registers the builtin tools),
    while `SessionTitleGenerator` never does. That difference is how we keep title
    generation from draining the script meant for the loop.
    """

    tools_bound: bool = False

    @property
    def _llm_type(self) -> str:
        return "scripted-fake"

    def bind_tools(self, tools: Any, **kwargs: Any) -> "ScriptedChatModel":
        self.tools_bound = True
        return self

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: Optional[list[str]] = None,
        run_manager: Optional[CallbackManagerForLLMRun] = None,
        **kwargs: Any,
    ) -> ChatResult:
        return ChatResult(generations=[ChatGeneration(message=self._next_message())])

    def _stream(
        self,
        messages: list[BaseMessage],
        stop: Optional[list[str]] = None,
        run_manager: Optional[CallbackManagerForLLMRun] = None,
        **kwargs: Any,
    ) -> Iterator[ChatGenerationChunk]:
        yield from _to_chunks(self._next_message())

    async def _astream(
        self,
        messages: list[BaseMessage],
        stop: Optional[list[str]] = None,
        run_manager: Optional[CallbackManagerForLLMRun] = None,
        **kwargs: Any,
    ) -> AsyncIterator[ChatGenerationChunk]:
        if _DELAY_SECONDS:
            await asyncio.sleep(_DELAY_SECONDS)
        for chunk in _to_chunks(self._next_message()):
            yield chunk

    def _next_message(self) -> AIMessage:
        if not self.tools_bound:
            return AIMessage(content="E2E Session Title")
        return _next_response()


def _to_chunks(message: AIMessage) -> list[ChatGenerationChunk]:
    pieces: list[AIMessageChunk] = []

    if message.content:
        text = str(message.content)
        mid = max(1, len(text) // 2)
        pieces.append(AIMessageChunk(content=text[:mid]))
        pieces.append(AIMessageChunk(content=text[mid:]))

    for index, call in enumerate(message.tool_calls or []):
        pieces.append(
            AIMessageChunk(
                content="",
                tool_call_chunks=[
                    {
                        "name": call["name"],
                        "args": json.dumps(call["args"]),
                        "id": call["id"],
                        "index": index,
                    }
                ],
            )
        )

    if not pieces:
        pieces = [AIMessageChunk(content="")]

    return [ChatGenerationChunk(message=piece) for piece in pieces]
