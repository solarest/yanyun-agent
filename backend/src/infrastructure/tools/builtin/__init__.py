"""基础设施层 - 内置工具"""


def load_agent_tools() -> None:
    """Import the built-ins in registration order for both Agent and team catalogs."""
    import src.infrastructure.tools.builtin.web_search  # noqa: F401
    import src.infrastructure.tools.builtin.web_fetch  # noqa: F401
    import src.infrastructure.tools.builtin.file_ops  # noqa: F401
    import src.infrastructure.tools.builtin.clarify  # noqa: F401
    import src.infrastructure.tools.builtin.task_create  # noqa: F401
    import src.infrastructure.tools.builtin.task_update  # noqa: F401
    import src.infrastructure.tools.builtin.shell  # noqa: F401
    import src.infrastructure.tools.builtin.session_spawn  # noqa: F401
