"""表现层 - FastAPI 应用工厂"""

import logging
import os
from contextlib import ExitStack
from pathlib import Path
from threading import Lock

from dotenv import load_dotenv
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from src.infrastructure.database.session import init_db
from src.presentation.routes.llm_config import router as llm_router
from src.presentation.routes.sse_stream import router as sse_router
from src.presentation.routes.tasks import router as tasks_router
from src.presentation.routes.agents import router as agents_router
from src.presentation.routes.sessions import router as sessions_router
from src.presentation.routes.skills import router as skills_router
from src.presentation.routes.memory import router as memory_router
from src.presentation.routes.teams import router as teams_router

# 加载 .env 环境变量（供 os.getenv 使用）
load_dotenv()

_LOGGING_LOCK = Lock()
_LOG_FILES = (
    ("llm.call", "llm-call.log", "_llm_call_tag"),
    ("tool.call", "tool-call.log", "_tool_call_tag"),
    ("src.infrastructure.agent.nodes", "node.log", "_node_log_tag"),
)


def _setup_logging() -> None:
    """初始化全局日志配置

    - 根 logger 设置为 INFO，输出到 stdout（被 uvicorn/bootstrap 重定向到 backend.log）
    - `llm.call` logger 额外写入独立文件 logs/llm-call.log
    - `tool.call` logger 额外写入独立文件 logs/tool-call.log
    - `src.infrastructure.agent.nodes` logger 额外写入独立文件 logs/node.log
    """
    with _LOGGING_LOCK:
        log_dir = Path(os.getenv("LLM_LOG_DIR", Path(__file__).resolve().parents[3] / "logs"))
        _configure_file_handlers(log_dir.resolve())
        root_logger = logging.getLogger()
        if not any(isinstance(h, logging.StreamHandler) for h in root_logger.handlers):
            root_logger.setLevel(logging.INFO)
            stream_handler = logging.StreamHandler()
            stream_handler.setFormatter(
                logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
            )
            root_logger.addHandler(stream_handler)


def _configure_file_handlers(log_dir: Path) -> None:
    log_dir.mkdir(parents=True, exist_ok=True)
    with ExitStack() as pending:
        # 先打开全部目标文件，某个目录不可写时保留原有的整组日志。
        destinations = []
        for name, filename, tag in _LOG_FILES:
            logger = logging.getLogger(name)
            path = log_dir / filename
            owned = [h for h in logger.handlers if isinstance(h, logging.FileHandler) and getattr(h, tag, False)]
            active = owned[0] if owned else None
            prepared = None
            if active is None or Path(active.baseFilename) != path:
                prepared = logging.FileHandler(path, encoding="utf-8")
                pending.callback(prepared.close)
                prepared.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
                setattr(prepared, tag, True)
            destinations.append((logger, active, prepared, owned[1:]))

        for logger, active, prepared, duplicates in destinations:
            logger.setLevel(logging.INFO)
            if active is None:
                logger.addHandler(prepared)
            elif prepared is not None:
                # 保留已被发送线程选中的 handler；其下一次 emit 将使用新流。
                with active.lock:
                    old_stream = active.setStream(prepared.stream)
                    active.baseFilename = prepared.baseFilename
                    prepared.stream = None
                prepared.close()
                if old_stream is not None:
                    old_stream.close()
            for old in duplicates:
                logger.removeHandler(old)
                old.close()
        pending.pop_all()


def create_app() -> FastAPI:
    """创建并配置 FastAPI 应用"""
    # 初始化日志（务必在创建路由/业务对象之前）
    _setup_logging()

    app = FastAPI(
        title="DDD Python Backend", description="DDD 架构的 Python 后端脚手架", version="0.1.0"
    )

    # 配置 CORS(允许前端访问)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["http://localhost:3000"],  # 前端地址
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    # 注册路由
    app.include_router(tasks_router)
    app.include_router(sse_router)
    app.include_router(llm_router)
    app.include_router(agents_router)
    app.include_router(sessions_router)
    app.include_router(skills_router)
    app.include_router(memory_router)
    app.include_router(teams_router)

    # Invalidate compiled graph cache to pick up new nodes (e.g., save_checkpoint)
    from src.infrastructure.agent.workflow_builder import AgentWorkflowBuilder
    AgentWorkflowBuilder.reset()

    # 初始化数据库
    init_db()

    # 全局共享的 StreamEventService（SSE 事件需要单例以共享订阅）
    from src.presentation.dependencies import get_event_service
    app.state.event_service = get_event_service()

    # 全局状态
    app.state.running_tasks = {}  # task_id -> asyncio.Task

    @app.get("/health")
    async def health_check():
        """健康检查接口"""
        return {"status": "ok", "service": "ddd-python-backend"}

    return app


# 应用实例(用于 uvicorn 启动)
app = create_app()
