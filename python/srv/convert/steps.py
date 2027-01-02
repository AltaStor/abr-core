# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""The steps that change a guest, and how they run.

A step is generic: the profiles of the two platforms tell it what to act on. Each can run again on a guest that was
changed before, since a restore can repeat the change.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping

from python.srv.convert import appliance, profiles
from python.srv.flr.worker import WorkerError

# The version of the engine in the guest's record and in the report
ENGINE = 1
RECORDS = {
    profiles.WINDOWS: "/ProgramData/AltaStor/conversion.json",
    profiles.LINUX: "/var/lib/altastor/conversion.json",
}
DONE, FAILED, INCOMPLETE = "done", "failed", "incomplete"


@dataclass
class Context:
    """What a step works with. source is None when the platform the guest comes from has no profile."""

    g: Any
    system: Mapping[str, Any]
    source: profiles.PlatformProfile | None
    target: profiles.PlatformProfile
    boot: profiles.Hardware
    network: profiles.Hardware
    options: Mapping[str, Any]
    changes: list[str] = field(default_factory=list)
    warnings: list[dict[str, str]] = field(default_factory=list)

    def changed(self, text: str) -> None:
        self.changes.append(text)

    def warn(self, code: str, text: str) -> None:
        self.warnings.append({"code": code, "text": text})


@dataclass(frozen=True)
class Step:
    """text is what the session shows while the step runs. A step that is not required leaves a warning when it fails,
    and the guest is changed without it. seconds is its time limit with KVM."""

    name: str
    text: str
    run: Callable[[Context], None]
    families: tuple[str, ...] = (profiles.WINDOWS, profiles.LINUX)
    required: bool = True
    seconds: int = 300


def _check_space(context: Context) -> None:
    short = []
    for folder, needed in profiles.guests().free_space[context.system["family"]].items():
        # A folder without a file system of its own is part of the root's.
        if folder not in context.system["mountpoints"]:
            continue
        space = context.g.statvfs(folder)
        free = int(space["bavail"]) * int(space["frsize"]) >> 20
        if free < needed:
            place = "the system volume" if context.system["family"] == profiles.WINDOWS else folder
            short.append(f"{place} has {free} MiB free and needs {needed}")
    if short:
        raise WorkerError("guest_full", "; ".join(short))


def _record(context: Context) -> None:
    """Leaves in the guest what was done to it, for support and for the next run."""
    g, path = context.g, RECORDS[context.system["family"]]
    earlier = None
    if context.system["family"] == profiles.WINDOWS:
        path = _windows_path(g, path)
    if g.is_file(path):
        try:
            earlier = json.loads(g.read_file(path)).get("changed_at")
        except (ValueError, AttributeError):
            earlier = "an unknown time"
    g.mkdir_p(path.rpartition("/")[0])
    record = {
        "product": "AltaStor Backup & Replication",
        "changed_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "source_platform": context.options.get("source_platform"),
        "target_platform": context.target.platform,
        "session": context.options.get("session"),
        "engine": ENGINE,
        "changes": context.changes,
    }
    g.write(path, (json.dumps(record, indent=2) + "\n").encode())
    context.changed(f"recorded the change in {path}" + (f", after an earlier one of {earlier}" if earlier else ""))


def _windows_path(g: Any, path: str) -> str:
    """The path in the letters the guest has for the folders that exist."""
    folder, name = path.rpartition("/")[::2]
    known = ""
    for part in folder.strip("/").split("/"):
        try:
            known = g.case_sensitive_path(f"{known}/{part}")
        except RuntimeError:
            known = f"{known}/{part}"
    return f"{known}/{name}"


STEPS: tuple[Step, ...] = (
    Step("space", "Checking the free space in the guest", _check_space),
    Step("record", "Recording the change in the guest", _record),
)


def run(
    context: Context,
    steps: tuple[Step, ...],
    started: Callable[[Step], None],
    cancelled: Callable[[], None],
) -> list[dict[str, Any]]:
    """Runs the steps for the guest's family in their order and answers what each did.

    started is told each step before it runs, and cancelled raises when the change has to stop. A required step that
    fails raises with its name, and nothing of the change reaches the disks.
    """
    report = []
    for step in steps:
        if context.system["family"] not in step.families:
            continue
        cancelled()
        started(step)
        mark, known = time.monotonic(), len(context.changes)
        state = DONE
        try:
            step.run(context)
        except (WorkerError, RuntimeError, OSError, ValueError) as exc:
            cancelled()
            cause = exc.message if isinstance(exc, WorkerError) else appliance.reason(exc)
            if step.required:
                code = exc.code if isinstance(exc, WorkerError) else "step_failed"
                raise WorkerError(code, f"{step.text} failed: {cause}") from exc
            state = INCOMPLETE
            context.warn(
                f"{step.name}_incomplete", f"{step.text} failed, and the guest was changed without it: {cause}"
            )
        report.append(
            {
                "name": step.name,
                "state": state,
                "seconds": round(time.monotonic() - mark, 2),
                "changes": context.changes[known:],
            }
        )
    return report
