# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""Disks of one VM backed up or restored at the same time.

Each disk that runs beside another one has a WinRM connection of its own: the messages of a connection are sealed
with sequence numbers of its own, so two tool runs cannot share a client.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from typing import Any, TypeVar

from ...core.server_defaults import env_int

logger = logging.getLogger(__name__)

Item = TypeVar("Item")
Result = TypeVar("Result")


def parallel_disks(count: int) -> int:
    """How many of a VM's count disks run at a time (ALTASTOR_HYPERV_PARALLEL_DISKS)."""
    return max(1, min(env_int("ALTASTOR_HYPERV_PARALLEL_DISKS"), count))


def run_in_lanes(
    node: Any,
    items: Sequence[Item],
    work: Callable[[Any, Item, Callable[[], bool]], Result],
    *,
    lanes: int,
) -> list[Result]:
    """Run work(connection, item, halted) for every item, up to lanes at a time, and return the results in order.

    The first lane works on node itself; every other lane opens a connection of its own when it starts and closes it
    at the end. When an item fails, halted() turns true for the items still running, which stop their tool runs, no
    new item starts, and the first failure is raised once every lane has ended.
    """
    if lanes <= 1 or len(items) <= 1:
        return [work(node, item, _never) for item in items]

    halt = threading.Event()
    lock = threading.Lock()
    waiting = list(enumerate(items))
    results: dict[int, Result] = {}
    failures: list[BaseException] = []

    def take() -> tuple[int, Item] | None:
        with lock:
            if halt.is_set() or not waiting:
                return None
            return waiting.pop(0)

    def lane(number: int) -> None:
        connection = None
        try:
            while (next_item := take()) is not None:
                position, item = next_item
                if connection is None:
                    connection = node if number == 0 else node.lane()
                results[position] = work(connection, item, halt.is_set)
        except BaseException as exc:
            with lock:
                failures.append(exc)
            halt.set()
        finally:
            if connection is not None and connection is not node:
                try:
                    connection.release()
                except Exception as exc:
                    logger.warning("Could not close a WinRM connection of a disk run: %s", exc)

    with ThreadPoolExecutor(max_workers=min(lanes, len(items)), thread_name_prefix="hyperv-disk") as pool:
        for future in [pool.submit(lane, number) for number in range(min(lanes, len(items)))]:
            future.result()
    if failures:
        raise failures[0]
    return [results[position] for position in range(len(items))]


def _never() -> bool:
    return False


class DisksProgress:
    """The progress of a VM's disks that run at the same time.

    The session's progress is the mean of how far the disks are, mapped onto its span. The bytes read are those of the
    finished disks and the share read so far of the running ones whose size is known.
    """

    def __init__(self, emit: Callable[..., None], *, base: int, span: int, count: int) -> None:
        self._emit = emit
        self._base = base
        self._span = span
        self._count = max(1, count)
        self._lock = threading.Lock()
        self._fractions: dict[int, float] = {}
        self._reading: dict[int, int] = {}
        self._read = 0
        self._sent = 0

    def _position(self) -> int:
        return self._base + int(self._span * sum(self._fractions.values()) / self._count)

    @property
    def position(self) -> int:
        with self._lock:
            return self._position()

    @property
    def read_bytes(self) -> int:
        with self._lock:
            return self._read + sum(self._reading.values())

    @property
    def sent_bytes(self) -> int:
        with self._lock:
            return self._sent

    def reporter(
        self,
        index: int,
        message_prefix: str,
        *,
        disk_bytes: int = 0,
        start: float = 0.0,
        share: float = 1.0,
    ) -> Callable[[int, int], None]:
        """A relay of a tool run's percentages for disk index, covering share of the disk from start on.

        disk_bytes, when known, turns the percentage into bytes read.
        """

        def report(percent: int, block_index: int) -> None:
            bounded = min(max(percent, 0), 100)
            counters: dict[str, object] = {}
            with self._lock:
                self._fractions[index] = min(1.0, start + share * bounded / 100)
                if disk_bytes > 0:
                    self._reading[index] = int(disk_bytes * bounded / 100)
                    counters["processed_bytes"] = self._read + sum(self._reading.values())
                position = self._position()
                # Emitting under the lock keeps the session's progress from going back between two disks.
                self._emit(
                    "transfer",
                    position,
                    f"{message_prefix}: {percent}%",
                    tool_block_index=block_index,
                    log_entry=False,
                    **counters,
                )

        return report

    def done(self, index: int, read_bytes: int, sent_bytes: int = 0) -> int:
        """Mark disk index as finished with what it read and sent, and return the session's progress."""
        with self._lock:
            self._fractions[index] = 1.0
            self._reading.pop(index, None)
            self._read += read_bytes
            self._sent += sent_bytes
            return self._position()
