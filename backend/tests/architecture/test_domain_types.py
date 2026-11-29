"""Task and session contracts have one definition throughout the domain."""

import ast
import inspect
from pathlib import Path

from scripts.import_graph import SOURCE
from src.domain.events import SessionStarted, TaskCompleted, TaskCreated, TaskFailed
from src.domain.task import CostTracker


def test_task_and_session_contract_types_have_one_owner():
    public = [SessionStarted, TaskCreated, TaskCompleted, TaskFailed, CostTracker]
    expected = {cls.__name__: [Path(inspect.getfile(cls)).resolve()] for cls in public}
    definitions = {name: [] for name in expected}
    for path in sorted((SOURCE / "domain").rglob("*.py")):
        for node in ast.parse(path.read_text(encoding="utf-8")).body:
            if isinstance(node, ast.ClassDef) and node.name in definitions:
                definitions[node.name].append(path)
    assert definitions == expected
