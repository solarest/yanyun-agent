import pytest


@pytest.fixture
def isolated_tool_collector(monkeypatch):
    """Register tools for this test without clearing the application's built-in catalog."""
    from src.infrastructure.tools.register import decorator

    monkeypatch.setattr(decorator, "_tool_collector", [])
