# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""The worker that changes a guest for another platform: one process for each restore, started by abr-core.

It runs the command loop of the file-level restore worker, and its disks come over NBD on Unix sockets too. It takes
one of three commands, and ends after it:

- inspect reads the disks of a restore point, which it serves with nbdkit-abr-plugin, or disks that are served already.
  Nothing is written. The answer says what is on them and what rules a change of the guest out.
- adapt changes the guest on the disks that the target serves. Everything it writes goes to a local overlay of each
  disk. The overlays are marked ready once every step has succeeded.
- commit writes ready overlays to their disks. One that broke off is repeated with the same command.

A stop or a crash during adapt therefore leaves the disks on the target as they were.
"""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path
from typing import Any

if not __package__:
    # Started by its path, in isolated mode. At the end of the path abr-core's folders hide no module of Python.
    sys.path.append(str(Path(__file__).resolve().parents[3]))

from python.srv.convert import appliance, first_boot, inspection, overlays, payloads, profiles, steps, support
from python.srv.convert.context import Context
from python.srv.flr import worker as flr
from python.srv.flr.worker import WorkerError, bad_request

COMMANDS = frozenset({"inspect", "adapt", "commit"})
OPEN_SECONDS = 300
# A commit is stopped when it makes no progress for this long, not for the time it takes.
COMMIT_STALL_SECONDS = 300
TCG_FACTOR = 5


class Conversion(flr.Appliance):
    """The disks and the appliance of one command, used from the engine thread only. The overlays have a folder of their
    own, which the end of the worker leaves alone."""

    # The commands

    def inspect(self, message: dict) -> dict:
        disks = message.get("disks")
        if not isinstance(disks, list) or not disks:
            raise bad_request("inspect needs the disks of the guest")
        started = time.monotonic()
        folder = self._open_folder(message)
        self._stage("disks", flr.SOCKET_WAIT_SECONDS * len(disks) + OPEN_SECONDS)
        drives = [appliance.nbd_drive(self._socket(number, disk, message)) for number, disk in enumerate(disks)]
        found = self._inspected(drives, message, folder)
        problems = {
            "refusals": [problem._asdict() for problem in support.refusals(found)],
            "warnings": [problem._asdict() for problem in support.warnings(found)],
        }
        return {**found, **problems, "kvm": self.kvm, "seconds": round(time.monotonic() - started, 2)}

    def adapt(self, message: dict) -> dict:
        started = time.monotonic()
        folder = self._open_folder(message)
        source, target, boot, network = self._hardware(message)
        self._stage("overlays", OPEN_SECONDS)
        changed = overlays.Overlays.create(str(message["overlays"]), message.get("disks"))
        try:
            report = self._change(changed, message, folder, (source, target, boot, network))
        except BaseException:
            changed.remove()
            raise
        report["changed_bytes"] = sum(overlay.changed_bytes for overlay in changed.overlays)
        report["seconds"] = round(time.monotonic() - started, 2)
        changed.mark_ready(report)
        return report

    def commit(self, message: dict) -> dict:
        self._open_folder(message)
        started = time.monotonic()
        changed = overlays.Overlays.load(str(message.get("overlays") or ""), message.get("disks"))
        self._stage("commit", COMMIT_STALL_SECONDS)

        def progress(percent: float) -> None:
            self._extend(COMMIT_STALL_SECONDS)
            self.emit("progress", percent=round(percent, 1))

        changed.commit(self.cancelled, progress)
        changed.remove()
        return {"report": changed.report, "seconds": round(time.monotonic() - started, 2)}

    # Their parts

    def _open_folder(self, message: dict) -> str:
        work = str(message.get("work_dir") or "")
        if not os.path.isabs(work) or not os.path.isdir(work):
            raise bad_request("The worker needs its folder, an absolute path that exists")
        self.work = work
        folder = os.path.join(work, "tmp")
        os.makedirs(folder, mode=0o700, exist_ok=True)
        return folder

    def _socket(self, number: int, disk: dict, message: dict) -> str:
        if disk.get("socket"):
            return str(disk["socket"])
        if not message.get("plugin"):
            raise bad_request("inspect needs the path of nbdkit-abr-plugin")
        self.servers.append(flr.start_disk(number, disk, message, self.work))
        return self.servers[-1].socket

    @staticmethod
    def _hardware(
        message: dict,
    ) -> tuple[profiles.PlatformProfile | None, profiles.PlatformProfile, profiles.Hardware, profiles.Hardware]:
        """The profiles of both platforms, and what the guest needs for the models of the target the user chose."""
        if not message.get("overlays"):
            raise bad_request("adapt needs a folder for the overlays")
        target = profiles.platform(str(message.get("target_platform")))
        if target is None:
            raise bad_request(f"There is no guest profile of {message.get('target_platform')}")
        try:
            boot = target.boot_hardware(str(message.get("disk_controller")), str(message.get("firmware")))
            network = target.network_hardware(str(message.get("adapter_model")))
        except profiles.ProfileError as exc:
            raise bad_request(str(exc)) from None
        return profiles.platform(str(message.get("source_platform"))), target, boot, network

    def _inspected(self, drives: list[dict], message: dict, folder: str) -> dict:
        self._stage("launch", OPEN_SECONDS)
        self.g, self.kvm = appliance.start(drives, message, folder, self.emit)
        self.qemu_pid = self.g.get_pid()
        self._stage("inspect", OPEN_SECONDS)
        return inspection.inspect(self.g, folder)

    def _change(self, changed: overlays.Overlays, message: dict, folder: str, hardware: tuple) -> dict:
        source, target, boot, network = hardware
        given = message.get("payloads") or {}
        drives = [appliance.overlay_drive(item.path) for item in changed.overlays]
        if given.get("iso"):
            drives.append(appliance.iso_drive(given["iso"], payloads.ISO_LABEL))
        found = self._inspected(drives, message, folder)
        refused, warned = support.refusals(found), support.warnings(found)
        if not refused:
            installs = message.get("install_tools") is not False
            refused, lacking = support.hardware_problems(found, boot, network, target, installs_tools=installs)
            warned += lacking
        if refused:
            raise WorkerError("guest_refused", "; ".join(problem.text for problem in refused))
        system = found["systems"][0]
        context = Context(self.g, system, source, target, boot, network, {**message, "payloads": given})
        context.folder, context.replayed = folder, bool(found["replayed"])
        for problem in warned:
            context.warn(*problem)
        for volume in found["replayed"]:
            context.changed(f"replayed the log of {volume}, which Windows had not closed")
        if system["registry_entries"]:
            context.changed(f"completed the registry with {system['registry_entries']} entries of its log")
        if system["family"] == profiles.WINDOWS and given.get("iso"):
            self._stage("payloads", OPEN_SECONDS)
            release = profiles.windows_release(system)
            first_boot.unpack(self.g, target, release.virtio_win if release else "", folder)
        appliance.mount_system(self.g, system["mountpoints"], write=True)

        def started(step: steps.Step) -> None:
            self._extend(step.seconds)
            self.emit("step", step=step.name, text=step.text)

        done = steps.run(context, steps.STEPS, started, self._check_cancel)
        self._stage("close", OPEN_SECONDS)
        self._close_guest()
        return {
            "engine": steps.ENGINE,
            "profiles": {
                "guests": profiles.guests().version,
                "source": source.version if source else None,
                "target": target.version,
            },
            "kvm": self.kvm,
            "guest": {key: value for key, value in system.items() if key != "mountpoints"},
            "steps": done,
            "changes": context.changes,
            "warnings": context.warnings,
        }

    def _close_guest(self) -> None:
        """Writes everything to the overlays. A failure here fails the change, unlike one while a session is ended."""
        self.g.umount_all()
        self.g.sync()
        self.g.shutdown()
        self.g.close()
        self.g, self.qemu_pid = None, 0

    def _check_cancel(self) -> None:
        if self.cancelled.is_set():
            raise WorkerError("cancelled", "The change of the guest was stopped")

    def _stage(self, name: str, seconds: float) -> None:
        self._check_cancel()
        self._extend(seconds)
        self.emit("stage", stage=name)

    def _extend(self, seconds: float) -> None:
        """The time limit holds for each part of a command, from here on."""
        if self.running is not None:
            self.running.limit = seconds * (1 if self.kvm else TCG_FACTOR)
            self.running.started = time.monotonic()


class ConversionWorker(flr.Worker):
    session_type = Conversion
    commands_taken = COMMANDS

    def refusal(self, cmd: str) -> WorkerError | None:
        if self.opened:
            return bad_request("A conversion worker takes one command")
        self.opened = True
        return None

    def fail(self, command_id: Any, cmd: str, error: WorkerError) -> None:
        self.answer(command_id, error=error)
        self.request_close(f"{cmd} failed")

    @staticmethod
    def limit(cmd: str, message: dict) -> float:
        return float(OPEN_SECONDS)


if __name__ == "__main__":
    flr.main(ConversionWorker, "conversion worker")
