# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""The FLR worker of a file-level restore session, as abr-core starts and drives it.

The worker is a process of its own for each session, run by the system Python in isolated mode, since it needs
Debian's python3-guestfs and nothing of abr-core. This module gives it the disks of a restore
point from restore_chains, starts it with a socket pair, a folder and a log, sends its commands and waits for their
answers, reads its archives from a pipe passed along with the command, and stops what workers of an earlier server
left behind.

A worker ends with its session's folder when it is closed, when this process goes away and the socket pair closes,
and on SIGTERM. The log beside the folder stays for the caller to keep or remove.
"""

from __future__ import annotations

import contextlib
import itertools
import json
import logging
import os
import re
import shutil
import signal
import socket
import subprocess
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping, Self

from python.srv.services.restore_chains import DiskChain, PluginArguments

logger = logging.getLogger(__name__)

WORKER_PATH = Path(__file__).resolve().parents[1] / "flr" / "worker.py"
PID_FILE = "worker.pid"
ANSWER_SECONDS = 900
CLOSE_SECONDS = 30
SESSION_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
WORKER_PATH_ENV = {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8"}


class FlrWorkerError(RuntimeError):
    """A refused or failed command, with the worker's code: not_found, busy, cancelled, timeout, ended and others."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _setting(name: str, default: str) -> str:
    return (os.environ.get(name) or "").strip() or default


def _int_setting(name: str, default: int) -> int:
    try:
        value = int(_setting(name, str(default)))
        return value if value > 0 else default
    except ValueError:
        logger.warning("Invalid %s=%r; using %s", name, os.environ.get(name), default)
        return default


@dataclass(frozen=True)
class WorkerSettings:
    """How workers start: the Python with python3-guestfs, the plugin, the folders, the appliance's memory and the
    plugin's block cache. kvm "off" makes the appliance use TCG even where KVM is available."""

    python: str = "/usr/bin/python3"
    plugin: str = "/opt/altastor-backup/tools/nbdkit-abr-plugin/nbdkit-abr-plugin.so"
    nbdkit: str = "nbdkit"
    base_dir: str = "/var/lib/altastor-backup/flr"
    cache_dir: str = "/var/cache/altastor-backup/flr"
    memsize_mib: int = 512
    cache_size: str = "256M"
    cache_chunks: int = 256
    open_seconds: int = 300
    kvm: str = "auto"

    @classmethod
    def from_environment(cls) -> WorkerSettings:
        base = cls()
        return cls(
            python=_setting("ALTASTOR_FLR_PYTHON", base.python),
            plugin=_setting("ALTASTOR_FLR_PLUGIN", base.plugin),
            nbdkit=_setting("ALTASTOR_FLR_NBDKIT", base.nbdkit),
            base_dir=_setting("ALTASTOR_FLR_DIR", base.base_dir),
            cache_dir=_setting("ALTASTOR_FLR_GUESTFS_CACHE_DIR", base.cache_dir),
            memsize_mib=_int_setting("ALTASTOR_FLR_GUESTFS_MEMORY_MIB", base.memsize_mib),
            cache_size=_setting("ALTASTOR_FLR_CACHE_SIZE", base.cache_size),
            cache_chunks=_int_setting("ALTASTOR_FLR_CACHE_CHUNKS", base.cache_chunks),
            open_seconds=_int_setting("ALTASTOR_FLR_OPEN_SECONDS", base.open_seconds),
        )


def worker_disks(chains: list[DiskChain], arguments: list[PluginArguments]) -> list[dict]:
    """The disks the worker attaches, in the order of the restore point: each data disk with nbdkit-abr-plugin's
    parameters and, apart from them, its secrets. PVE's efidisk and tpmstate hold no file systems and stay out."""
    if len(chains) != len(arguments):
        raise ValueError("Each disk's chain needs its plugin arguments")
    return [
        {"name": chain.name, "parameters": list(argument.parameters), "secrets": dict(argument.secrets)}
        for chain, argument in zip(chains, arguments)
        if not chain.firmware
    ]


@dataclass
class _Pending:
    done: threading.Event = field(default_factory=threading.Event)
    answer: dict | None = None


class GuestWorker:
    """One running worker. Requests may come from several threads; the worker runs them one at a time.

    script is the file the worker runs, name what its messages and its log call it."""

    script = WORKER_PATH
    name = "FLR worker"

    def __init__(
        self,
        session_id: str,
        process: subprocess.Popen,
        sock: socket.socket,
        work_dir: Path,
        log_path: Path,
        settings: WorkerSettings,
        on_event: Callable[[dict], None] | None = None,
    ) -> None:
        self.session_id = session_id
        self.process = process
        self.sock = sock
        self.work_dir = work_dir
        self.log_path = log_path
        self.settings = settings
        self.on_event = on_event
        self.ids = itertools.count(1)
        self.pending: dict[int, _Pending] = {}
        self.lock = threading.Lock()
        self.send_lock = threading.Lock()
        self.ended = threading.Event()
        self.end_message = ""
        self.reader = threading.Thread(target=self._read, name=f"flr-{session_id}", daemon=True)
        self.reader.start()

    @classmethod
    def start(
        cls,
        session_id: str,
        settings: WorkerSettings | None = None,
        on_event: Callable[[dict], None] | None = None,
    ) -> Self:
        """Starts the worker of a session in a new folder under the settings' base folder; open gives it the disks."""
        settings = settings or WorkerSettings.from_environment()
        if not SESSION_NAME.fullmatch(session_id):
            raise ValueError(f"{session_id!r} cannot name a session's folder")
        base = Path(settings.base_dir)
        base.mkdir(mode=0o750, parents=True, exist_ok=True)
        work_dir = base / session_id
        work_dir.mkdir(mode=0o700)
        log_path = base / f"{session_id}.log"
        parent_end, worker_end = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        command = [
            settings.python, "-I", str(cls.script), "--fd", str(worker_end.fileno()), "--parent", str(os.getpid()),
        ]
        environment = {**WORKER_PATH_ENV, "HOME": str(work_dir), "TMPDIR": str(work_dir)}
        try:
            with open(log_path, "ab") as log:
                process = subprocess.Popen(
                    command,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=log,
                    pass_fds=(worker_end.fileno(),),
                    env=environment,
                    cwd=work_dir,
                    # Signals to the server's process group, such as a Ctrl-C in a terminal, do not reach the worker:
                    # it ends when the socket pair closes.
                    start_new_session=True,
                )
        except OSError as exc:
            parent_end.close()
            shutil.rmtree(work_dir, ignore_errors=True)
            raise FlrWorkerError(
                "not_installed", f"The {cls.name} did not start with {settings.python}: {exc}"
            ) from None
        finally:
            worker_end.close()
        (work_dir / PID_FILE).write_text(f"{process.pid}\n", encoding="ascii")
        return cls(session_id, process, parent_end, work_dir, log_path, settings, on_event)

    # Requests

    def request(self, cmd: str, *, timeout: float | None = None, **fields: Any) -> dict:
        return self._wait(self._send(cmd, fields), cmd, timeout)

    def cancel(self) -> dict:
        """Stops the running command: it answers cancelled, and the session stays open."""
        try:
            return self.request("cancel", timeout=10)
        except FlrWorkerError:
            return {}

    def close(self, timeout: float = CLOSE_SECONDS) -> None:
        """Closes the session: the worker stops the appliance and the nbdkits and removes the session's folder."""
        if not self.ended.is_set():
            with contextlib.suppress(FlrWorkerError):
                self.request("close", timeout=timeout)
        try:
            self.process.wait(timeout)
        except subprocess.TimeoutExpired:
            self.kill()
        self._finish()

    def kill(self) -> None:
        """Ends the worker at once. Its nbdkits end with it, and libguestfs's recovery process stops qemu."""
        with contextlib.suppress(OSError):
            self.process.kill()
        with contextlib.suppress(subprocess.TimeoutExpired):
            self.process.wait(10)
        self._finish()

    @property
    def alive(self) -> bool:
        return self.process.poll() is None and not self.ended.is_set()

    def log_tail(self, limit: int = 4000) -> str:
        try:
            with open(self.log_path, "rb") as handle:
                handle.seek(0, os.SEEK_END)
                handle.seek(max(0, handle.tell() - limit))
                return handle.read().decode("utf-8", "replace").strip()
        except OSError:
            return ""

    # The channel

    def _send(self, cmd: str, fields: Mapping[str, Any], fd: int | None = None) -> tuple[int, _Pending]:
        command_id = next(self.ids)
        pending = _Pending()
        with self.lock:
            if self.ended.is_set():
                raise FlrWorkerError("ended", self._ended_message())
            self.pending[command_id] = pending
        data = (json.dumps({"id": command_id, "cmd": cmd, **fields}) + "\n").encode()
        try:
            with self.send_lock:
                sent = socket.send_fds(self.sock, [data], [fd]) if fd is not None else 0
                self.sock.sendall(data[sent:])
        except OSError as exc:
            with self.lock:
                self.pending.pop(command_id, None)
            raise FlrWorkerError("ended", f"The {self.name} cannot be reached: {exc}") from None
        return command_id, pending

    def _wait(self, sent: tuple[int, _Pending], cmd: str, timeout: float | None) -> dict:
        command_id, pending = sent
        if not pending.done.wait(timeout or ANSWER_SECONDS):
            with self.lock:
                self.pending.pop(command_id, None)
            raise FlrWorkerError("timeout", f"The {self.name} did not answer {cmd} in time")
        answer = pending.answer
        if answer is None:
            raise FlrWorkerError("ended", self._ended_message())
        if answer.get("ok"):
            return answer.get("result") or {}
        error = answer.get("error") or {}
        raise FlrWorkerError(str(error.get("code") or "failed"), str(error.get("message") or f"{cmd} failed"))

    def _read(self) -> None:
        buffer = b""
        try:
            while True:
                data = self.sock.recv(1 << 16)
                if not data:
                    break
                buffer += data
                while b"\n" in buffer:
                    line, _, buffer = buffer.partition(b"\n")
                    if line.strip():
                        self._handle(json.loads(line))
        except (OSError, ValueError) as exc:
            logger.warning("%s of session %s: the channel failed: %s", self.name, self.session_id, exc)
        finally:
            with self.lock:
                self.ended.set()
                pending, self.pending = list(self.pending.values()), {}
            for waiting in pending:
                waiting.done.set()

    def _handle(self, message: dict) -> None:
        if "event" in message:
            if message.get("event") == "ended":
                self.end_message = str(message.get("message") or "")
            if self.on_event is not None:
                try:
                    self.on_event(message)
                except Exception:  # noqa: BLE001 - a listener's failure must not stop the channel
                    logger.exception("%s of session %s: an event listener failed", self.name, self.session_id)
            return
        with self.lock:
            pending = self.pending.pop(message.get("id"), None)
        if pending is not None:
            pending.answer = message
            pending.done.set()

    def _ended_message(self) -> str:
        if self.end_message:
            return self.end_message
        tail = self.log_tail(600)
        return f"The {self.name} ended" + (f": {tail.splitlines()[-1]}" if tail else "")

    def _finish(self) -> None:
        with contextlib.suppress(OSError):
            self.sock.close()
        shutil.rmtree(self.work_dir, ignore_errors=True)


class FlrWorker(GuestWorker):
    """The worker of one file-level restore session."""

    def open(self, disks: list[dict], *, timeout: float | None = None) -> dict:
        """Serves the disks and opens them: the answer holds the operating systems and the volumes found."""
        settings = self.settings
        return self.request(
            "open",
            timeout=timeout or settings.open_seconds + 60,
            session=self.session_id,
            work_dir=str(self.work_dir),
            plugin=settings.plugin,
            nbdkit=settings.nbdkit,
            disks=disks,
            memsize=settings.memsize_mib,
            cache_size=settings.cache_size,
            cache_chunks=settings.cache_chunks,
            cache_dir=settings.cache_dir,
            kvm=settings.kvm,
            open_seconds=settings.open_seconds,
        )

    def volumes(self) -> dict:
        return self.request("volumes")

    def list(self, volume: str, path: str, *, cursor: str | None = None, limit: int = 1000) -> dict:
        return self.request("list", volume=volume, path=path, cursor=cursor, limit=limit)

    def entry(self, volume: str, path: str) -> dict:
        return self.request("entry", volume=volume, path=path)

    def find(self, volume: str, path: str, pattern: str, **limits: Any) -> dict:
        return self.request("find", volume=volume, path=path, pattern=pattern, **limits)

    def size(self, items: list[Mapping[str, str]], **limits: Any) -> dict:
        return self.request("size", items=list(items), **limits)

    def archive(
        self,
        items: list[Mapping[str, str]],
        archive_format: str,
        sink: Callable[[bytes], Any],
        *,
        compression: str = "deflate",
        timeout: float | None = None,
    ) -> dict:
        """Streams a tar.gz or zip of the selection to sink as the worker writes it, then gives the worker's tally.

        When sink raises, the pipe closes, the worker stops writing and the error goes on to the caller.
        """
        reader, writer = os.pipe()
        try:
            pending = self._send(
                "archive", {"items": list(items), "format": archive_format, "compression": compression}, fd=writer
            )
        finally:
            os.close(writer)
        try:
            with os.fdopen(reader, "rb", buffering=0) as pipe:
                while True:
                    chunk = pipe.read(1 << 20)
                    if not chunk:
                        break
                    sink(chunk)
        except BaseException:
            with contextlib.suppress(FlrWorkerError):
                self._wait(pending, "archive", CLOSE_SECONDS)
            raise
        return self._wait(pending, "archive", timeout)


def _worker_of(folder: Path) -> int:
    """The process of a running worker that holds the folder, or 0."""
    try:
        pid = int((folder / PID_FILE).read_text(encoding="ascii").strip())
        command = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")
    except (OSError, ValueError):
        return 0
    return pid if str(WORKER_PATH.name).encode() in b" ".join(command) else 0


def remove_leftovers(base_dir: str | os.PathLike | None = None) -> list[str]:
    """Stops the workers and removes the session folders that an earlier server left, when it was killed or a worker
    died. Run at server start, before any session opens. Logs stay."""
    base = Path(base_dir or WorkerSettings.from_environment().base_dir)
    removed: list[str] = []
    if not base.is_dir():
        return removed
    for folder in base.iterdir():
        if not folder.is_dir() or folder.is_symlink():
            continue
        pid = _worker_of(folder)
        if pid:
            with contextlib.suppress(OSError):
                os.kill(pid, signal.SIGKILL)
        shutil.rmtree(folder, ignore_errors=True)
        removed.append(folder.name)
    return removed
