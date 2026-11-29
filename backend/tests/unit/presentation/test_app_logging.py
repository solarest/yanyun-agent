import logging
import runpy
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event

import pytest

from src.infrastructure.database import session


FILES = {"llm.call": "llm-call.log", "tool.call": "tool-call.log", "src.infrastructure.agent.nodes": "node.log"}


@pytest.fixture
def app_logs(tmp_path, monkeypatch):
    loggers = {name: logging.Logger(name) for name in FILES}
    root = logging.Logger("test-root")
    get_logger = logging.getLogger

    def isolated_logger(name=None):
        if name is None:
            return root
        return loggers[name] if name in loggers else get_logger(name)

    monkeypatch.setattr(logging, "getLogger", isolated_logger)
    monkeypatch.setattr(session, "init_db", lambda: None)
    monkeypatch.setenv("LLM_LOG_DIR", str(tmp_path / "first"))
    try:
        module = runpy.run_module("src.presentation.app", run_name="test_log_app")
        yield module, loggers
    finally:
        for logger in [root, *loggers.values()]:
            for handler in logger.handlers[:]:
                logger.removeHandler(handler)
                handler.close()


def test_rebuilt_app_moves_all_owned_logs_and_preserves_other_handlers(app_logs, tmp_path, monkeypatch):
    module, loggers = app_logs
    originals = {name: logger.handlers[0] for name, logger in loggers.items()}
    streams = [handler.stream for handler in originals.values()]
    foreign = logging.FileHandler(tmp_path / "user.log")
    loggers["llm.call"].addHandler(foreign)
    module["create_app"]()
    assert all(loggers[name].handlers[0] is handler for name, handler in originals.items())

    target = tmp_path / "second"
    monkeypatch.setenv("LLM_LOG_DIR", str(target))
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(lambda _: module["_setup_logging"](), range(8)))
    module["create_app"]()
    for name, filename in FILES.items():
        logger = loggers[name]
        handlers = [h for h in logger.handlers if h is not foreign]
        assert len(handlers) == 1
        assert Path(handlers[0].baseFilename) == target / filename
        logger.info("after relocation")
        assert (target / filename).read_text().count("after relocation") == 1
        assert "after relocation" not in (tmp_path / "first" / filename).read_text()
    assert all(stream.closed for stream in streams)
    assert foreign in loggers["llm.call"].handlers
    assert (tmp_path / "user.log").read_text().count("after relocation") == 1


def test_unwritable_log_destination_keeps_all_previous_streams(app_logs, tmp_path, monkeypatch):
    module, loggers = app_logs
    originals = {name: logger.handlers[0] for name, logger in loggers.items()}
    target = tmp_path / "invalid"
    (target / "tool-call.log").mkdir(parents=True)
    monkeypatch.setenv("LLM_LOG_DIR", str(target))
    staged_streams = []
    open_file = logging.FileHandler._open

    def track_stream(handler):
        stream = open_file(handler)
        staged_streams.append(stream)
        return stream

    monkeypatch.setattr(logging.FileHandler, "_open", track_stream)
    with pytest.raises(OSError):
        module["_setup_logging"]()
    assert staged_streams and all(stream.closed for stream in staged_streams)
    for name, original in originals.items():
        assert loggers[name].handlers == [original]
        assert not original.stream.closed
        loggers[name].info("still open")
        assert (tmp_path / "first" / FILES[name]).read_text().count("still open") == 1

def test_relocating_with_a_log_record_already_in_flight(app_logs, tmp_path, monkeypatch):
    module, loggers = app_logs
    logger = loggers["llm.call"]
    selected = logger.handlers[0]
    old_stream = selected.stream
    entered, release = Event(), Event()

    def pause_before_emit(record):
        entered.set()
        return release.wait(timeout=5)

    selected.addFilter(pause_before_emit)
    target = tmp_path / "next"
    monkeypatch.setenv("LLM_LOG_DIR", str(target))
    with ThreadPoolExecutor(max_workers=1) as pool:
        writing = pool.submit(logger.info, "in flight")
        try:
            assert entered.wait(timeout=5)
            module["_setup_logging"]()
        finally:
            release.set()
        writing.result(timeout=5)

    assert "in flight" not in (tmp_path / "first" / "llm-call.log").read_text()
    assert (target / "llm-call.log").read_text().count("in flight") == 1
    assert old_stream.closed
