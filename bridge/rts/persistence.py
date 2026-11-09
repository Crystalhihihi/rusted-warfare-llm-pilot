from __future__ import annotations

import json
import os
import threading
import time
import uuid
from pathlib import Path
from typing import Any

_LOCKS: dict[str, threading.Lock] = {}
_LOCKS_GUARD = threading.Lock()
_WINDOWS_PERMISSION_ATTEMPTS = 100
_WINDOWS_PERMISSION_DELAY = 0.001


def _lock_for(path: Path) -> threading.Lock:
    key = str(path.resolve())
    with _LOCKS_GUARD:
        return _LOCKS.setdefault(key, threading.Lock())


def _retry_windows_permission(operation):
    for attempt in range(_WINDOWS_PERMISSION_ATTEMPTS):
        try:
            return operation()
        except PermissionError:
            if os.name != "nt" or attempt == _WINDOWS_PERMISSION_ATTEMPTS - 1:
                raise
            time.sleep(_WINDOWS_PERMISSION_DELAY)


def atomic_write_json(path: str | Path, value: Any) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    temporary = target.with_name(f".{target.name}.{uuid.uuid4().hex}.tmp")
    with _lock_for(target):
        try:
            with temporary.open("x", encoding="utf-8") as handle:
                handle.write(text)
                handle.flush()
                os.fsync(handle.fileno())
            _retry_windows_permission(lambda: os.replace(temporary, target))
        finally:
            if temporary.exists():
                temporary.unlink()


def read_json(path: str | Path) -> Any:
    source = Path(path)
    try:
        with _retry_windows_permission(lambda: source.open(encoding="utf-8")) as handle:
            return json.load(handle)
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"cannot read valid JSON from {source}") from exc


def append_jsonl(path: str | Path, value: Any) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(value, ensure_ascii=False, sort_keys=True) + "\n"
    with _lock_for(target):
        with _retry_windows_permission(lambda: target.open("a", encoding="utf-8")) as handle:
            handle.write(line)
            handle.flush()
