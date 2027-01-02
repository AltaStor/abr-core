# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""The worker that changes a guest for another platform, as abr-core starts and drives it.

It is started like the worker of a file-level restore and shares its settings: the Python, nbdkit-abr-plugin and the
appliance that libguestfs builds. Each run takes one command, so a worker is closed once it has answered.
"""

from __future__ import annotations

import contextlib
import logging
import os
import shutil
import threading
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Callable, Mapping

from python.srv.convert import overlays, payloads, profiles
from python.srv.core.storage_tool import APP_ROOT, REPO_ROOT
from python.srv.services.flr_worker import (
    CLOSE_SECONDS,
    FlrWorkerError,
    GuestWorker,
    WorkerSettings,
    _int_setting,
    _setting,
    remove_leftovers,
)

FOLDER_SETTING, MEMORY_SETTING = "ALTASTOR_CONVERT_DIR", "ALTASTOR_CONVERT_MEMORY_MIB"
PAYLOAD_SETTING, AGENT_SETTING = "ALTASTOR_CONVERT_PAYLOAD_DIR", "ALTASTOR_FIRST_BOOT_AGENT"
POLL_SECONDS = 0.5
# Answers that say all there is to say. The worker's log tells more about the others.
EXPECTED = frozenset({"guest_refused", "guest_full", "no_space", "registry_damaged", "agent_missing"})
LOG_KEPT = 3000

LOGGER = logging.getLogger(__name__)


class ConversionError(FlrWorkerError):
    """A refused or failed command, with the worker's code: guest_refused, step_failed, commit_failed, stopped and
    others."""


@dataclass(frozen=True)
class ConversionSettings:
    """folder holds the folders of the running workers and, apart from them, the overlays of each restore."""

    folder: Path
    worker: WorkerSettings

    @classmethod
    def from_environment(cls) -> ConversionSettings:
        folder = Path(_setting(FOLDER_SETTING, "/var/lib/altastor-backup/convert"))
        shared = WorkerSettings.from_environment()
        memory = _int_setting(MEMORY_SETTING, 1024)
        return cls(folder, replace(shared, base_dir=str(folder / "workers"), memsize_mib=memory))

    def overlays_of(self, session_id: str) -> Path:
        return self.folder / "overlays" / session_id


def payload_store() -> payloads.Store:
    """The vendors' files in the payload folder, and the agent that comes with abr-core."""
    configured = _setting(AGENT_SETTING, "")
    places = [root / "tools" / "abr-firstboot" / payloads.AGENT for root in (APP_ROOT, REPO_ROOT)]
    agents = [Path(configured)] if configured else places
    folder = Path(_setting(PAYLOAD_SETTING, "/var/lib/altastor-backup/payloads"))
    return payloads.Store(folder=folder, agent=next((agent for agent in agents if agent.is_file()), None))


class ConversionWorker(GuestWorker):
    script = Path(__file__).resolve().parents[1] / "convert" / "worker.py"
    name = "conversion worker"


def _run(
    command: str,
    session_id: str,
    fields: Mapping[str, Any],
    *,
    settings: ConversionSettings,
    on_event: Callable[[dict], None] | None,
    stopped: Callable[[], bool] | None,
) -> dict[str, Any]:
    """Runs one command in a worker of its own. The worker holds itself to its time limits, so this waits for it."""
    try:
        worker = ConversionWorker.start(session_id, settings.worker, on_event)
    except FlrWorkerError as exc:
        raise ConversionError(exc.code, exc.message) from None
    except OSError as exc:
        raise ConversionError("not_started", f"The conversion worker did not start: {exc}") from None
    finished = threading.Event()
    asked_to_stop = threading.Event()

    def watch() -> None:
        while not finished.wait(POLL_SECONDS):
            if stopped is not None and stopped():
                asked_to_stop.set()
                worker.close()
                return

    watcher = threading.Thread(target=watch, name=f"convert-stop-{session_id}", daemon=True)
    watcher.start()
    shared = settings.worker
    try:
        return worker.request(
            command,
            timeout=threading.TIMEOUT_MAX,
            work_dir=str(worker.work_dir),
            plugin=shared.plugin,
            nbdkit=shared.nbdkit,
            cache_size=shared.cache_size,
            cache_chunks=shared.cache_chunks,
            cache_dir=shared.cache_dir,
            memsize=shared.memsize_mib,
            kvm=shared.kvm,
            **fields,
        )
    except FlrWorkerError as exc:
        if asked_to_stop.is_set():
            raise ConversionError("stopped", "The conversion worker was stopped") from None
        if exc.code not in EXPECTED:
            text = "The conversion worker of session %s failed with %s: %s. The end of its log: %s"
            LOGGER.warning(text, session_id, exc.code, exc.message, worker.log_tail(LOG_KEPT) or "empty")
        raise ConversionError(exc.code, exc.message) from None
    finally:
        finished.set()
        watcher.join(CLOSE_SECONDS * 2)
        worker.close()
        with contextlib.suppress(OSError):
            os.unlink(worker.log_path)


def inspect(
    session_id: str,
    disks: list[dict[str, Any]],
    *,
    settings: ConversionSettings | None = None,
    on_event: Callable[[dict], None] | None = None,
    stopped: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    """What is on the disks of a restore point, as worker_disks gives them, and what rules a change of it out."""
    settings = settings or ConversionSettings.from_environment()
    return _run("inspect", session_id, {"disks": disks}, settings=settings, on_event=on_event, stopped=stopped)


def adapt(
    session_id: str,
    disks: list[dict[str, str]],
    choices: Mapping[str, Any],
    *,
    settings: ConversionSettings | None = None,
    on_event: Callable[[dict], None] | None = None,
    stopped: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    """Changes the guest on the disks of the new VM and answers the report.

    disks has the name of each disk and the Unix socket it is served on. choices are those of the session, with the
    firmware of the VM and its adapters: the label of each, its recorded MAC address and the new one, and what the
    source platform reported of it. The VM has to stay powered off until this has succeeded. When an earlier run of
    this session broke off in its commit, the disks are half changed, and that commit is repeated in place of a new
    change.
    """
    settings = settings or ConversionSettings.from_environment()
    run = {"settings": settings, "on_event": on_event, "stopped": stopped}
    folder = settings.overlays_of(session_id)
    places = {"disks": disks, "overlays": str(folder)}
    if not overlays.commit_pending(folder):
        target = profiles.platform(str(choices.get("target_platform")))
        given = payloads.choose(payload_store(), target).fields() if target else {}
        folder.parent.mkdir(mode=0o750, parents=True, exist_ok=True)
        try:
            _run("adapt", session_id, {**choices, **places, "session": session_id, "payloads": given}, **run)
        finally:
            # A worker that was killed could not remove the overlays of its unfinished change.
            if not overlays.commit_pending(folder):
                shutil.rmtree(folder, ignore_errors=True)
    return _run("commit", session_id, places, **run)["report"]


def commit_pending(session_id: str, settings: ConversionSettings | None = None) -> bool:
    """Whether the disks of the session's VM are half changed: the VM must not start before adapt ran again."""
    settings = settings or ConversionSettings.from_environment()
    return overlays.commit_pending(settings.overlays_of(session_id))


def discard(session_id: str, settings: ConversionSettings | None = None) -> None:
    """Drops what a session keeps for the repeat of its commit, once its VM is gone."""
    settings = settings or ConversionSettings.from_environment()
    shutil.rmtree(settings.overlays_of(session_id), ignore_errors=True)


def remove_stale(settings: ConversionSettings | None = None) -> list[str]:
    """Stops the workers an earlier server left and removes their folders and the overlays of unfinished changes. Run
    at server start. Answers the sessions whose commit has to be repeated: their overlays stay."""
    settings = settings or ConversionSettings.from_environment()
    remove_leftovers(settings.worker.base_dir)
    pending = []
    folder = settings.folder / "overlays"
    for kept in sorted(folder.iterdir()) if folder.is_dir() else []:
        if overlays.commit_pending(kept):
            pending.append(kept.name)
        elif kept.is_dir() and not kept.is_symlink():
            shutil.rmtree(kept, ignore_errors=True)
    return pending
