# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""A VM whose storage Hyper-V moves while a backup reads its disks.

Hyper-V moves the files of a recovery checkpoint with the VM, one disk after another, and the change tracking of the
disks goes with them. It deletes the old file of a disk once, when the disk has moved: a file that abr-vhdx-tool has
open at that moment stays for good. While the move goes on it neither removes a checkpoint nor turns it into a
reference point.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Iterable
from pathlib import PureWindowsPath
from typing import Any

from ...core.subprocess_util import ProcessCancelled

logger = logging.getLogger(__name__)

POLL_SECONDS = 10


class StillMovingError(Exception):
    """Hyper-V has not finished moving the VM or its storage in the time a backup waits for it."""


class CheckpointFiles:
    """Where the files of a recovery checkpoint's disks are, and which files a move of the VM's storage left behind.

    The disks of one backup are read side by side, and each of them asks for its own slot only.
    """

    def __init__(self, vm_id: str, checkpoint_id: str, source_node: str, disks: Iterable[dict[str, Any]]) -> None:
        self.source_node = source_node
        self._vm_id = vm_id
        self._checkpoint_id = checkpoint_id
        self._disks = {disk["slot"]: disk for disk in disks}
        self._old: list[str] = []

    def locate(self, node: Any, slot: str) -> dict[str, Any]:
        """The disk in a slot as the checkpoint has it now, or as it was last known when Hyper-V does not tell."""
        self._look(node, {slot})
        return self._disks[slot]

    def look_again(self, node: Any) -> None:
        """Notes the disks that have moved since they were read. The checkpoint must still be there."""
        self._look(node, set(self._disks))

    def moved_to(self, rows: Iterable[dict[str, Any]]) -> None:
        """Notes the disks that have moved, from the slot and path of each disk as Hyper-V gave them."""
        for row in rows:
            known = self._disks.get(str(row.get("slot") or ""))
            path = str(row.get("path") or "")
            if known is not None and path and path.lower() != known["checkpoint_path"].lower():
                self._old.extend(known["chain_paths"])
                self._disks[known["slot"]] = {**known, "checkpoint_path": path, "chain_paths": [path]}

    def left_behind(self, node: Any) -> list[str]:
        """The old files of moved disks that are still on the source node and that the VM no longer uses."""
        if not self._old:
            return []
        used = {path.lower() for disk in self._disks.values() for path in disk["chain_paths"]}
        for disk in node.get_vm_disks(self._vm_id):
            used.update(path.lower() for path in [disk["current_datastore_path"], *disk["chain_paths"]])
        old = [path for path in dict.fromkeys(self._old) if path.lower() not in used]
        return node.existing_disk_files(self.source_node, old)

    def _look(self, node: Any, slots: set[str]) -> None:
        try:
            found = node.checkpoint_disks(self._vm_id, self._checkpoint_id)
        except Exception as exc:
            logger.warning(
                "Could not read where the disks of recovery checkpoint %s of VM %s are now: %s",
                self._checkpoint_id,
                self._vm_id,
                exc,
            )
            return
        for disk in found:
            known = self._disks.get(disk["slot"]) if disk["slot"] in slots else None
            if known is None or not disk["supported"]:
                continue
            if disk["checkpoint_path"].lower() != known["checkpoint_path"].lower():
                self._old.extend(known["chain_paths"])
                self._disks[disk["slot"]] = disk


def by_folder(paths: Iterable[str]) -> str:
    """Files for a message, each folder named once: C:\\VMs\\vm: d1.vhdx, d1.vhdx.rct; D:\\VMs\\vm: d2.vhdx."""
    folders: dict[str, list[str]] = {}
    for path in map(PureWindowsPath, paths):
        folders.setdefault(str(path.parent), []).append(path.name)
    return "; ".join(f"{folder}: {', '.join(names)}" for folder, names in folders.items())


def change_checkpoint(
    node: Any,
    vm_id: str,
    change: Callable[[], dict[str, Any]],
    *,
    window: int,
    on_wait: Callable[[], None],
    should_cancel: Callable[[], bool],
) -> dict[str, Any]:
    """Make a change to a VM's checkpoint. When Hyper-V refuses it because the VM or its storage is being moved, wait up
    to window seconds for the move to end and make it then."""
    try:
        return change()
    except Exception:
        if not node.is_moving(vm_id):
            raise
    on_wait()
    started = time.monotonic()
    while node.is_moving(vm_id):
        if should_cancel():
            raise ProcessCancelled("cancellation requested")
        if time.monotonic() - started >= window:
            raise StillMovingError(f"Hyper-V has not finished moving the VM or its storage within {window} s")
        time.sleep(POLL_SECONDS)
    return change()
