"""Session file storage service for process state persistence."""

import json
import logging
import os
from datetime import UTC, datetime
from pathlib import Path

logger = logging.getLogger(__name__)


class SessionFileStorage:
    """Manages per-task local file storage for agent execution process state.

    Directory structure:
        <base_path>/<session_id>/<task_id>/
        ├── events.jsonl
        ├── checkpoints/
        │   └── turn_NNN.json
        ├── user_msg.json
        ├── meta.json
        ├── sub_agents/
        └── tool_results/
    """

    def __init__(self, base_path: str = "storage/sessions"):
        self.base_path = Path(base_path)

    # ── task directory ──────────────────────────────────────────────

    def _session_dir(self, session_id: str, task_id: str) -> Path | None:
        if any(not part or Path(part).name != part or part == ".." for part in (session_id, task_id)):
            return None
        session_dir = self.base_path / session_id
        return None if session_dir.is_symlink() else session_dir

    def prepare_event_dir(self, session_id: str, task_id: str) -> Path | None:
        """Open the event log when the task's producer starts it."""
        session_dir = self._session_dir(session_id, task_id)
        if session_dir is None:
            return None
        directory = session_dir / task_id
        if directory.is_symlink() or (directory / "events.jsonl").is_symlink():
            return None
        return self.create_task_dir(session_id, task_id)

    def find_task_dir(
        self, session_id: str, task_id: str, *, artifact: str = "events.jsonl",
    ) -> Path | None:
        """Locate a task by its existing artifact, including nested sub-agents."""
        session_dir = self._session_dir(session_id, task_id)
        if session_dir is None or Path(artifact).name != artifact:
            return None
        groups = [session_dir]
        while groups:
            group = groups.pop()
            directory = group / task_id
            file = directory / artifact
            if not directory.is_symlink() and not file.is_symlink() and file.is_file():
                return directory
            for nested in group.glob("*/sub_agents"):
                if not nested.is_symlink() and not nested.parent.is_symlink() and nested.is_dir():
                    groups.append(nested)
        return None

    def create_task_dir(self, session_id: str, task_id: str) -> Path:
        """Create the task directory structure. Idempotent."""
        task_dir = self.base_path / session_id / task_id
        task_dir.mkdir(parents=True, exist_ok=True)

        (task_dir / "checkpoints").mkdir(exist_ok=True)
        (task_dir / "sub_agents").mkdir(exist_ok=True)
        (task_dir / "tool_results").mkdir(exist_ok=True)

        # events.jsonl — touch if missing
        events_path = task_dir / "events.jsonl"
        if not events_path.exists():
            events_path.touch()

        # meta.json — write if missing (don't overwrite)
        meta_path = task_dir / "meta.json"
        if not meta_path.exists():
            meta = {
                "session_id": session_id,
                "task_id": task_id,
                "created_at": datetime.now(UTC).isoformat(),
            }
            meta_path.write_text(json.dumps(meta, indent=2))

        return task_dir

    # ── events ──────────────────────────────────────────────────────

    def append_event(self, task_dir: Path, event: dict) -> None:
        """Append an event dict as a JSON line to events.jsonl."""
        event_with_ts = {**event, "timestamp": datetime.now(UTC).isoformat()}
        line = json.dumps(event_with_ts, ensure_ascii=False).encode("utf-8") + b"\n"
        with (task_dir / "events.jsonl").open("a+b") as stream:
            if stream.tell():
                stream.seek(-1, os.SEEK_END)
                if stream.read(1) != b"\n":
                    # Keep the original bytes even when a crash interrupted the previous line.
                    line = b"\n" + line
            stream.write(line)

    def read_events(
        self, task_dir: Path, last_event_id: int | None = None
    ) -> list[dict]:
        """Read events from events.jsonl, optionally after a given seq number."""
        events_path = task_dir / "events.jsonl"
        if not events_path.exists():
            return []

        events: list[dict] = []
        # Decode one physical line at a time. A torn UTF-8 character must not
        # keep valid neighboring records from replaying. Reading never repairs the file.
        with events_path.open("rb") as stream:
            for line_number, line in enumerate(stream, 1):
                if not line.strip():
                    continue
                try:
                    event = json.loads(line.decode("utf-8"))
                    if not isinstance(event, dict) or not isinstance(event.get("type"), str):
                        raise TypeError("invalid event type")
                    if isinstance(event.get("seq"), str):
                        event["seq"] = int(event["seq"])
                    if (
                        type(event.get("seq")) is not int
                        or not isinstance(event.get("data", {}), dict)
                        or not isinstance(event.get("timestamp", ""), str)
                    ):
                        raise TypeError("invalid event fields")
                except (TypeError, ValueError) as exc:
                    logger.warning(
                        "Skipping damaged event in %s at line %d (%s)", events_path,
                        line_number, type(exc).__name__,
                    )
                    continue
                if last_event_id is None or event["seq"] > last_event_id:
                    events.append(event)
        return events

    # ── user message ─────────────────────────────────────────────────

    def write_user_msg(self, task_dir: Path, message: dict) -> None:
        """Write user message to user_msg.json."""
        (task_dir / "user_msg.json").write_text(
            json.dumps(message, ensure_ascii=False, indent=2)
        )

    def read_user_msg(self, task_dir: Path) -> dict | None:
        """Read the deferred user message. Missing and blank files have no user record."""
        path = task_dir / "user_msg.json"
        if not path.exists():
            return None
        contents = path.read_text()
        return json.loads(contents) if contents.strip() else None

    # ── checkpoints ──────────────────────────────────────────────────

    def write_checkpoint(
        self, task_dir: Path, state: dict, turn_number: int
    ) -> Path:
        """Save an AgentState checkpoint for a given turn."""
        ckpt_dir = task_dir / "checkpoints"
        filename = f"turn_{turn_number:03d}.json"
        content = {"turn_number": turn_number, "state": state}
        ckpt_path = ckpt_dir / filename
        ckpt_path.write_text(json.dumps(content, ensure_ascii=False, indent=2))
        return ckpt_path

    def read_latest_checkpoint(self, task_dir: Path) -> dict | None:
        """Read the checkpoint with the highest turn number. Returns None if none."""
        ckpt_dir = task_dir / "checkpoints"
        files = sorted(ckpt_dir.glob("turn_*.json"))
        if not files:
            return None
        return json.loads(files[-1].read_text())

    # ── sub-agent ────────────────────────────────────────────────────

    def create_sub_agent_dir(self, parent_task_dir: Path, sub_task_id: str) -> Path:
        """Create a sub-agent directory under the parent task directory.

        Structure: <parent>/sub_agents/<sub_task_id>/
        """
        sub_dir = parent_task_dir / "sub_agents" / sub_task_id
        sub_dir.mkdir(parents=True, exist_ok=True)
        (sub_dir / "checkpoints").mkdir(exist_ok=True)
        events_path = sub_dir / "events.jsonl"
        if not events_path.exists():
            events_path.touch()
        return sub_dir

    # ── tool results ─────────────────────────────────────────────────

    def write_tool_result_file(
        self, task_dir: Path, tool_call_id: str, output: str
    ) -> Path:
        """Write complete tool output to a dedicated file. Returns the file path."""
        result_dir = task_dir / "tool_results"
        file_path = result_dir / f"{tool_call_id}.txt"
        file_path.write_text(output)
        return file_path
