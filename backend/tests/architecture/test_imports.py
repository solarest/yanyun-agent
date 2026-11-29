"""Executable import boundaries for the domain, persistence, and workflow."""
from graphlib import TopologicalSorter

import pytest

from scripts.import_graph import import_graph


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


@pytest.mark.parametrize("package", ["src.infrastructure.database", "src.infrastructure.agent"])
def test_runtime_package_imports_are_acyclic(graph, package):
    modules = {module for module in graph if module == package or module.startswith(package + ".")}
    # prepare() raises CycleError with the import chain, including local imports.
    TopologicalSorter({module: graph[module] & modules for module in modules}).prepare()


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
