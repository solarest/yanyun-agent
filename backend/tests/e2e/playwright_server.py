"""Standalone backend server for Playwright E2E runs.

Applies the same isolation the pytest E2E harness uses — a throwaway SQLite database,
temporary skill/session storage, and the scripted fake LLM — then serves the real
FastAPI app. A browser can drive the UI end to end without touching the developer's
`backend/app.db` or spending any tokens.

Run with:  python -m tests.e2e.playwright_server
"""

import os
import shutil
import sys
import tempfile
from pathlib import Path

import uvicorn
from sqlalchemy import create_engine
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker

from tests.e2e.fake_llm import ScriptedChatModel, set_llm_delay

_SQLITE_CONNECT_ARGS = {"check_same_thread": False, "timeout": 30}
PORT = int(os.getenv("E2E_BACKEND_PORT", "8000"))

# Optional artificial latency; off by default because it made runs unreliable.
LLM_DELAY_SECONDS = float(os.getenv("E2E_LLM_DELAY", "0"))


def _fake_create_chat_model(
    model: str | None = None,
    temperature: float = 0.7,
    provider: str | None = None,
) -> ScriptedChatModel:
    return ScriptedChatModel()


def main() -> None:
    root = Path(os.getenv("E2E_ROOT") or tempfile.mkdtemp(prefix="yanyun-e2e-"))
    if root.exists():
        shutil.rmtree(root, ignore_errors=True)
    root.mkdir(parents=True, exist_ok=True)

    db_path = root / "e2e.db"
    session_root = root / "sessions"
    skill_root = root / "skills"
    log_root = root / "logs"

    from src.application.services import session_file_storage as sfs
    from src.application.tools import sub_agent_runtime
    from src.infrastructure.database import session as db_session
    from src.infrastructure.llm import llm_provider_impl

    sync_engine = create_engine(f"sqlite:///{db_path}", connect_args=_SQLITE_CONNECT_ARGS)
    async_engine = create_async_engine(
        f"sqlite+aiosqlite:///{db_path}",
        connect_args=_SQLITE_CONNECT_ARGS,
        pool_size=10,
        max_overflow=20,
        pool_timeout=30,
    )

    db_session.sync_engine = sync_engine
    db_session.async_engine = async_engine
    db_session.SessionLocal = sessionmaker(
        autocommit=False, autoflush=False, bind=sync_engine
    )
    db_session.AsyncSessionLocal = sessionmaker(
        bind=async_engine, class_=AsyncSession, autocommit=False,
        autoflush=False, expire_on_commit=False,
    )
    sub_agent_runtime.AsyncSessionLocal = db_session.AsyncSessionLocal

    class TempSessionFileStorage(sfs.SessionFileStorage):
        def __init__(self, base_path: str = "") -> None:
            super().__init__(str(session_root))

    sfs.SessionFileStorage = TempSessionFileStorage
    llm_provider_impl._create_chat_model = _fake_create_chat_model
    set_llm_delay(LLM_DELAY_SECONDS)
    os.environ["LLM_LOG_DIR"] = str(log_root)

    from src.application.skills.storage import SkillStorageService
    from src.presentation.app import create_app
    from src.presentation.dependencies import get_skill_storage_service

    app = create_app()
    app.dependency_overrides[get_skill_storage_service] = (
        lambda: SkillStorageService(storage_root=skill_root)
    )

    print(f"[e2e-server] isolated root: {root}", file=sys.stderr, flush=True)
    uvicorn.run(app, host="127.0.0.1", port=PORT, log_level="warning")


if __name__ == "__main__":
    main()
