# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import logging
import os
import threading
import time
from collections import Counter
from collections.abc import Callable, Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from typing import Any, TypeVar

from ...core.server_defaults import env_int
from ...core.subprocess_util import ProcessCancelled

logger = logging.getLogger(__name__)

Item = TypeVar("Item")
Result = TypeVar("Result")
Payload = dict[str, object]

TURN_POLL_SECONDS = 1.0
OPENING_SECONDS = 60.0


def parallel_disks(count: int) -> int:
    return max(1, min(env_int("ALTASTOR_VSPHERE_PARALLEL_DISKS"), count))


def disks_per_server() -> int:
    return env_int("ALTASTOR_VSPHERE_DISKS_PER_SERVER", minimum=0) or os.cpu_count() or 1


def disks_at_once() -> int:
    return min(disks_per_server(), env_int("BACKUP_WORKER_COUNT") * env_int("ALTASTOR_VSPHERE_PARALLEL_DISKS"))


def run_in_lanes(
    items: Sequence[Item], work: Callable[[Item, Callable[[], bool]], Result], *, lanes: int
) -> list[Result]:
    if lanes <= 1 or len(items) <= 1:
        return [work(item, _never) for item in items]

    halt = threading.Event()
    failures: list[BaseException] = []

    def run(item: Item) -> Any:
        if halt.is_set():
            return None
        try:
            return work(item, halt.is_set)
        except BaseException as exc:
            failures.append(exc)
            halt.set()
            return None

    with ThreadPoolExecutor(max_workers=min(lanes, len(items)), thread_name_prefix="vsphere-disk") as pool:
        results = list(pool.map(run, items))
    if failures:
        raise failures[0]
    return results


def _never() -> bool:
    return False


class DiskSlots:
    def __init__(self) -> None:
        self._changed = threading.Condition()
        self._running: Counter[tuple[str, str]] = Counter()
        self._by_restore: Counter[object] = Counter()
        self._waiting: list[tuple[object, tuple[str, str]]] = []

    @contextmanager
    def taken(
        self,
        place: tuple[str, str],
        stopped: Callable[[], bool],
        on_wait: Callable[[str], None] | None = None,
        restore: object | None = None,
    ) -> Iterator[None]:
        self._take(place, stopped, on_wait, restore)
        try:
            yield
        finally:
            with self._changed:
                self._running[place] -= 1
                self._running += Counter()
                self._by_restore[restore] -= 1
                self._by_restore += Counter()
                self._changed.notify_all()

    def _take(
        self,
        place: tuple[str, str],
        stopped: Callable[[], bool],
        on_wait: Callable[[str], None] | None,
        restore: object | None,
    ) -> None:
        turn = object()
        with self._changed:
            self._waiting.append((turn, place))
        told = False
        try:
            while True:
                with self._changed:
                    held = self._held(turn, place, restore)
                    if not held:
                        self._running[place] += 1
                        self._by_restore[restore] += 1
                        return
                    self._changed.wait(TURN_POLL_SECONDS)
                    held = self._held(turn, place, restore)
                if stopped():
                    raise ProcessCancelled("cancellation requested")
                if held and not told and on_wait is not None:
                    told = True
                    on_wait(held)
        finally:
            with self._changed:
                self._waiting = [entry for entry in self._waiting if entry[0] is not turn]
                self._changed.notify_all()

    def _held(self, turn: object, place: tuple[str, str], restore: object | None) -> str:
        if restore is not None and not self._by_restore[restore]:
            return ""
        total = self._running.total()
        if total >= disks_per_server():
            return f"{total} disk(s) already move through this server"
        per_datastore = env_int("ALTASTOR_VSPHERE_DISKS_PER_DATASTORE")
        if self._running[place] >= per_datastore:
            return f"{self._running[place]} disk(s) already move on datastore {place[1]}"
        first = next(waiting for waiting, at in self._waiting if self._running[at] < per_datastore)
        return "" if first is turn else "another disk is next"


DISK_SLOTS = DiskSlots()


class SharedVm:
    def __init__(self, hold: Callable[[], None], release: Callable[[], object]) -> None:
        self._hold = hold
        self._release = release
        self._lock = threading.Lock()
        self._latest: threading.Event | None = None
        self._running = 0
        self._opening = 0
        self._hold_due = False
        self._held = False

    @contextmanager
    def run(self, stopped: Callable[[], bool]) -> Iterator[Callable[[], None]]:
        opened = threading.Event()
        started = False

        def has_opened() -> None:
            if opened.is_set():
                return
            with self._lock:
                self._opening -= 1
                self._hold_if_due(stopped)
                opened.set()

        with self._lock:
            previous, self._latest = self._latest, opened
        try:
            if previous is not None:
                _wait_until_opened(previous, stopped)
            with self._lock:
                self._running += 1
                self._opening += 1
            started = True
            yield has_opened
        finally:
            if started:
                with self._lock:
                    self._running -= 1
                    self._hold_due = True
                has_opened()
                with self._lock:
                    self._hold_if_due(stopped)
            opened.set()

    def _hold_if_due(self, stopped: Callable[[], bool]) -> None:
        if not self._hold_due or self._opening:
            return
        self._hold_due = False
        if not self._running or stopped():
            return
        self._held = True
        try:
            self._hold()
        except Exception as exc:
            logger.warning("Could not block the relocation of a VM again while its other disks still move: %s", exc)

    def settle(self) -> None:
        if not self._held:
            return
        try:
            self._release()
        except Exception as exc:
            logger.warning("Could not lift the block on relocating a VM after its disks had moved: %s", exc)


def _wait_until_opened(previous: threading.Event, stopped: Callable[[], bool]) -> None:
    deadline = time.monotonic() + OPENING_SECONDS
    while not previous.wait(TURN_POLL_SECONDS):
        if stopped():
            raise ProcessCancelled("cancellation requested")
        if time.monotonic() >= deadline:
            return


class DisksProgress:
    def __init__(
        self, report: Callable[[Payload], None] | None, *, base: int, end: int, count: int, summed: Sequence[str]
    ) -> None:
        self._report = report
        self._base = base
        self._end = end
        self._count = count
        self._lock = threading.Lock()
        self._advanced: dict[int, int] = {}
        self._bytes: dict[str, dict[int, int]] = {field: {} for field in summed}
        self._live: dict[int, str] = {}

    def disk(self, index: int, starts_at: int) -> Callable[[Payload], None] | None:
        if self._report is None:
            return None

        def report(payload: Payload) -> None:
            with self._lock:
                self._report(self._merged(index, starts_at, payload))

        return report

    def _merged(self, index: int, starts_at: int, payload: Payload) -> Payload:
        merged = dict(payload)
        progress = merged.get("progress")
        if isinstance(progress, int):
            self._advanced[index] = max(progress - starts_at, 0)
            merged["progress"] = min(self._base + sum(self._advanced.values()), self._end)
            if payload.get("log_entry") is False:
                self._live[index] = str(payload.get("message") or "")
                merged["message"] = self._live_message()
            else:
                self._live.pop(index, None)
        for field, by_disk in self._bytes.items():
            value = merged.get(field)
            if isinstance(value, int):
                by_disk[index] = value
                merged[field] = sum(by_disk.values())
        return merged

    def _live_message(self) -> str:
        first, *others = sorted(self._live)
        return ", ".join(
            [self._live[first], *(f"disk {other}/{self._count}: {self._live[other].rsplit(': ', 1)[-1]}" for other in others)]
        )
