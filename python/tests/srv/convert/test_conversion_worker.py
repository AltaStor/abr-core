# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""The conversion worker without libguestfs: its steps, its overlays with a stand-in for qemu-img, and the process.

The tests on real images are in test_conversion_images.
"""

from __future__ import annotations

import ast
import os
import sys
import tempfile
import threading
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

from python.srv.convert import appliance, inspection, overlays, profiles, steps
from python.srv.flr.worker import WorkerError
from python.srv.services import conversion_worker
from python.srv.services.conversion_worker import ConversionError, ConversionSettings
from python.srv.services.flr_worker import WORKER_PATH_ENV, WorkerSettings

# It writes what it was called with and plays a commit: progress, then the end that the file beside it names.
QEMU_IMG = """#!/bin/sh
echo "$*" >> "$LOG"
case "$1" in
  create) for last; do :; done; echo overlay > "$last" ;;
  commit) printf '    (50.00/100%%)\\r'; [ -e "$LOG.slow" ] && exec sleep 30
          [ -e "$LOG.broken" ] && { echo "qemu-img: Broken pipe" >&2; exit 1; }
          printf '    (100.00/100%%)\\r' ;;
esac
"""
DISKS = [{"name": "scsi0", "socket": "/run/t/0.sock"}, {"name": "scsi1", "socket": "/run/t/1.sock"}]


class Guest:
    """The libguestfs calls of the steps, on files in memory."""

    def __init__(self, files: dict[str, bytes] | None = None, free_mib: int = 1000) -> None:
        self.files = files or {}
        self.free_mib = free_mib
        self.mounts: list[tuple[str, ...]] = []
        self.state = 0

    def statvfs(self, _path: str) -> dict[str, int]:
        return {"bavail": self.free_mib, "frsize": 1 << 20}

    def is_file(self, path: str, **_: Any) -> bool:
        return path in self.files

    def read_file(self, path: str) -> bytes:
        return self.files[path]

    def write(self, path: str, content: bytes) -> None:
        self.files[path] = content

    def mkdir_p(self, _path: str) -> None:
        pass

    def case_sensitive_path(self, path: str) -> str:
        known = {"/programdata": "/ProgramData", "/windows/system32/config": "/Windows/System32/config"}
        if path.lower() not in known:
            raise RuntimeError(f"case_sensitive_path: {path}: no such file or directory")
        return known[path.lower()]

    def ntfs_3g_probe(self, _write: bool, _device: str) -> int:
        return self.state

    def mount_ro(self, device: str, folder: str) -> None:
        self.mounts.append(("ro", device, folder))

    def mount_vfs(self, options: str, kind: str, device: str, folder: str) -> None:
        self.mounts.append((options, kind, device, folder))

    def is_dir(self, _path: str) -> bool:
        return True

    def umount(self, _folder: str) -> None:
        pass


def context(g: Guest, family: str = "linux", **more: Any) -> steps.Context:
    system = {"family": family, "mountpoints": {"/": "/dev/sda1"}, **more}
    options = {"source_platform": "vsphere", "session": "s-1"}
    target = profiles.platform("proxmox-ve")
    return steps.Context(g, system, None, target, profiles.Hardware(), profiles.Hardware(), options)


def run(where: steps.Context, *chosen: steps.Step) -> tuple[list[dict[str, Any]], list[str]]:
    started: list[str] = []
    return steps.run(where, chosen, lambda step: started.append(step.name), lambda: None), started


class StepTests(unittest.TestCase):
    def test_the_steps_of_the_guests_family_run_in_their_order(self) -> None:
        where = context(Guest())
        report, started = run(
            where,
            steps.Step("one", "One", lambda c: c.changed("first")),
            steps.Step("registry", "Registry", lambda c: c.changed("never"), families=(profiles.WINDOWS,)),
            steps.Step("two", "Two", lambda c: c.changed("second")),
        )

        self.assertEqual(started, ["one", "two"])
        self.assertEqual(
            [(step["name"], step["changes"]) for step in report], [("one", ["first"]), ("two", ["second"])]
        )

    def test_a_required_step_ends_the_change_with_its_name(self) -> None:
        def fail(_context: steps.Context) -> None:
            raise RuntimeError("command: update-initramfs: No space left on device")

        with self.assertRaises(WorkerError) as caught:
            run(context(Guest()), steps.Step("boot", "Rebuilding the initramfs", fail))
        self.assertEqual(
            (caught.exception.code, caught.exception.message),
            ("step_failed", "Rebuilding the initramfs failed: No space left on device"),
        )

        where = context(Guest())
        report, _ = run(where, steps.Step("tools", "Removing the old tools", fail, required=False))
        self.assertEqual((report[0]["state"], where.warnings[0]["code"]), ("incomplete", "tools_incomplete"))

    def test_a_full_guest_is_not_changed(self) -> None:
        with self.assertRaisesRegex(WorkerError, "/ has 20 MiB free and needs 100") as caught:
            run(context(Guest(free_mib=20)), *steps.STEPS)
        self.assertEqual(caught.exception.code, "guest_full")

    def test_a_second_change_knows_of_the_first(self) -> None:
        for family, path in (
            ("linux", "/var/lib/altastor/conversion.json"),
            ("windows", "/ProgramData/AltaStor/conversion.json"),
        ):
            with self.subTest(family=family):
                g = Guest()
                first, second = context(g, family), context(g, family)
                run(first, *steps.STEPS)
                run(second, *steps.STEPS)

                self.assertEqual(list(g.files), [path])
                self.assertNotIn("earlier", first.changes[0])
                self.assertIn("after an earlier one of 20", second.changes[0])


class ReadingTests(unittest.TestCase):
    def test_os_release_is_read_with_its_quotes(self) -> None:
        text = '# comment\nID="rocky"\nVERSION_ID=\'9.6\'\nPRETTY_NAME="Rocky Linux 9.6 (Blue Onyx)"\nBROKEN="\n\n'

        self.assertEqual(
            inspection.os_release(text),
            {"ID": "rocky", "VERSION_ID": "9.6", "PRETTY_NAME": "Rocky Linux 9.6 (Blue Onyx)"},
        )

    def test_modules_have_one_name_however_they_are_packed(self) -> None:
        for path in ("kernel/drivers/scsi/virtio_scsi.ko.xz", "kernel/virtio-scsi.ko", "virtio_scsi.ko.zst"):
            self.assertEqual(inspection.module_name(path), "virtio_scsi")

    def test_the_log_of_a_windows_that_was_cut_off_is_replayed(self) -> None:
        g = Guest()
        for g.state, replayed in ((0, []), (13, []), (14, ["/dev/sda2"]), (15, ["/dev/sda2"])):
            with self.subTest(state=g.state):
                self.assertEqual(appliance.replay_windows_logs(g, ["/dev/sda2"]), replayed)
        self.assertIn(("rw,force", "ntfs3", "/dev/sda2", "/"), g.mounts)

    def test_the_log_of_a_volume_of_data_is_left_to_the_guest(self) -> None:
        g = Guest()
        g.state = 15
        with patch.object(g, "is_dir", lambda _path: False):
            self.assertEqual(appliance.replay_windows_logs(g, ["/dev/sdb1"]), [])
        self.assertEqual(g.mounts, [("ro", "/dev/sdb1", "/")])


class OverlayCase(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.folder = self.base / "s-1"
        self.log = self.base / "calls"
        for name, content in (("qemu-img", QEMU_IMG), ("setpriv", '#!/bin/sh\nshift 2\nexec "$@"\n')):
            program = self.base / name
            program.write_text(content, encoding="utf-8")
            program.chmod(0o755)
        environment = patch.dict(os.environ, {"PATH": f"{self.base}:/usr/bin:/bin", "LOG": str(self.log)})
        environment.start()
        self.addCleanup(environment.stop)
        self.stop = threading.Event()
        self.percent: list[float] = []

    def ready(self) -> overlays.Overlays:
        made = overlays.Overlays.create(str(self.folder), DISKS)
        made.mark_ready({"steps": []})
        return made

    def calls(self, command: str) -> list[str]:
        return [line for line in self.log.read_text(encoding="utf-8").splitlines() if line.startswith(command)]


class OverlayTests(OverlayCase):
    def test_every_disk_gets_an_overlay_on_its_socket(self) -> None:
        overlays.Overlays.create(str(self.folder), DISKS)

        self.assertEqual(len(self.calls("create")), 2)
        self.assertIn("-b nbd+unix:///?socket=/run/t/1.sock -F raw", self.calls("create")[1])
        self.assertEqual(self.folder.stat().st_mode & 0o777, 0o700)
        self.assertFalse(overlays.commit_pending(self.folder))

    def test_an_unfinished_change_is_dropped_by_the_next_one(self) -> None:
        overlays.Overlays.create(str(self.folder), DISKS)
        (self.folder / "left").touch()
        overlays.Overlays.create(str(self.folder), DISKS)

        self.assertFalse((self.folder / "left").exists())

    def test_ready_overlays_are_committed_disk_by_disk(self) -> None:
        self.ready().commit(self.stop, self.percent.append)

        self.assertEqual(len(self.calls("commit -p -d")), 2)
        self.assertEqual((self.percent, self.percent[-1]), (sorted(self.percent), 100.0))

    def test_a_broken_commit_is_repeated_on_other_sockets(self) -> None:
        made, broken = self.ready(), Path(f"{self.log}.broken")
        broken.touch()
        with self.assertRaisesRegex(WorkerError, "did not reach disk scsi0: qemu-img: Broken pipe"):
            made.commit(self.stop, self.percent.append)
        self.assertTrue(overlays.commit_pending(self.folder))
        with self.assertRaisesRegex(WorkerError, "repeat its commit first"):
            overlays.Overlays.create(str(self.folder), DISKS)

        broken.unlink()
        moved = [{**disk, "socket": disk["socket"].replace("/run/t", "/run/new")} for disk in DISKS]
        again = overlays.Overlays.load(str(self.folder), moved)
        again.commit(self.stop, self.percent.append)
        self.assertEqual(again.report, {"steps": []})
        self.assertIn("-b nbd+unix:///?socket=/run/new/0.sock", self.calls("rebase")[-2])

    def test_a_commit_stops_when_it_is_asked_to(self) -> None:
        made = self.ready()
        Path(f"{self.log}.slow").touch()
        with self.assertRaises(WorkerError) as caught:
            made.commit(self.stop, lambda _percent: self.stop.set())

        self.assertEqual(caught.exception.code, "cancelled")
        self.assertTrue(overlays.commit_pending(self.folder))

    def test_a_repeat_needs_every_disk_and_something_to_repeat(self) -> None:
        with self.assertRaisesRegex(WorkerError, "holds no change"):
            overlays.Overlays.load(str(self.folder), DISKS)
        self.ready()
        with self.assertRaisesRegex(WorkerError, "needs the disks scsi1 too"):
            overlays.Overlays.load(str(self.folder), DISKS[:1])

    def test_a_server_without_room_changes_nothing(self) -> None:
        with patch.object(overlays.shutil, "disk_usage", return_value=SimpleNamespace(free=100 << 20)):
            with self.assertRaisesRegex(WorkerError, "has 100 MiB free"):
                overlays.Overlays.create(str(self.folder), DISKS)
        self.assertFalse(self.folder.exists())


class ProcessTests(OverlayCase):
    """The worker as a process of its own. What it is asked here it refuses before it needs libguestfs."""

    def setUp(self) -> None:
        super().setUp()
        worker = WorkerSettings(python=sys.executable, base_dir=str(self.base / "convert" / "workers"))
        self.settings = ConversionSettings(self.base / "convert", worker)

    def adapt(self, **choices: Any) -> dict[str, Any]:
        known = {"target_platform": "proxmox-ve", "disk_controller": "virtio-scsi", "adapter_model": "virtio"}
        return conversion_worker.adapt("s-1", DISKS, {**known, "firmware": "efi", **choices}, settings=self.settings)

    def test_what_has_no_profile_is_refused(self) -> None:
        for choices, text in (
            ({"target_platform": "mock"}, "no guest profile of mock"),
            ({"disk_controller": "pvscsi"}, "no disk controller pvscsi"),
            ({"adapter_model": "vmxnet3"}, "no network adapter vmxnet3"),
        ):
            with self.subTest(**choices), self.assertRaises(ConversionError) as caught:
                self.adapt(**choices)
            self.assertEqual(caught.exception.code, "bad_request")
            self.assertIn(text, caught.exception.message)
        self.assertEqual(list((self.base / "convert" / "workers").iterdir()), [])

    def test_a_python_that_is_missing_is_named(self) -> None:
        settings = replace(self.settings, worker=replace(self.settings.worker, python="/nonexistent/python3"))
        with self.assertRaisesRegex(ConversionError, "conversion worker did not start with /nonexistent/python3"):
            conversion_worker.adapt("s-1", DISKS, {}, settings=settings)

    def test_the_log_of_an_unexpected_failure_reaches_the_servers_log(self) -> None:
        with (
            patch.dict(WORKER_PATH_ENV, {"PATH": str(self.base / "empty")}),
            self.assertLogs(conversion_worker.LOGGER) as logged,
            self.assertRaisesRegex(ConversionError, "qemu-img"),
        ):
            self.adapt()
        self.assertIn("The conversion worker of session s-1 failed with not_found", logged.output[0])
        self.assertIn("Traceback", logged.output[0])

    def test_the_start_of_a_server_keeps_what_has_to_be_committed(self) -> None:
        kept, dropped = self.settings.overlays_of("s-1"), self.settings.overlays_of("s-2")
        overlays.Overlays.create(str(kept), DISKS).mark_ready({})
        overlays.Overlays.create(str(dropped), DISKS)

        self.assertEqual(conversion_worker.remove_stale(self.settings), ["s-1"])
        self.assertEqual((kept.exists(), dropped.exists()), (True, False))
        self.assertTrue(conversion_worker.commit_pending("s-1", self.settings))
        conversion_worker.discard("s-1", self.settings)
        self.assertFalse(conversion_worker.commit_pending("s-1", self.settings))

    def test_it_needs_nothing_but_the_standard_library_and_guestfs(self) -> None:
        folder = Path(appliance.__file__).parent
        for path in sorted(folder.glob("*.py")):
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                names = [item.name for item in node.names] if isinstance(node, ast.Import) else []
                names += [node.module] if isinstance(node, ast.ImportFrom) else []
                for name in names:
                    with self.subTest(file=path.name, module=name):
                        own = name.startswith(("python.srv.convert", "python.srv.flr")) or name == "guestfs"
                        self.assertTrue(own or name.split(".")[0] in sys.stdlib_module_names)


del OverlayCase
