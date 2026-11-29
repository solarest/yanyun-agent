"""Task snapshots in the existing storage/writes/blobs JSON format.

Tuple keys are joined with `||`; typed serializer values are stored as
[tag, base64 bytes]. Storage entries retain their parent checkpoint ID.
"""

import base64
import json
import logging
import os
import stat
from contextlib import nullcontext
from functools import cache
from pathlib import Path
from threading import Lock, RLock
from uuid import uuid4
from weakref import WeakKeyDictionary, WeakValueDictionary

from langgraph.checkpoint.memory import MemorySaver

logger = logging.getLogger(__name__)

# Writers to one path must capture and publish in the same order. File locks
# disappear after the last operation, and revision records follow the saver.
_registry_lock = Lock()
_file_locks: WeakValueDictionary = WeakValueDictionary()
_revisions: WeakKeyDictionary = WeakKeyDictionary()


def _file_access(saver, path):
    with _registry_lock:
        lock = _file_locks.get(path)
        if lock is None:
            lock = _file_locks[path] = Lock()
        return lock, _revisions.setdefault(saver, {})


def _revision(path):
    try:
        info = path.stat()
    except FileNotFoundError:
        return None
    return info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size


def _encode(value):
    tag, data = value
    return [tag, base64.b64encode(data).decode("ascii")]


def _decode(value):
    tag, data = value
    return tag, base64.b64decode(data)


def _key(parts):
    return "||".join(map(str, parts))


def _snapshot(saver, thread_id):
    # MemorySaver entries contain immutable serialized values. Copy container
    # maps before iterating, including for an externally supplied MemorySaver.
    storage = {}
    for owner, namespaces in saver.storage.copy().items():
        if thread_id is not None and owner != thread_id:
            continue
        storage[owner] = {
            ns: {
                key: [_encode(checkpoint), _encode(metadata), parent]
                for key, (checkpoint, metadata, parent) in checkpoints.copy().items()
            }
            for ns, checkpoints in namespaces.copy().items()
        }
    writes = {
        _key(key): {
            _key(index): [task, channel, _encode(value), task_path]
            for index, (task, channel, value, task_path) in pending.copy().items()
        }
        for key, pending in saver.writes.copy().items()
        if thread_id is None or key[0] == thread_id
    }
    blobs = {
        _key(key): _encode(value)
        for key, value in saver.blobs.copy().items()
        if thread_id is None or key[0] == thread_id
    }
    return {"storage": storage, "writes": writes, "blobs": blobs}


def _entries(group, scopes, suffix_size, thread_id):
    for encoded, value in group.items():
        scope, *tail = encoded.rsplit("||", suffix_size)
        if scope not in scopes:
            # A channel name can itself contain the historical key separator.
            matches = (prefix for prefix in scopes if encoded.startswith(prefix + "||"))
            prefix = max(matches, key=len, default=None)
            if prefix is not None:
                scope = prefix
                tail = encoded[len(prefix) + 2:].rsplit("||", suffix_size - 1)
        parts = scopes.get(scope, scope.split("||", 1))
        if parts and (thread_id is None or parts[0] == thread_id):
            yield (*parts, *tail), value


def _restore(saver, data, thread_id):
    raw_storage = data.get("storage", {})
    # Unlike the flattened writes and blobs, storage records the exact owner
    # and namespace. Keep ambiguous legacy prefixes out of either task.
    scopes = {}
    for owner, namespaces in raw_storage.items():
        for ns in namespaces:
            prefix = _key((owner, ns))
            scopes[prefix] = None if prefix in scopes else (owner, ns)
    storage = {
        owner: {
            ns: {
                key: (_decode(checkpoint), _decode(metadata), parent)
                for key, (checkpoint, metadata, parent) in checkpoints.items()
            }
            for ns, checkpoints in namespaces.items()
        }
        for owner, namespaces in raw_storage.items()
        if thread_id is None or owner == thread_id
    }
    writes = {}
    for key, pending in _entries(data.get("writes", {}), scopes, 1, thread_id):
        entries = {}
        for index, (task, channel, value, task_path) in pending.items():
            task_id, position = index.rsplit("||", 1)
            entries[(task_id, int(position))] = (task, channel, _decode(value), task_path)
        writes[key] = entries
    blobs = {
        key: _decode(value)
        for key, value in _entries(data.get("blobs", {}), scopes, 2, thread_id)
    }
    _restore_version_types(saver, storage, blobs)
    for owner, namespaces in storage.items():
        saver.storage[owner].update(namespaces)
    saver.writes.update(writes)
    saver.blobs.update(blobs)


def _restore_version_types(saver, storage, blobs):
    # The tuple-key encoding loses the type of a numeric version. Its original
    # type survives in the checkpoint's channel_versions (never in the blob).
    numeric_namespaces = set()
    for owner, namespace, _, version in blobs:
        try:
            float(version)
        except ValueError:
            continue
        numeric_namespaces.add((owner, namespace))
    typed = {}
    for owner, namespace in numeric_namespaces:
        for checkpoint, _, _ in storage.get(owner, {}).get(namespace, {}).values():
            fields = saver.serde.loads_typed(checkpoint)
            for channel, version in fields.get("channel_versions", {}).items():
                encoded = (owner, namespace, channel, str(version))
                if encoded in blobs:
                    typed[(owner, namespace, channel, version)] = blobs[encoded]
    for owner, namespace, channel, version in typed:
        blobs.pop((owner, namespace, channel, str(version)), None)
    blobs.update(typed)


def _atomic_write(path: Path, payload: str, existing: bool) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    staging = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
    stream = staging.open("x", encoding="utf-8")
    try:
        with stream:
            if existing:
                staging.chmod(stat.S_IMODE(path.stat().st_mode))
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(staging, path)
    finally:
        staging.unlink(missing_ok=True)


def write_snapshot(saver: MemorySaver | None, path: Path, thread_id: str | None) -> None:
    """Export one graph thread to its task file."""
    if isinstance(saver, MemorySaver) and isinstance(thread_id, str) and thread_id:
        _write_snapshot(saver, path, thread_id)


def _write_snapshot(saver: MemorySaver, path: Path, thread_id: str | None) -> None:
    try:
        path = path.resolve()
        lock, revisions = _file_access(saver, path)
        with lock:
            current = _revision(path)
            # Only a saver that observed the latest file may replace it.
            if revisions.setdefault(path, None) != current:
                logger.warning("Skipping stale checkpoint writer for %s", path)
                return
            state_lock = saver._state_lock if isinstance(saver, FileBackedSaver) else nullcontext()
            with state_lock:
                payload = _snapshot(saver, thread_id)
            _atomic_write(path, json.dumps(payload, ensure_ascii=False), existing=current is not None)
            revisions[path] = _revision(path)
    except Exception:
        logger.exception("Failed to save checkpointer state to %s", path)


class FileBackedSaver(MemorySaver):
    """MemorySaver with optional file persistence, optionally scoped to one thread.

    Unscoped callers can still open a historical multi-thread file as a whole.
    A task-bound saver reads and publishes only that task's entries, across all
    its checkpoint namespaces. Loading alone never rewrites a historical file.
    """

    def __init__(self, *, file_path: str | None = None, thread_id: str | None = None, **kwargs):
        super().__init__(**kwargs)
        self._state_lock = RLock()
        self._thread_id = thread_id
        self._file_path = Path(file_path).resolve() if file_path else None
        if self._file_path is not None:
            self._load()

    def _load(self) -> None:
        path = self._file_path
        lock, revisions = _file_access(self, path)
        with lock:
            try:
                revision = _revision(path)
                if revision is not None:
                    _restore(self, json.loads(path.read_bytes()), self._thread_id)
                revisions[path] = revision
            except Exception:
                # Keep the original file if it could not be completely decoded.
                revisions[path] = None
                logger.exception("Failed to load checkpointer state from %s", path)

    def _save(self, config) -> None:
        if self._file_path is None:
            return
        if self._thread_id is None or self._thread_id == config["configurable"]["thread_id"]:
            _write_snapshot(self, self._file_path, self._thread_id)

    # MemorySaver.aput and aput_writes dispatch to these synchronous methods.
    def put(self, config, checkpoint, metadata, new_versions):
        with self._state_lock:
            result = super().put(config, checkpoint, metadata, new_versions)
        self._save(config)
        return result

    def put_writes(self, config, writes, task_id, task_path=""):
        with self._state_lock:
            super().put_writes(config, writes, task_id, task_path)
        self._save(config)


@cache
def get_default_checkpointer() -> FileBackedSaver:
    """Share checkpoint state between the default workflow and direct node calls."""
    return FileBackedSaver()
