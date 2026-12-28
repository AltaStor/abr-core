# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from typing import Any

ANSWER_SECONDS = 10


class StorageNotAnswering(Exception):
    def __init__(self, path: str) -> None:
        super().__init__(f"The storage at {path} does not answer. Check the file server or the disk that holds it")


class StorageReading:
    def __init__(self, path: str, read: Callable[[], Any]) -> None:
        self._path = path
        self._read = read
        self._ended = threading.Event()
        self._give_up_at = time.monotonic() + ANSWER_SECONDS
        self._found: Any = None
        self._failure: Exception | None = None

    def run(self) -> None:
        try:
            self._found = self._read()
        except Exception as exc:
            self._failure = exc

    def end(self) -> None:
        self._ended.set()

    def wait(self) -> None:
        if not self._ended.wait(max(0.0, self._give_up_at - time.monotonic())):
            raise StorageNotAnswering(self._path)

    def result(self) -> Any:
        self.wait()
        if self._failure is not None:
            raise self._failure
        return self._found


_LOCK = threading.Lock()
_RUNNING: dict[tuple[str, ...], StorageReading] = {}


def start_reading(what: str, repository_id: str, path: str, mount_id: str, read: Callable[[], Any]) -> StorageReading:
    key = (what, repository_id, path, mount_id)
    with _LOCK:
        running = _RUNNING.get(key)
        if running is not None:
            return running
        reading = StorageReading(path, read)
        thread = threading.Thread(target=_run, args=(key, reading), name="repository-storage", daemon=True)
        thread.start()
        _RUNNING[key] = reading
        return reading


def _run(key: tuple[str, ...], reading: StorageReading) -> None:
    try:
        reading.run()
    finally:
        with _LOCK:
            _RUNNING.pop(key, None)
        reading.end()
