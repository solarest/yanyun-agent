"""Executable import boundaries for the domain, persistence, and workflow."""
import subprocess
import sys
from graphlib import TopologicalSorter

import pytest

from scripts.import_graph import SOURCE, import_graph


@pytest.fixture(scope="module")
def graph():
    return import_graph()


def test_domain_stays_independent_of_the_outer_layers(graph):
    violations = [
        (module, dependency)
        for module, dependencies in graph.items() if module == "src.domain" or module.startswith("src.domain.")
        for dependency in dependencies
        if dependency.startswith(("src.application", "src.infrastructure", "src.presentation"))
    ]
    assert not violations, sorted(violations)


def test_infrastructure_never_imports_presentation(graph):
    edges = [
        (module, dependency)
        for module, dependencies in graph.items()
        if module.startswith("src.infrastructure.")
        for dependency in dependencies
        if dependency == "src.presentation" or dependency.startswith("src.presentation.")
    ]
    assert not edges, sorted(edges)


def test_team_execution_uses_injected_repositories(graph):
    dependencies = graph["src.application.team.execution"]
    assert not any(name.startswith("src.infrastructure.repositories") for name in dependencies)


def test_all_runtime_imports_are_acyclic(graph):
    # CycleError includes a full path through the modules, including function-local imports.
    TopologicalSorter(graph).prepare()


def test_sub_agent_scope_cannot_reach_the_use_case_or_runner(graph):
    pending = ["src.application.tools.sub_agent_runtime"]
    reached = set()
    while pending:
        module = pending.pop()
        if module not in reached:
            reached.add(module)
            pending.extend(graph[module])
    assert not reached.intersection({
        "src.application.agent_loop.send_message", "src.application.services.agent_loop_runner",
    })
    assert not any(module.startswith("src.presentation.") for module in reached)


def test_runner_can_be_imported_before_the_message_use_case():
    subprocess.run(
        [sys.executable, "-B", "-c", "from src.application.services.agent_loop_runner import AgentLoopRunner"],
        cwd=SOURCE.parent, check=True, capture_output=True, text=True,
    )


def test_graph_resolves_namespaces_and_relative_runtime_imports(tmp_path):
    source = tmp_path / "src"
    modules = {
        "domain/__init__.py": "from ..presentation import client",
        "domain/entity.py": (
            "from typing import TYPE_CHECKING\n"
            "if TYPE_CHECKING:\n    from ..application import hints\n"
            "def read():\n    from ..infrastructure import storage"
        ),
        "presentation/client.py": "",
        "application/hints.py": "",
        "infrastructure/storage/record.py": "",
    }
    for name, body in modules.items():
        path = source / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body, encoding="utf-8")

    graph = import_graph(source)
    assert graph["src.domain"] == {"src.presentation", "src.presentation.client"}
    assert graph["src.domain.entity"] == {"src.infrastructure", "src.infrastructure.storage"}
