# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""The qcow2 overlays that take the change of a guest before it reaches the disks on the target.

Until every step has succeeded the disks stay as the restore wrote them. Then the overlays are marked ready and
committed, which writes the changed blocks alone. A commit that broke off leaves a mix of old and new blocks on the
disks, so ready overlays are kept until one commit of all of them has succeeded.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping
from urllib.parse import quote

from python.srv.flr.worker import WorkerError

STATE_FILE = "state.json"
EDITING, READY = "editing", "ready"
LEAST_FREE_BYTES = 2 << 30
PROGRESS = re.compile(rb"\((\d+(?:\.\d+)?)/100%\)")
POLL_SECONDS = 0.2
STOP_SECONDS = 10


@dataclass(frozen=True)
class Overlay:
    """socket is the Unix socket on which the target's disk is served."""

    name: str
    path: str
    socket: str

    @property
    def changed_bytes(self) -> int:
        return os.stat(self.path).st_blocks * 512


def _disk_url(socket: str) -> str:
    return f"nbd+unix:///?socket={quote(socket)}"


def _run(*command: str) -> None:
    done = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True, text=True, errors="replace")
    if done.returncode:
        said = (done.stderr or done.stdout).strip().splitlines()
        raise WorkerError("overlay_failed", f"{command[0]} {command[1]}: {said[-1] if said else done.returncode}")


def _written(path: str) -> None:
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def read_state(folder: str | os.PathLike) -> dict[str, Any]:
    try:
        state = json.loads((Path(folder) / STATE_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return state if isinstance(state, dict) else {}


def commit_pending(folder: str | os.PathLike) -> bool:
    """Whether the folder holds overlays that still have to reach their disks: it must not be removed."""
    return read_state(folder).get("state") == READY


def _sockets(disks: Any) -> dict[str, str]:
    if not isinstance(disks, list) or not disks:
        raise WorkerError("bad_request", "The disks on the target are missing")
    sockets = {str(disk.get("name") or ""): str(disk.get("socket") or "") for disk in disks}
    if len(sockets) != len(disks) or not all(sockets) or not all(map(os.path.isabs, sockets.values())):
        raise WorkerError("bad_request", "Each disk needs a name of its own and the path of its socket")
    return sockets


class Overlays:
    def __init__(self, folder: str, overlays: list[Overlay], report: Mapping[str, Any] | None = None) -> None:
        self.folder = folder
        self.overlays = overlays
        self.report = dict(report or {})

    @classmethod
    def create(cls, folder: str, disks: Any) -> Overlays:
        """New overlays in a folder of their own. What an earlier run left there unfinished is dropped."""
        sockets = _sockets(disks)
        if commit_pending(folder):
            text = "An earlier change of this guest has not reached all of its disks: repeat its commit first"
            raise WorkerError("commit_pending", text)
        found = cls(folder, [])
        found.remove()
        os.makedirs(folder, mode=0o700)
        try:
            found._make(sockets)
        except BaseException:
            found.remove()
            raise
        return found

    def _make(self, sockets: Mapping[str, str]) -> None:
        folder = self.folder
        free = shutil.disk_usage(folder).free
        if free < LEAST_FREE_BYTES:
            text = (
                f"{folder} has {free >> 20} MiB free, and a change of a guest needs {LEAST_FREE_BYTES >> 20} MiB there"
            )
            raise WorkerError("no_space", text)
        for number, (name, socket) in enumerate(sockets.items()):
            overlay = Overlay(name, os.path.join(folder, f"disk{number}.qcow2"), socket)
            _run("qemu-img", "create", "-q", "-f", "qcow2", "-b", _disk_url(socket), "-F", "raw", overlay.path)
            self.overlays.append(overlay)
        self._save(EDITING)

    @classmethod
    def load(cls, folder: str, disks: Any) -> Overlays:
        """The overlays of a commit that has to be repeated. The disks may be served on other sockets by now."""
        sockets = _sockets(disks)
        state = read_state(folder)
        if state.get("state") != READY:
            raise WorkerError("nothing_to_commit", f"{folder} holds no change that has to be committed")
        missing = [name for name in state["disks"] if name not in sockets]
        if missing:
            raise WorkerError("bad_request", f"The commit needs the disks {', '.join(missing)} too")
        overlays = [Overlay(name, os.path.join(folder, file), sockets[name]) for name, file in state["disks"].items()]
        return cls(folder, overlays, state.get("report"))

    def _save(self, state: str) -> None:
        record = {
            "state": state,
            "disks": {overlay.name: os.path.basename(overlay.path) for overlay in self.overlays},
            "report": self.report,
        }
        path = os.path.join(self.folder, STATE_FILE)
        with open(path + ".new", "w", encoding="utf-8") as handle:
            json.dump(record, handle)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(path + ".new", path)
        _written(self.folder)

    def mark_ready(self, report: Mapping[str, Any]) -> None:
        """From here on the change is complete and survives a crash of the server."""
        for overlay in self.overlays:
            _written(overlay.path)
        self.report = dict(report)
        self._save(READY)

    def commit(self, cancelled: threading.Event, progress: Callable[[float], None]) -> None:
        """Writes the changed blocks to the disks. progress gets the percentage of all of them together."""
        sizes = [max(overlay.changed_bytes, 1) for overlay in self.overlays]
        written = 0
        for overlay, size in zip(self.overlays, sizes):
            share, done = size / sum(sizes), 100 * written / sum(sizes)
            _run("qemu-img", "rebase", "-u", "-f", "qcow2", "-b", _disk_url(overlay.socket), "-F", "raw", overlay.path)
            _commit_one(overlay, cancelled, lambda percent: progress(done + percent * share))
            written += size
        progress(100.0)

    def remove(self) -> None:
        shutil.rmtree(self.folder, ignore_errors=True)


def _commit_one(overlay: Overlay, cancelled: threading.Event, progress: Callable[[float], None]) -> None:
    """-d leaves the overlay as it is, so that the commit can be repeated.

    The commit ends with this process: one left behind could still write when the repeated one is done and the VM runs.
    """
    command = ["setpriv", "--pdeathsig", "KILL", "qemu-img", "commit", "-p", "-d", "-f", "qcow2", overlay.path]
    log = overlay.path + ".log"
    with open(log, "wb") as errors:
        process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=errors)
    os.set_blocking(process.stdout.fileno(), False)
    shown, last = b"", -1.0
    try:
        while process.poll() is None:
            if cancelled.is_set():
                raise WorkerError("cancelled", "The commit was stopped: it has to be repeated before the VM is started")
            shown = (shown + (process.stdout.read() or b""))[-64:]
            found = PROGRESS.findall(shown)
            if found and float(found[-1]) > last:
                last = float(found[-1])
                progress(last)
            time.sleep(POLL_SECONDS)
    finally:
        if process.poll() is None:
            process.terminate()
            with contextlib.suppress(subprocess.TimeoutExpired):
                process.wait(STOP_SECONDS)
            process.kill()
            process.wait()
        process.stdout.close()
    if process.returncode:
        said = Path(log).read_text(encoding="utf-8", errors="replace").strip().splitlines()
        text = f"The change of the guest did not reach disk {overlay.name}: {said[-1] if said else process.returncode}"
        raise WorkerError("commit_failed", f"{text}. Repeat the commit before the VM is started")
