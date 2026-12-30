# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""Resource-bounded subprocess execution for the data mover.

The orchestrator spawns ``abr-vmdk-tool`` once per disk. Historically these were
run with ``subprocess.run(..., capture_output=True)``, which buffers the entire
stdout/stderr of the mover in RAM. A chatty mover on a large disk can emit
hundreds of MB to GBs of progress text, and with several backups in flight that
output is the dominant memory sink that drives the host into OOM (see the
resource-exhaustion incident: two concurrent backups taking the VM down).

``run_capped`` is a drop-in replacement for the ``subprocess.run`` calls used by
the backup/restore services. It:

* streams stdout/stderr to temp files,
* returns only a bounded tail of each stream as ``.stdout`` / ``.stderr`` so the
  existing diagnostics/logging code keeps working, and frees the space of what is
  older than that tail while the tool runs. The temp folder is in memory by
  default, so the files must stay small as well,
* preserves ``TimeoutExpired`` semantics (with the captured tail attached),
* optionally wraps the command with ``nice``/``ionice`` so a backup cannot
  starve the co-located API + MongoDB for CPU/IO,
* optionally reports the tool's own "NN% (block)" progress lines live via an
  ``on_progress`` callback, instead of callers only ever seeing the
  before/after milestones around the whole subprocess call, and what a backup
  says it is going to read via ``on_totals``.

Limits are configurable via environment variables (defaults in defaults.env):

* ``BACKUP_TOOL_MAX_CAPTURE_BYTES`` — max bytes kept per stream.
* ``BACKUP_TOOL_NICE``             — ``nice`` increment, "" disables.
* ``BACKUP_TOOL_IONICE_CLASS``     — ``ionice`` class, "" disables.
"""

from __future__ import annotations

import contextlib
import ctypes
import logging
import os
import re
import shutil
import signal
import subprocess
import tempfile
import time
from dataclasses import dataclass
from typing import IO, Any, Callable, Mapping, Sequence

from .server_defaults import env_int
from .tcp_counters import process_tcp_bytes

logger = logging.getLogger(__name__)

_TRUNCATION_NOTICE = "...[output truncated: showing last {kept} of {total} bytes]...\n"
# abr-vmdk-tool reports a bare percentage ("42%"); other movers append a block
# index ("42% (1234)"). The index is therefore OPTIONAL -- requiring it meant
# the real tool's output never matched, on_progress never fired, and the console
# progress bar sat at each stage's base value until the stage ended.
_PROGRESS_LINE_PATTERN = re.compile(rb"(\d{1,3})%(?:\s*\((\d+)\))?")
_TOTALS_LINE_PATTERN = re.compile(rb"Data to read: (\d+) bytes in (\d+) range\(s\)")


DATA_PATH_ACTIVITY_BYTES = 64 * 1024
DATA_PATH_NOTICE_SECONDS = 30
KILLED_WAIT_SECONDS = 60


class DataPathStalled(RuntimeError):
    """No data moved for too long. on_storage tells that the process waited for a file system or a disk of this server,
    such as a mounted share, and not for its peer on the network."""

    def __init__(
        self, idle_seconds: float, stdout: str | bytes = "", stderr: str | bytes = "", *, on_storage: bool = False
    ) -> None:
        super().__init__(f"no data moved for {int(idle_seconds)}s")
        self.idle_seconds = idle_seconds
        self.on_storage = on_storage
        self.stdout = stdout
        self.stderr = stderr


def _process_io_bytes(pid: int) -> int | None:
    try:
        with open(f"/proc/{pid}/io", encoding="ascii") as handle:
            counters = dict(line.split(":", 1) for line in handle if ":" in line)
        return int(counters["rchar"]) + int(counters["wchar"])
    except (OSError, KeyError, ValueError):
        return None


# The system calls in which a file keeps a process waiting, by machine, and the one that closes it.
_FILE_CALLS = {
    # read, write, pread64, pwrite64, readv, writev, fsync, fdatasync, sync_file_range
    "x86_64": ({0, 1, 17, 18, 19, 20, 74, 75, 277}, 3),
    "aarch64": ({63, 64, 67, 68, 65, 66, 82, 83, 84}, 57),
}


def _thread_waits_for_storage(process: str, thread: str) -> bool:
    """Whether a file system or a disk holds a thread up.

    Such a wait does not always show as an uninterruptible one ("D"): a thread that sends its data to a share itself
    waits like one that sends to any other peer. The call it is in tells the two apart, by what it works on.
    """
    with open(f"{process}/task/{thread}/stat", encoding="utf-8", errors="replace") as handle:
        if handle.read().rpartition(")")[2].split()[:1] == ["D"]:
            return True
    with open(f"{process}/task/{thread}/syscall", encoding="ascii") as handle:
        call = handle.read().split()
    calls, close = _FILE_CALLS.get(os.uname().machine, (set(), None))
    if not call or not call[0].isdigit():
        return False
    number = int(call[0])
    # A file that is being closed is not in the list of open ones any more. Closing a connection never waits.
    return number == close or (number in calls and os.readlink(f"{process}/fd/{int(call[1], 16)}").startswith("/"))


def _waits_for_storage(pid: int) -> bool:
    process = f"/proc/{pid}"
    try:
        threads = os.listdir(f"{process}/task")
    except OSError:
        return False
    for thread in threads:
        # A thread may end meanwhile, and the kernel may refuse to tell what it does
        with contextlib.suppress(OSError):
            if _thread_waits_for_storage(process, thread):
                return True
    return False


class _StallWatch:
    """Ends a process that has moved no data for stall_seconds, through its files or its TCP connections.

    The time in which a file system of this server holds the process up is counted apart, up to storage_stall_seconds:
    a slow share needs longer, and one that was away usually comes back. Only data that moves sets the two back, so a
    process that is held up now by the one and now by the other is given up too.
    """

    def __init__(
        self,
        pid: int,
        stall_seconds: float,
        on_stall: Callable[[float], None] | None,
        storage_stall_seconds: float | None = None,
        on_storage_stall: Callable[[float], None] | None = None,
    ) -> None:
        self.pid = pid
        self.stall_seconds = stall_seconds
        self.on_stall = on_stall
        self.storage_stall_seconds = storage_stall_seconds
        self.on_storage_stall = on_storage_stall
        self.notice_seconds = DATA_PATH_NOTICE_SECONDS
        self.mark = _process_io_bytes(pid)
        self.network_mark: dict[int, int] | None = None
        self._moved()

    def _moved(self) -> None:
        self.checked_at = time.monotonic()
        self.idle = {False: 0.0, True: 0.0}
        self.notices = {False: 0, True: 0}

    def _network_moved(self) -> bool:
        """Whether the connections carried data since they were last marked. Asked only while the files are quiet."""
        carried = process_tcp_bytes(self.pid)
        if carried is None:
            return False
        if self.network_mark is None:
            self.network_mark = carried
            return False
        moved = sum(max(0, count - self.network_mark.get(inode, 0)) for inode, count in carried.items())
        if moved < DATA_PATH_ACTIVITY_BYTES:
            return False
        self.network_mark = carried
        return True

    def progressed(self) -> None:
        """The process said that it got further, which counts as data moved where the kernel does not tell."""
        self._moved()

    def check(self) -> None:
        counter = _process_io_bytes(self.pid)
        files_moved = counter is None or self.mark is None or counter - self.mark >= DATA_PATH_ACTIVITY_BYTES
        if files_moved or self._network_moved():
            self.mark = counter
            if files_moved:
                self.network_mark = None
            self._moved()
            return
        now = time.monotonic()
        on_storage = self.storage_stall_seconds is not None and _waits_for_storage(self.pid)
        self.idle[on_storage] += now - self.checked_at
        self.checked_at = now
        idle = self.idle[on_storage]
        limit, notify = (
            (self.storage_stall_seconds, self.on_storage_stall) if on_storage else (self.stall_seconds, self.on_stall)
        )
        if idle >= limit:
            raise DataPathStalled(idle, on_storage=on_storage)
        if notify is not None and idle >= self.notice_seconds * (self.notices[on_storage] + 1):
            self.notices[on_storage] += 1
            try:
                notify(idle)
            except Exception:
                logger.warning("on_stall callback raised; ignoring.", exc_info=True)


class ProcessCancelled(RuntimeError):
    pass


def _end_process(proc: subprocess.Popen, grace_seconds: float) -> None:
    proc.terminate()
    try:
        proc.wait(timeout=grace_seconds)
    except subprocess.TimeoutExpired:
        proc.kill()
        _wait_for_killed(proc)


def _wait_for_killed(proc: subprocess.Popen) -> None:
    """Wait for a killed process, but not for good: one that a file system holds in the kernel ends only once that
    lets it go, which a share that is away may never do."""
    try:
        proc.wait(timeout=KILLED_WAIT_SECONDS)
    except subprocess.TimeoutExpired:
        logger.warning(
            "Process %d was killed, but a file system of this server still holds it; going on without waiting for it",
            proc.pid,
        )

_DEFAULT_PROGRESS_POLL_SECONDS = 1.0
_READ_BLOCK_BYTES = 1 << 16


def _max_capture_bytes() -> int:
    return env_int("BACKUP_TOOL_MAX_CAPTURE_BYTES")


def _nice_prefix() -> list[str]:
    """Build an optional ``nice``/``ionice`` prefix, skipping unavailable tools."""
    prefix: list[str] = []

    nice_raw = os.environ["BACKUP_TOOL_NICE"].strip()
    if nice_raw and shutil.which("nice"):
        try:
            int(nice_raw)
            prefix += ["nice", "-n", nice_raw]
        except ValueError:
            logger.warning("Invalid BACKUP_TOOL_NICE=%r; skipping nice.", nice_raw)

    ionice_raw = os.environ["BACKUP_TOOL_IONICE_CLASS"].strip()
    if ionice_raw and shutil.which("ionice"):
        try:
            int(ionice_raw)
            prefix += ["ionice", "-c", ionice_raw]
        except ValueError:
            logger.warning("Invalid BACKUP_TOOL_IONICE_CLASS=%r; skipping ionice.", ionice_raw)

    return prefix


_WARNED_NO_STDBUF = False


def _progress_prefix() -> list[str]:
    global _WARNED_NO_STDBUF
    if shutil.which("stdbuf"):
        # -o0 (unbuffered), NOT -oL: the mover separates progress updates with a
        # carriage return and only emits a newline when the whole transfer ends,
        # and line buffering flushes on newline only -- so -oL held every update
        # in the child's buffer until the run was over.
        return ["stdbuf", "-o0"]
    if not _WARNED_NO_STDBUF:
        logger.warning(
            "stdbuf not found; on_progress updates will only arrive once the "
            "tool's own stdout buffer flushes (typically at exit), not live."
        )
        _WARNED_NO_STDBUF = True
    return []


def _read_tail(handle, max_bytes: int, text: bool):
    total = os.fstat(handle.fileno()).st_size
    start = max(0, total - max_bytes)
    data = _read_from(handle, start)
    truncated = start > 0
    if text:
        out = data.decode("utf-8", errors="replace")
        if truncated:
            out = _TRUNCATION_NOTICE.format(kept=len(data), total=total) + out
        return out
    if truncated:
        return _TRUNCATION_NOTICE.format(kept=len(data), total=total).encode() + data
    return data


def _read_from(handle, pos: int) -> bytes:
    fd = handle.fileno()
    end = os.fstat(fd).st_size
    parts: list[bytes] = []
    while pos < end and (data := os.pread(fd, min(_READ_BLOCK_BYTES, end - pos), pos)):
        parts.append(data)
        pos += len(data)
    return b"".join(parts)


_FALLOC_FL_KEEP_SIZE = 0x01
_FALLOC_FL_PUNCH_HOLE = 0x02
_LIBC = ctypes.CDLL(None, use_errno=True)
_LIBC.fallocate.argtypes = (ctypes.c_int, ctypes.c_int, ctypes.c_int64, ctypes.c_int64)


def _free_file_space(descriptor: int, start: int, length: int) -> bool:
    """Give back the space of a part of a file. The size of the file and the place where its writer writes stay."""
    if _LIBC.fallocate(descriptor, _FALLOC_FL_PUNCH_HOLE | _FALLOC_FL_KEEP_SIZE, start, length) == 0:
        return True
    logger.debug("Old tool output keeps its space: %s", os.strerror(ctypes.get_errno()))
    return False


class _OldOutput:
    """The output older than the tail that is returned. Nobody reads it, so its space is freed while the tool runs."""

    def __init__(self, handles: Sequence[IO[bytes]], keep_bytes: int) -> None:
        self._freed = {handle: 0 for handle in handles}
        self._keep_bytes = max(keep_bytes, _READ_BLOCK_BYTES)

    def freed(self, handle: IO[bytes]) -> int:
        return self._freed[handle]

    def free(self) -> None:
        for handle, freed in self._freed.items():
            until = os.fstat(handle.fileno()).st_size - self._keep_bytes
            if until - freed >= self._keep_bytes and _free_file_space(handle.fileno(), freed, until - freed):
                self._freed[handle] = until


def _wait_with_progress(
    proc: subprocess.Popen,
    out_f,
    on_progress: Callable[[int, int], None],
    poll_seconds: float,
    timeout: float | None,
    old_output: _OldOutput,
    should_cancel: Callable[[], bool] | None = None,
    stall_watch: _StallWatch | None = None,
    on_totals: Callable[[int, int], None] | None = None,
) -> None:
    deadline = time.monotonic() + timeout if timeout is not None else None
    pos = 0
    last_reported: tuple[int, int] | None = None
    while True:
        finished = proc.poll() is not None
        pos = max(pos, old_output.freed(out_f))
        chunk = _read_from(out_f, pos)
        if chunk:
            if finished:
                usable = chunk
            else:
                # Progress updates are CR-separated ("20%\r41%\r..."), with a
                # newline only at the very end, so splitting on newline alone
                # held them all back to the end of the run. Cut at the last
                # separator of EITHER kind so a half-written "4" of "42%" is
                # never read as "4%".
                cut = max(chunk.rfind(b"\n"), chunk.rfind(b"\r"))
                usable = chunk[: cut + 1] if cut != -1 else b""
            if usable:
                pos += len(usable)
                totals = _TOTALS_LINE_PATTERN.search(usable) if on_totals is not None else None
                if totals is not None:
                    try:
                        on_totals(int(totals.group(1)), int(totals.group(2)))
                    except Exception:
                        if should_cancel is not None and should_cancel():
                            raise ProcessCancelled("cancellation requested") from None
                        logger.warning("on_totals callback raised; ignoring.", exc_info=True)
                match = None
                for match in _PROGRESS_LINE_PATTERN.finditer(usable):
                    pass
                if match is not None:
                    percent = int(match.group(1))
                    block_index = int(match.group(2)) if match.group(2) is not None else 0
                    if (percent, block_index) != last_reported:
                        last_reported = (percent, block_index)
                        if stall_watch is not None:
                            stall_watch.progressed()
                        try:
                            on_progress(percent, block_index)
                        except Exception:
                            if should_cancel is not None and should_cancel():
                                raise ProcessCancelled("cancellation requested") from None
                            logger.warning("on_progress callback raised; ignoring.", exc_info=True)
        if finished:
            return
        if should_cancel is not None and should_cancel():
            raise ProcessCancelled("cancellation requested")
        if deadline is not None and time.monotonic() >= deadline:
            raise subprocess.TimeoutExpired(proc.args, timeout)
        if stall_watch is not None:
            stall_watch.check()
        old_output.free()
        time.sleep(poll_seconds)


def _wait_for_end(
    proc: subprocess.Popen,
    poll_seconds: float,
    timeout: float | None,
    old_output: _OldOutput,
    should_cancel: Callable[[], bool] | None = None,
    stall_watch: _StallWatch | None = None,
) -> None:
    deadline = time.monotonic() + timeout if timeout is not None else None
    while proc.poll() is None:
        if should_cancel is not None and should_cancel():
            raise ProcessCancelled("cancellation requested")
        remaining = deadline - time.monotonic() if deadline is not None else poll_seconds
        if remaining <= 0:
            raise subprocess.TimeoutExpired(proc.args, timeout)
        if stall_watch is not None:
            stall_watch.check()
        old_output.free()
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=min(poll_seconds, remaining))


@dataclass
class CompletedProcess:
    """Mirror of ``subprocess.CompletedProcess`` for the fields callers use."""

    args: Sequence[str]
    returncode: int
    stdout: str | bytes
    stderr: str | bytes


def _send_stdin(proc: subprocess.Popen, text: str) -> None:
    try:
        proc.stdin.write(text.encode("utf-8"))
        proc.stdin.flush()
    except BrokenPipeError:
        pass
    finally:
        try:
            proc.stdin.close()
        except BrokenPipeError:
            pass


def run_capped(
    command: Sequence[str],
    *,
    timeout: float | None = None,
    check: bool = False,
    text: bool = True,
    nice: bool = True,
    max_capture_bytes: int | None = None,
    # Accepted for drop-in compatibility with subprocess.run; capture is always on.
    capture_output: bool = True,
    on_progress: Callable[[int, int], None] | None = None,
    on_totals: Callable[[int, int], None] | None = None,
    progress_poll_seconds: float = _DEFAULT_PROGRESS_POLL_SECONDS,
    should_cancel: Callable[[], bool] | None = None,
    stall_seconds: float | None = None,
    on_stall: Callable[[float], None] | None = None,
    storage_stall_seconds: float | None = None,
    on_storage_stall: Callable[[float], None] | None = None,
    stdin_text: str | None = None,
    stdin: IO[bytes] | int | None = None,
    env: Mapping[str, str] | None = None,
    cwd: str | None = None,
    own_process_group: bool = False,
    **_ignored,
) -> CompletedProcess:
    """Run ``command`` capturing only a bounded tail of stdout/stderr.

    Drop-in for ``subprocess.run(cmd, check=False, capture_output=True,
    text=True, timeout=...)`` but with RAM bounded to ``max_capture_bytes`` per
    stream. Raises ``subprocess.TimeoutExpired`` (with captured tail) on timeout
    and ``subprocess.CalledProcessError`` when ``check`` and a non-zero exit.

    If ``on_progress`` is given, it's called with ``(percent, block_index)``
    each time the tool prints a new "NN% (block)" line, so callers can surface
    the tool's own progress instead of just the two-line
    started/finished milestones ``proc.wait()`` alone allows for.

    ``on_totals`` goes with it: it's called with ``(bytes, ranges)`` when a
    backup says what it is going to read, before the first percentage.

    ``stall_seconds`` ends a command that has moved no data for that long, and
    ``storage_stall_seconds`` replaces it for the time in which a file system
    of this server holds the command up.

    ``own_process_group`` starts the command in a process group of its own, and
    a timeout then kills the whole group, not only the command: for programs
    that start others, such as a shell script.
    """
    cap = max_capture_bytes if max_capture_bytes is not None else _max_capture_bytes()
    cmd = list(command)
    full_cmd = (_nice_prefix() + cmd) if nice else cmd
    if on_progress is not None:
        full_cmd = _progress_prefix() + full_cmd

    spawn: dict[str, Any] = {key: value for key, value in (("env", env), ("cwd", cwd)) if value is not None}
    if own_process_group:
        spawn["start_new_session"] = True
    if stdin is not None and stdin_text is None:
        spawn["stdin"] = stdin
    with tempfile.TemporaryFile() as out_f, tempfile.TemporaryFile() as err_f:
        if stdin_text is None:
            proc = subprocess.Popen(full_cmd, stdout=out_f, stderr=err_f, **spawn)
        else:
            proc = subprocess.Popen(full_cmd, stdin=subprocess.PIPE, stdout=out_f, stderr=err_f, **spawn)
            _send_stdin(proc, stdin_text)
        stall_watch = (
            _StallWatch(proc.pid, stall_seconds, on_stall, storage_stall_seconds, on_storage_stall) if stall_seconds else None
        )
        old_output = _OldOutput((out_f, err_f), cap)
        try:
            if on_progress is not None:
                _wait_with_progress(
                    proc,
                    out_f,
                    on_progress,
                    progress_poll_seconds,
                    timeout,
                    old_output,
                    should_cancel,
                    stall_watch,
                    on_totals,
                )
            else:
                _wait_for_end(proc, progress_poll_seconds, timeout, old_output, should_cancel, stall_watch)
        except ProcessCancelled:
            _end_process(proc, 30)
            raise
        except DataPathStalled as exc:
            _end_process(proc, 5)
            raise DataPathStalled(
                exc.idle_seconds,
                stdout=_read_tail(out_f, cap, text),
                stderr=_read_tail(err_f, cap, text),
                on_storage=exc.on_storage,
            ) from None
        except subprocess.TimeoutExpired:
            if own_process_group:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(proc.pid, signal.SIGKILL)
            else:
                proc.kill()
            _wait_for_killed(proc)
            raise subprocess.TimeoutExpired(
                cmd,
                timeout,
                output=_read_tail(out_f, cap, text),
                stderr=_read_tail(err_f, cap, text),
            )
        stdout = _read_tail(out_f, cap, text)
        stderr = _read_tail(err_f, cap, text)

    if check and proc.returncode != 0:
        raise subprocess.CalledProcessError(proc.returncode, cmd, output=stdout, stderr=stderr)

    return CompletedProcess(args=cmd, returncode=proc.returncode, stdout=stdout, stderr=stderr)


def describe_process_end(program: str, returncode: int) -> str:
    if returncode >= 0:
        return f"{program} exited with code {returncode}"
    number = -returncode
    try:
        return f"{program} was terminated by signal {number} ({signal.Signals(number).name})"
    except ValueError:
        return f"{program} was terminated by signal {number}"
