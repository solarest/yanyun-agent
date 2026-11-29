"""The task checkpoint must survive concurrent LangGraph writes and restarts."""

import base64
import json
import os
import stat
from concurrent.futures import ThreadPoolExecutor, wait
from pathlib import Path
from threading import Event
from typing import TypedDict

import pytest
from langgraph.checkpoint.base import empty_checkpoint
from langgraph.checkpoint.memory import MemorySaver
from langgraph.constants import CONFIG_KEY_CHECKPOINTER
from langgraph.graph import END, START, StateGraph

from src.infrastructure.agent.file_backed_saver import FileBackedSaver
from src.infrastructure.agent.save_checkpoint_node import save_checkpoint_node


def put_checkpoint(saver, thread_id):
    config = {"configurable": {"thread_id": thread_id, "checkpoint_ns": ""}}
    return saver.put(config, empty_checkpoint(), {}, {})


def test_interleaved_writes_recover_both_pending_results(tmp_path, monkeypatch):
    path = tmp_path / "checkpointer.json"
    saver = FileBackedSaver(file_path=str(path))
    config = put_checkpoint(saver, "chat")
    older_encoded, release_older, newer_started = Event(), Event(), Event()
    original_dumps = json.dumps

    def delay_first_snapshot(data, **kwargs):
        encoded = original_dumps(data, **kwargs)
        if '"older||0"' in encoded and '"newer||0"' not in encoded:
            older_encoded.set()
            assert release_older.wait(5)
        return encoded

    def write_newer():
        newer_started.set()
        saver.put_writes(config, [("answer", "two")], "newer")

    monkeypatch.setattr(json, "dumps", delay_first_snapshot)
    with ThreadPoolExecutor(max_workers=2) as pool:
        older = pool.submit(saver.put_writes, config, [("answer", "one")], "older")
        try:
            assert older_encoded.wait(5)
            newer = pool.submit(write_newer)
            assert newer_started.wait(5)
            # An unsynchronized writer finishes first, then the stale snapshot lands.
            wait([newer], timeout=0.2)
        finally:
            release_older.set()
        older.result()
        newer.result()

    restored = FileBackedSaver(file_path=str(path)).get_tuple(config)
    assert set(restored.pending_writes) == {("older", "answer", "one"), ("newer", "answer", "two")}


@pytest.mark.parametrize("failed_operation", ["fsync", "replace"])
def test_failed_publication_retains_previous_readable_file(tmp_path, monkeypatch, failed_operation):
    path = tmp_path / "checkpointer.json"
    saver = FileBackedSaver(file_path=str(path))
    config = put_checkpoint(saver, "chat")
    previous = path.read_bytes()

    def fail_publication(*args):
        if failed_operation == "replace":
            assert Path(args[1]) == path
        raise OSError("simulated publication failure")

    with monkeypatch.context() as patch:
        patch.setattr(os, failed_operation, fail_publication)
        saver.put_writes(config, [("answer", "pending")], "writer")

    assert path.read_bytes() == previous
    assert FileBackedSaver(file_path=str(path)).get_tuple(config).pending_writes == []
    assert list(tmp_path.iterdir()) == [path]
    saver.put_writes(config, [("answer", "next")], "next")
    assert len(FileBackedSaver(file_path=str(path)).get_tuple(config).pending_writes) == 2


def test_stale_saver_cannot_replace_a_newer_instances_snapshot(tmp_path):
    path = tmp_path / "checkpointer.json"
    original = FileBackedSaver(file_path=str(path))
    config = put_checkpoint(original, "chat")
    resumed = FileBackedSaver(file_path=str(path))
    resumed.put_writes(config, [("answer", "resumed")], "resumed-run")
    original.put_writes(config, [("answer", "outdated")], "old-run")

    restored = FileBackedSaver(file_path=str(path)).get_tuple(config)
    assert restored.pending_writes == [("resumed-run", "answer", "resumed")]


def test_unrelated_saver_cannot_publish_over_a_file_it_never_loaded(tmp_path):
    path = tmp_path / "checkpointer.json"
    original = FileBackedSaver(file_path=str(path), thread_id="chat")
    put_checkpoint(original, "chat")
    previous = path.read_bytes()
    different = MemorySaver()
    put_checkpoint(different, "other")
    save_checkpoint_node({}, {"configurable": {
        "thread_id": "other", "checkpointer_file": str(path), CONFIG_KEY_CHECKPOINTER: different,
    }})
    assert path.read_bytes() == previous


def test_atomic_publication_keeps_file_permissions(tmp_path):
    path = tmp_path / "checkpointer.json"
    reference = tmp_path / "ordinary-file"
    reference.touch()
    original = FileBackedSaver(file_path=str(path))
    config = put_checkpoint(original, "chat")
    assert stat.S_IMODE(path.stat().st_mode) == stat.S_IMODE(reference.stat().st_mode)

    path.chmod(0o640)
    reopened = FileBackedSaver(file_path=str(path))
    reopened.put_writes(config, [("answer", "next")], "writer")
    assert stat.S_IMODE(path.stat().st_mode) == 0o640


class SnapshotState(TypedDict):
    value: str


def test_graph_node_uses_compiled_saver_and_exports_only_its_current_thread(tmp_path):
    saver = MemorySaver()
    other = put_checkpoint(saver, "sibling")
    saver.put_writes(other, [("answer", "other task")], "other-write")
    builder = StateGraph(SnapshotState)
    builder.add_node("snapshot", save_checkpoint_node)
    builder.add_edge(START, "snapshot")
    builder.add_edge("snapshot", END)
    graph = builder.compile(checkpointer=saver)
    path = tmp_path / "checkpointer.json"
    config = {"configurable": {"thread_id": "current", "checkpointer_file": str(path)}}
    graph.invoke({"value": "current task"}, config)

    payload = json.loads(path.read_text())
    assert set(payload["storage"]) == {"current"}
    for group in ("writes", "blobs"):
        assert all(key.split("||")[0] == "current" for key in payload[group])
    assert FileBackedSaver(file_path=str(path)).get_tuple(config) is not None


def test_legacy_mixed_file_reloads_one_thread_and_retries_pending_write(tmp_path):
    path = tmp_path / "checkpointer.json"
    checkpoint = empty_checkpoint()
    tag, encoded = MemorySaver().serde.dumps_typed(checkpoint)
    saved = [[tag, base64.b64encode(encoded).decode("ascii")], ["json", "e30="], None]
    checkpoint_id = checkpoint["id"]
    legacy = {
        "storage": {owner: {"": {checkpoint_id: saved}} for owner in ("chat", "sibling")},
        "writes": {
            f"chat||||{checkpoint_id}": {"writer||0": ["writer", "answer", ["bytes", "b2xk"], ""]},
            f"sibling||||{checkpoint_id}": {},
        },
        "blobs": {"sibling||||value||1": ["empty", ""]},
    }
    path.write_text(json.dumps(legacy))
    config = {"configurable": {"thread_id": "chat", "checkpoint_ns": "", "checkpoint_id": checkpoint_id}}
    saver = FileBackedSaver(file_path=str(path), thread_id="chat")
    assert set(saver.storage) == {"chat"}
    assert saver.get_tuple(config).pending_writes == [("writer", "answer", b"old")]
    assert json.loads(path.read_text()) == legacy
    saver.put_writes(config, [("answer", b"retry")], "writer")
    assert saver.get_tuple(config).pending_writes == [("writer", "answer", b"old")]
    saved = json.loads(path.read_text())
    assert set(saved["storage"]) == {"chat"}
    assert set(saved["writes"]) == {f"chat||||{checkpoint_id}"}
    assert saved["blobs"] == {}


def test_sparse_legacy_file_recovers_without_optional_groups(tmp_path):
    path = tmp_path / "checkpointer.json"
    initial = FileBackedSaver(file_path=str(path))
    config = put_checkpoint(initial, "chat")
    sparse = {"storage": json.loads(path.read_text())["storage"]}
    path.write_text(json.dumps(sparse))
    restored = FileBackedSaver(file_path=str(path), thread_id="chat")
    assert restored.get_tuple(config).checkpoint["id"] == config["configurable"]["checkpoint_id"]
    assert json.loads(path.read_text()) == sparse


def test_mixed_file_preserves_nested_namespaces_and_filters_whole_thread_ids(tmp_path):
    path = tmp_path / "checkpointer.json"
    original = FileBackedSaver(file_path=str(path))
    configs = {}
    channel = "answer||detail"
    for owner, namespace in (("chat", "outer||inner"), ("chat||sibling", "")):
        checkpoint = empty_checkpoint()
        checkpoint.update(channel_values={channel: owner}, channel_versions={channel: "v1"})
        configs[owner] = original.put(
            {"configurable": {"thread_id": owner, "checkpoint_ns": namespace}},
            checkpoint, {}, {channel: "v1"},
        )
        original.put_writes(configs[owner], [(channel, owner)], "writer")
    for owner, config in configs.items():
        scoped = FileBackedSaver(file_path=str(path), thread_id=owner)
        assert set(scoped.storage) == {owner}
        assert {key[0] for key in scoped.writes} == {owner}
        assert {key[0] for key in scoped.blobs} == {owner}
        restored = scoped.get_tuple(config)
        assert restored.checkpoint["channel_values"] == {channel: owner}
        assert restored.pending_writes == [("writer", channel, owner)]


def test_numeric_blob_versions_survive_the_legacy_string_keys(tmp_path):
    path = tmp_path / "checkpointer.json"
    initial = FileBackedSaver(file_path=str(path))
    checkpoint = empty_checkpoint()
    values = {"integer": "one", "float": "two", "text": "three"}
    versions = {"integer": 2, "float": 1.5, "text": "2"}
    checkpoint.update(channel_values=values, channel_versions=versions)
    config = initial.put(
        {"configurable": {"thread_id": "chat", "checkpoint_ns": ""}}, checkpoint, {}, versions,
    )
    restored = FileBackedSaver(file_path=str(path))
    assert restored.get_tuple(config).checkpoint["channel_values"] == values
    assert set(restored.blobs) == set(initial.blobs)


def test_graph_node_without_thread_id_leaves_previous_file_intact(tmp_path):
    path = tmp_path / "checkpointer.json"
    initial = FileBackedSaver(file_path=str(path))
    put_checkpoint(initial, "chat")
    before = path.read_bytes()
    save_checkpoint_node({}, {"configurable": {"checkpointer_file": str(path)}})
    assert path.read_bytes() == before
