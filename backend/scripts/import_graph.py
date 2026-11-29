"""Print the backend's explicit runtime imports as a Graphviz dependency graph.

Run "python scripts/import_graph.py" inside backend. Function-local imports
count as runtime dependencies. Imports guarded by TYPE_CHECKING do not.
"""
import ast
from collections.abc import Iterator
from importlib.util import resolve_name
from pathlib import Path

SOURCE = Path(__file__).resolve().parents[1] / "src"


def runtime_imports(node: ast.AST) -> Iterator[ast.Import | ast.ImportFrom]:
    if isinstance(node, (ast.Import, ast.ImportFrom)):
        yield node
        return
    children = ast.iter_child_nodes(node)
    if isinstance(node, ast.If) and ast.unparse(node.test) in {"TYPE_CHECKING", "typing.TYPE_CHECKING"}:
        children = iter(node.orelse)
    for child in children:
        yield from runtime_imports(child)


def import_graph(source: Path = SOURCE) -> dict[str, set[str]]:
    files = {}
    for path in source.rglob("*.py"):
        stem = path.parent if path.name == "__init__.py" else path.with_suffix("")
        files[".".join(stem.relative_to(source.parent).parts)] = path

    # Namespace packages have no __init__.py but can be imported directly.
    known = set(files)
    for name in files:
        while "." in name:
            name = name.rpartition(".")[0]
            known.add(name)

    graph = {name: set() for name in known}
    for module, path in files.items():
        package = module if path.name == "__init__.py" else module.rpartition(".")[0]
        dependencies = set()
        for node in runtime_imports(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import):
                dependencies.update(alias.name for alias in node.names)
            else:
                base = resolve_name("." * node.level + (node.module or ""), package)
                dependencies.add(base)
                dependencies.update(f"{base}.{alias.name}" for alias in node.names)
        graph[module] = (dependencies & known) - {module}
    return graph


if __name__ == "__main__":
    print("digraph backend {")
    for source, dependencies in sorted(import_graph().items()):
        print(f'  "{source}"')
        for dependency in sorted(dependencies):
            print(f'  "{source}" -> "{dependency}"')
    print("}")
