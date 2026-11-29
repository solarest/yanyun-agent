"""Contracts shared by FastAPI routes and the application package's public imports."""
from src.application.agent import CreateAgentDTO as PublicCreateAgent
from src.application.agent_loop.event_dto import SSEEventDTO as LoopEvent
from src.application.dtos.agent_dto import CreateAgentDTO
from src.application.dtos.event_dto import SSEEventDTO
from src.application.dtos.session_dto import ActiveTasksResponseDTO, SessionMessageResponseDTO


def test_agent_created_via_public_import_is_accepted_by_http_contract():
    draft = PublicCreateAgent(name="Research", vibes=["Curious"])
    assert CreateAgentDTO.model_validate(draft) is draft


def test_loop_event_is_accepted_by_wire_contract_without_converting_to_dict():
    event = LoopEvent.create("task-7", 2, "tool-confirmation_required", {"command": "demo"})
    assert SSEEventDTO.model_validate(event) is event
    assert event.event_type == "tool:confirmation_required"
    assert event.data == {"command": "demo", "taskId": "task-7"}


def test_session_response_preserves_old_messages_and_ordered_segments():
    message = dict(id="m1", session_id="s1", role="assistant", content="done",
                   status="completed", created_at="2026-01-01T00:00:00")
    assert SessionMessageResponseDTO(**message).model_dump()["segments"] == []
    segments = [{"type": "thinking", "content": "reason"}, {"type": "text", "content": "done"}]
    assert SessionMessageResponseDTO(**message, segments=segments).model_dump()["segments"] == segments
    active = {"task_id": "t1", "status": "running", "message": "hello", "created_at": "2026-01-01"}
    assert ActiveTasksResponseDTO(tasks=[active]).model_dump() == {"tasks": [active]}
