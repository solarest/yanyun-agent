"""应用层 - 任务完成处理服务

处理 Agent Loop 终态结果：持久化消息、更新 Task 状态、发射 SSE 事件、发布领域事件。
"""

import logging
from contextlib import asynccontextmanager, nullcontext
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Optional

from src.domain.aggregates.session.session_message import (
    MessageStatus,
    SessionMessage,
    SessionMessageRole,
)
from src.domain.aggregates.task.task import Task, TaskStatus
from src.domain.entities.event_types import AgentEventType
from src.domain.events.task_events import TaskCompleted, TaskFailed
from src.domain.repositories.event_publisher import IEventPublisher
from src.domain.repositories.session_message_repository import (
    ISessionMessageRepository,
)
from src.domain.repositories.session_repository import ISessionRepository
from src.domain.repositories.task_repository import ITaskRepository
from src.domain.services import IEventEmitter
from src.domain.services.message_content import MessageContentService
from src.domain.services.tool_output_limits import (
    MAX_TOOL_OUTPUT_SIZE,
    truncate_tool_output,
    truncate_tool_output_for_db,
)

logger = logging.getLogger(__name__)


def _copy_terminal(source: Task, target: Task) -> None:
    target.status = source.status
    target.result = source.result
    target.error = source.error
    target.current_turn = source.current_turn
    target.completed_at = source.completed_at


@asynccontextmanager
async def _pending_completion(task, tasks, messages=None, sessions=None):
    scope = (
        tasks.completion_scope(task.id, messages, sessions)
        if isinstance(tasks, ITaskRepository)
        else nullcontext((None, tasks, messages, sessions))
    )
    async with scope as (current, tasks, messages, sessions):
        if current and current.status in (TaskStatus.COMPLETED, TaskStatus.FAILED, TaskStatus.CANCELLED):
            _copy_terminal(current, task)
            yield None
        else:
            yield current or task, tasks, messages, sessions


class TaskCompletionService:
    """处理 Agent Loop 执行完毕后的终态结果。

    负责：
    1. 解析 LangGraph 执行结果（消息、工具调用/结果、thinking_text）
    2. 保存 assistant SessionMessage
    3. 更新 Task 状态（COMPLETED / FAILED）
    4. 更新 Session 元数据
    5. 发射 SSE 事件（phase_changed, session:message:saved, task:completed/failed）
    6. 发布领域事件（TaskCompleted / TaskFailed）
    """

    def __init__(
        self,
        message_repo: Optional[ISessionMessageRepository],
        task_repo: Optional[ITaskRepository] = None,
        session_repo: Optional[ISessionRepository] = None,
        event_publisher: Optional[IEventPublisher] = None,
        file_storage=None,
    ):
        self.message_repo = message_repo
        self.task_repo = task_repo
        self.session_repo = session_repo
        self.event_publisher = event_publisher
        self._file_storage = file_storage

    def with_repositories(self, messages, tasks, sessions) -> "TaskCompletionService":
        """Bind the same notifications and file storage to a different database scope."""
        return TaskCompletionService(messages, tasks, sessions, self.event_publisher, self._file_storage)

    async def finalize(
        self,
        *,
        task: Task,
        session_id: str,
        result: Dict[str, Any],
        event_emitter: Optional[IEventEmitter] = None,
        persist_session_messages: bool = True,
        task_dir=None,
    ) -> None:
        """处理终态结果。

        Args:
            task: Task 实体
            session_id: Session ID
            result: LangGraph 执行结果
            event_emitter: 事件发射器
            persist_session_messages: 是否持久化会话消息（sub-agent 模式为 False）
            task_dir: 本地文件存储目录（可选，用于读取延迟写入的用户消息）
        """
        async with _pending_completion(task, self.task_repo, self.message_repo, self.session_repo) as repos:
            if repos is None:
                return
            active, tasks, messages, sessions = repos
            pending = replace(active)
            writer = self.with_repositories(messages, tasks, sessions)
            assistant_msg = await writer._persist_result(
                pending, session_id, result, persist_session_messages, task_dir,
            )
        if self.task_repo:
            _copy_terminal(pending, task)

        if event_emitter:
            await event_emitter.emit_phase_changed(
                task.id,
                "failed" if pending.status is TaskStatus.FAILED else "complete",
                result.get("phase", "thinking"),
                pending.current_turn,
            )
            if assistant_msg is not None:
                await event_emitter.emit(
                    task.id,
                    AgentEventType.SESSION_MESSAGE_SAVED,
                    self._build_message_event_payload(assistant_msg),
                )
            if pending.status is TaskStatus.FAILED:
                await event_emitter.emit(task.id, AgentEventType.TASK_FAILED, {"error": pending.error})
            else:
                await event_emitter.emit(task.id, AgentEventType.TASK_COMPLETED, {"result": pending.result})

            if self.event_publisher:
                notification = (
                    TaskFailed(task_id=task.id, error=pending.error, failed_at=pending.completed_at)
                    if pending.status is TaskStatus.FAILED
                    else TaskCompleted(
                        task_id=task.id, result=pending.result or "", completed_at=pending.completed_at,
                    )
                )
                try:
                    await self.event_publisher.publish(notification)
                except Exception:
                    # The task and its public terminal event have already been committed.
                    logger.exception("Failed to publish terminal notification for task %s", task.id)

    async def _persist_result(
        self, task: Task, session_id: str, result: Dict[str, Any],
        persist_session_messages: bool, task_dir: Path | None,
    ) -> SessionMessage | None:
        final_result = result.get("final_result")
        error = result.get("error")
        failed = bool(error)
        completed_at = None
        final_turn = result.get("current_turn", task.current_turn)

        # 状态 messages 以历史消息为种子，task_start_message_count 记录种子
        # 边界；统计本轮产出（正文、工具调用、segments）时必须按边界切片，
        # 否则历史内容会逐轮回灌进存库正文（雪球式累积）。
        all_messages = list(result.get("messages", []))
        start_count = result.get("task_start_message_count") or 0
        turn_messages = (
            all_messages[start_count:]
            if isinstance(start_count, int) and 0 <= start_count <= len(all_messages)
            else all_messages
        )

        all_tool_calls = []
        all_tool_results = []
        for msg in turn_messages:
            tc = None
            if isinstance(msg, dict):
                tc = msg.get("tool_calls")
            elif hasattr(msg, "tool_calls"):
                tc = msg.tool_calls
            if tc:
                for t in tc:
                    if isinstance(t, dict):
                        all_tool_calls.append(
                            {"name": t.get("name", ""), "args": t.get(
                                "args", {}), "id": t.get("id", "")}
                        )
                    else:
                        all_tool_calls.append(
                            {
                                "name": getattr(t, "name", ""),
                                "args": getattr(t, "args", {}) or {},
                                "id": getattr(t, "id", ""),
                            }
                        )

        # 分离 clarify 输出与普通工具结果：
        # - clarify 的输出作为 assistant 正文呈现给用户，不进入 tool_results
        # - 其他工具正常收集到 all_tool_results
        clarify_outputs: list[str] = []
        full_outputs: dict[str, str] = {}
        for tool_call_id, tool_result in (result.get("tool_results") or {}).items():
            output = MessageContentService.extract_tool_output(tool_result)
            if tool_result.get("tool_name") == "clarify":
                if output:
                    clarify_outputs.append(output)
                continue
            # Three-path truncation for tool outputs:
            # 1. SSE live push → already truncated by tool_execute_node
            # 2. events.jsonl → matches SSE (truncated)
            # 3. DB tool_results → truncate + file_ref + write full file
            if (
                output
                and len(output) > MAX_TOOL_OUTPUT_SIZE
                and self._file_storage
                and task_dir is not None
            ):
                file_ref = f"tool_results/{tool_call_id}.txt"
                full_outputs[tool_call_id] = output
            else:
                file_ref = None

            db_result = truncate_tool_output_for_db(output, ref=file_ref)
            all_tool_results.append(
                {
                    "tool_name": tool_result.get("tool_name", ""),
                    "id": tool_call_id,
                    "status": tool_result.get("status", "success"),
                    "result": db_result["result"],
                    **({"full_result_ref": db_result["full_result_ref"]}
                       if "full_result_ref" in db_result else {}),
                }
            )

        def write_full_outputs() -> None:
            for call_id, content in full_outputs.items():
                self._file_storage.write_tool_result_file(task_dir, call_id, content)

        # 计算 assistant 正文：
        # 1. 如果有 clarify 输出，直接使用 clarify 输出
        # 2. 否则用终态输出 (final_result 或 error)
        # 3. 最后回退到拼接所有 AI 消息内容 (修复多轮 ReAct 正文截断问题)
        if clarify_outputs:
            assistant_content = "\n\n".join(clarify_outputs)
        else:
            assistant_content = (
                final_result
                or error
                or MessageContentService.extract_all_llm_content(turn_messages)
            )
        terminal_result = final_result or assistant_content

        thinking_text = result.get("thinking_text", "")

        # 重建时间线 segments（保持与 SSE 流式运行时一致的展示顺序）
        segments = self._build_segments(
            turn_messages,
            thinking_text,
            all_tool_results,
        )

        assistant_msg: Optional[SessionMessage] = None
        if persist_session_messages:
            if self.message_repo is None:
                raise ValueError("Persisting a chat turn requires a session message repository")
            user_msg = None
            if self._file_storage and task_dir is not None:
                user_msg_data = self._file_storage.read_user_msg(task_dir)
                if user_msg_data:
                    user_msg = SessionMessage(
                        session_id=session_id,
                        task_id=task.id,
                        role=SessionMessageRole.USER,
                        content=user_msg_data.get("content", ""),
                        created_at=task.created_at,
                    )
                    # Older user_msg.json files contain only the message content and scope.
                    if user_msg_data.get("id"):
                        user_msg.id = user_msg_data["id"]
                    if user_msg_data.get("created_at"):
                        user_msg.created_at = datetime.fromisoformat(user_msg_data["created_at"])

            assistant_msg = SessionMessage(
                session_id=session_id,
                task_id=task.id,
                role=SessionMessageRole.ASSISTANT,
                content=assistant_content,
                thinking_content=thinking_text,
                has_thinking=bool(thinking_text),
                tool_calls=all_tool_calls,
                tool_results=all_tool_results,
                segments=segments,
                status=MessageStatus.ERROR if error else MessageStatus.COMPLETED,
                error=error,
            )
            proposed_id = assistant_msg.id
            if isinstance(self.message_repo, ISessionMessageRepository):
                assistant_msg = await self.message_repo.save_reply_with_artifacts(
                    user_msg, assistant_msg, write_full_outputs,
                )
            else:
                if user_msg is not None:
                    assistant_msg = await self.message_repo.save_turn(user_msg, assistant_msg)
                else:
                    assistant_msg = await self.message_repo.add(assistant_msg)
                if assistant_msg.id == proposed_id:
                    write_full_outputs()
            if assistant_msg.id != proposed_id:
                # An older writer may have committed the reply before it updated the task.
                assistant_content = assistant_msg.content
                terminal_result = assistant_content
                failed = assistant_msg.status is MessageStatus.ERROR
                error = (assistant_msg.error or assistant_content) if failed else None
                completed_at = assistant_msg.created_at
                final_turn = task.current_turn
        else:
            write_full_outputs()

        task.status = TaskStatus.FAILED if failed else TaskStatus.COMPLETED
        task.current_turn = final_turn
        task.completed_at = completed_at or datetime.now()
        task.result = None if failed else terminal_result
        task.error = error
        if self.task_repo:
            await self.task_repo.update(task)

        if assistant_msg is not None and self.session_repo:
            await self.session_repo.record_message(
                session_id, assistant_msg.content, message_time=assistant_msg.created_at,
            )

        return assistant_msg

    @staticmethod
    def _build_message_event_payload(message: SessionMessage) -> Dict[str, Any]:
        """构建 session:message:saved 事件载荷。"""
        return {
            "message": {
                "id": message.id,
                "session_id": message.session_id,
                "task_id": message.task_id,
                "role": message.role.value,
                "content": message.content,
                "thinking_content": message.thinking_content,
                "has_thinking": message.has_thinking,
                "tool_calls": message.tool_calls,
                "tool_results": message.tool_results,
                "segments": message.segments,
                "status": message.status.value,
                "error": message.error,
                "cost": message.cost,
                "created_at": message.created_at.isoformat(),
            }
        }

    @staticmethod
    def _get_message_kind(msg) -> str:
        """将 LangGraph 消息统一分类为消息类型。

        返回: "ai" | "human" | "system" | "tool" | "unknown"

        同时支持 dict 格式和 LangChain Message 对象格式。
        """
        # ── dict 格式 ──
        if isinstance(msg, dict):
            role = msg.get("role", "")
            if msg.get("tool_calls") or role == "assistant":
                return "ai"
            if role == "user" or role == "human":
                return "human"
            if role == "system":
                return "system"
            if role == "tool":
                return "tool"
            return "unknown"

        # ── LangChain Message 对象 ──
        msg_type = type(msg).__name__
        if msg_type in ("AIMessage", "AIMessageChunk"):
            return "ai"
        if msg_type == "HumanMessage":
            return "human"
        if msg_type == "SystemMessage":
            return "system"
        if msg_type in ("ToolMessage", "FunctionMessage"):
            return "tool"
        return "unknown"

    @staticmethod
    def _build_segments(
        messages: list,
        thinking_text: str,
        all_tool_results: list,
    ) -> list:
        """从 LangGraph 消息列表重建时间线 segments。

        按照 SSE 流式运行时的事件顺序重建 segments：
        thinking → text → tool → text → tool → ...

        跳过 HumanMessage / SystemMessage / ToolMessage（工具结果已通过
        all_tool_results 关联到对应的 tool_call segment）。
        """
        segments: list = []

        # 1. thinking 放在最前面（所有回合的思考内容）
        if thinking_text:
            segments.append({"type": "thinking", "content": thinking_text})

        # 2. 按 messages 顺序遍历，交替插入 text + tool segments
        for msg in messages:
            kind = TaskCompletionService._get_message_kind(msg)
            if kind in ("human", "system", "tool", "unknown"):
                continue

            # AI message: extract content and tool_calls
            if isinstance(msg, dict):
                content = msg.get("content", "") or ""
                tool_calls = msg.get("tool_calls") or []
            else:
                content = getattr(msg, "content", "") or ""
                tool_calls = getattr(msg, "tool_calls", None) or []

            if content and isinstance(content, str) and content.strip():
                segments.append({"type": "text", "content": content.strip()})

            for tc in tool_calls:
                tc_dict = tc if isinstance(tc, dict) else {
                    "id": getattr(tc, "id", ""),
                    "name": getattr(tc, "name", ""),
                    "args": getattr(tc, "args", {}) or {},
                }
                tc_id = tc_dict.get("id", "")
                tc_name = tc_dict.get("name", "")

                # 跳过空 ID 的工具调用（损坏数据）
                if not tc_id:
                    logger.warning(
                        "Skipping tool_call '%s' with empty id", tc_name
                    )
                    continue

                tc_args = tc_dict.get("args", {})

                # 查找匹配的 tool result
                matched = None
                for tr in all_tool_results:
                    if tr.get("id") == tc_id:
                        matched = tr
                        break

                segments.append({
                    "type": "tool",
                    "content": tc_name,
                    "toolInput": tc_args,
                    "toolCallId": tc_id,
                    "toolStatus": matched["status"] if matched else "success",
                    "toolResult": matched["result"] if matched else "",
                })

        return segments


async def _finish_interruption(task_repo, task: Task, status: TaskStatus, error: str) -> bool:
    async with _pending_completion(task, task_repo) as repos:
        if repos is None:
            return False
        active, tasks, _, _ = repos
        if tasks:
            active.status = status
            active.completed_at = datetime.now()
            active.error = error
            await tasks.update(active)
    if tasks:
        _copy_terminal(active, task)
    return True


async def cancel_execution(
    task_repo: Optional[ITaskRepository], task: Task, event_emitter: Optional[IEventEmitter],
) -> None:
    """处理 agent loop 取消"""
    logger.info("Agent loop cancelled for task %s", task.id)
    if not await _finish_interruption(task_repo, task, TaskStatus.CANCELLED, "cancelled"):
        return
    if event_emitter:
        await event_emitter.emit_phase_changed(
            task.id,
            "cancelled",
            "thinking",
            task.current_turn,
        )
        await event_emitter.emit(
            task.id, AgentEventType.TASK_CANCELLED, {}
        )


async def fail_execution(
    task_repo: Optional[ITaskRepository], task: Task, error: Exception, event_emitter: Optional[IEventEmitter],
) -> None:
    """处理 agent loop 失败"""
    logger.exception("Agent loop failed for task %s: %s", task.id, error)
    try:
        if not await _finish_interruption(task_repo, task, TaskStatus.FAILED, str(error)):
            return
    except Exception:
        # A storage failure must still release a client waiting on this live run.
        logger.exception("Failed to persist FAILED status for task %s", task.id)
    if event_emitter:
        await event_emitter.emit_phase_changed(
            task.id,
            "failed",
            "thinking",
            task.current_turn,
        )
        await event_emitter.emit(
            task.id, AgentEventType.TASK_FAILED, {"error": str(error)}
        )
