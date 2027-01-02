# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""The conversion worker on small guests that build_guests makes, served by nbdkit as a target serves its disks.

They need a Debian 13 host with libguestfs, python3-guestfs, nbdkit, qemu and KVM, so they run only when asked:

    ABR_CONVERT_TEST=1 .venv/bin/python -m unittest python.tests.srv.convert.test_conversion_images

ABR_CONVERT_TEST_DIR keeps the guests and the appliance between runs; the default is a new temporary folder.
ABR_CONVERT_TEST_TCG=1 also reads a guest under TCG emulation, which takes about a minute more.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import signal
import subprocess
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import patch

from python.srv.services import conversion_worker
from python.srv.services.conversion_worker import ConversionError, ConversionSettings
from python.srv.services.flr_worker import WorkerSettings

SYSTEM_PYTHON = "/usr/bin/python3"
FILL = """
import guestfs, sys
g = guestfs.GuestFS(python_return_dict=True)
g.add_drive_opts(sys.argv[1], format="raw")
g.launch()
g.mount("/dev/system/root", "/")
space = g.statvfs("/")
g.fallocate64("/full", space["bavail"] * space["frsize"] - (50 << 20))
g.close()
"""
# What a changed Windows has, as JSON
READ = """
import guestfs, json, sys
g = guestfs.GuestFS(python_return_dict=True)
g.add_drive_opts(sys.argv[1], format="raw", readonly=True)
g.launch()
g.mount_ro("/dev/sda1", "/")
folder = "/ProgramData/AltaStor/FirstBoot"
found = {"files": {path: g.getxattr(path, "system.ntfs_acl").hex() for path in (
    "/Windows/System32/drivers/vioscsi.sys", folder, folder + "/steps.json", folder + "/drivers/netkvm/netkvm.sys")}}
found["steps"] = json.loads(g.read_file(folder + "/steps.json"))
found["agent"] = g.read_file(folder + "/abr-firstboot.exe").decode()
g.hivex_open("/Windows/System32/config/SYSTEM")
for name in ("vioscsi", "VMTools", "vmci", "AltaStorFirstBoot"):
    node = g.hivex_root()
    for part in ("ControlSet001", "Services", name):
        node = g.hivex_node_get_child(node, part)
    found[name] = g.hivex_value_value(g.hivex_node_get_value(node, "Start"))[0]
g.close()
print(json.dumps(found))
"""
BUILDER = Path(__file__).with_name("build_guests.py")
CHOICES = {
    "source_platform": "vsphere",
    "target_platform": "proxmox-ve",
    "firmware": "efi",
    "disk_controller": "virtio-scsi",
    "adapter_model": "virtio",
}
WINDOWS = {
    "firmware": "bios",
    "network": "keep",
    "adapters": [{"label": "net0", "source_mac": "00:50:56:01:02:03", "mac": "BC:24:11:00:00:01"}],
}
# The SID of Everyone, which ntfs-3g gives full access to each new file
EVERYONE = "010100000000000100000000"
# What each write to a slow target takes: the change of the small Linux then needs some seconds to reach its disk.
SLOW = "3s"
STATE: dict[str, Any] = {}


def missing() -> str:
    if not os.environ.get("ABR_CONVERT_TEST"):
        return "set ABR_CONVERT_TEST=1 to run the tests on images"
    for tool in ("nbdkit", "qemu-img", "setpriv"):
        if shutil.which(tool, path="/usr/sbin:/usr/bin:/sbin:/bin") is None:
            return f"{tool} is not installed"
    if subprocess.run([SYSTEM_PYTHON, "-I", "-c", "import guestfs"], capture_output=True).returncode:
        return "python3-guestfs is not installed"
    return ""


SKIP = missing()


def setUpModule() -> None:
    if SKIP:
        return
    given = os.environ.get("ABR_CONVERT_TEST_DIR")
    if not given:
        STATE["temporary"] = tempfile.TemporaryDirectory(prefix="convert-")
    base = Path(given or STATE["temporary"].name)
    guests, cache = base / "guests", base / "cache"
    cache.mkdir(parents=True, exist_ok=True)
    built_by = guests / "built-by.py"
    if not built_by.exists() or built_by.read_bytes() != BUILDER.read_bytes():
        shutil.rmtree(guests, ignore_errors=True)
        environment = {**os.environ, "LIBGUESTFS_CACHEDIR": str(cache), "TMPDIR": str(base)}
        subprocess.run([SYSTEM_PYTHON, "-I", str(BUILDER), str(guests)], check=True, env=environment)
    # A folder of their own: the start of a server, which is tested too, ends every worker in its folder.
    STATE["folder"] = tempfile.TemporaryDirectory(prefix="c-", dir=base)
    folder = Path(STATE["folder"].name)
    settings = WorkerSettings(base_dir=str(folder / "workers"), cache_dir=str(cache), memsize_mib=1024)
    STATE["environment"] = patch.dict(
        os.environ,
        {"ALTASTOR_CONVERT_PAYLOAD_DIR": f"{guests}/payloads", "ALTASTOR_FIRST_BOOT_AGENT": f"{guests}/agent.exe"},
    )
    STATE["environment"].start()
    STATE.update(base=base, guests=guests, settings=ConversionSettings(folder, settings))


def tearDownModule() -> None:
    if "environment" in STATE:
        STATE["environment"].stop()
    for name in ("folder", "temporary"):
        if name in STATE:
            STATE[name].cleanup()


def digest(path: Path) -> str:
    with open(path, "rb") as handle:
        return hashlib.file_digest(handle, "md5").hexdigest()


def processes_using(text: str) -> list[str]:
    found = []
    for entry in Path("/proc").iterdir():
        try:
            command = (entry / "cmdline").read_bytes().replace(b"\0", b" ").decode("utf-8", "replace")
        except (OSError, ValueError):
            continue
        if text in command and entry.name.isdigit():
            found.append(command[:150])
    return found


@unittest.skipIf(SKIP, SKIP)
class ImageCase(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory(dir=STATE["base"], prefix="t-")
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.session = f"{self._testMethodName[5:30]}-{os.getpid()}"
        self.settings: ConversionSettings = STATE["settings"]
        self.addCleanup(conversion_worker.discard, self.session, self.settings)
        self.servers = 0

    def copy(self, name: str) -> Path:
        image = self.folder / f"{name}.img"
        subprocess.run(["cp", "--sparse=always", STATE["guests"] / f"{name}.img", image], check=True)
        return image

    def serve(self, image: Path, *, write_delay: str | None = None, read_only: bool = False) -> dict[str, str]:
        """The disk as the worker gets it. write_delay holds back each write, and reading stays fast."""
        self.servers += 1
        socket = self.folder / f"{self.servers}.sock"
        command = ["nbdkit", "-f", "-U", str(socket), "--exit-with-parent", *(["-r"] if read_only else [])]
        command += ["--filter=delay"] if write_delay else []
        command += ["file", str(image), *([f"wdelay={write_delay}"] if write_delay else [])]
        server = subprocess.Popen(command, stderr=subprocess.DEVNULL)
        self.addCleanup(server.wait)
        self.addCleanup(server.terminate)
        deadline = time.monotonic() + 10
        while not socket.exists():
            self.assertLess(time.monotonic(), deadline, "nbdkit did not open its socket")
            time.sleep(0.02)
        return {"name": image.stem, "socket": str(socket)}

    def adapt(self, *disks: dict[str, str], choices: dict[str, Any] | None = None, **more: Any) -> dict[str, Any]:
        chosen = {**CHOICES, **(choices or {})}
        return conversion_worker.adapt(self.session, list(disks), chosen, settings=self.settings, **more)

    def read(self, image: Path) -> dict[str, Any]:
        """What a Windows has after its change."""
        environment = {**os.environ, "LIBGUESTFS_CACHEDIR": self.settings.worker.cache_dir, "TMPDIR": str(self.folder)}
        command = [SYSTEM_PYTHON, "-I", "-c", READ, str(image)]
        return json.loads(subprocess.run(command, check=True, env=environment, capture_output=True).stdout)

    def inspect(self, *names: str) -> dict[str, Any]:
        disks = [self.serve(STATE["guests"] / f"{name}.img", read_only=True) for name in names]
        session = f"{self.session}-{names[0]}"
        return conversion_worker.inspect(session, disks, settings=self.settings)

    def assert_nothing_runs(self) -> None:
        """The appliance and the commit end with their worker, also one that was killed."""
        deadline = time.monotonic() + 10
        while processes_using(self.session):
            self.assertLess(time.monotonic(), deadline, processes_using(self.session))
            time.sleep(0.1)

    def kill_worker(
        self, disks: list[dict[str, str]], event: str, name: str, choices: dict[str, Any] | None = None
    ) -> None:
        """Runs the change and kills its worker when it reports this."""

        def watch(message: dict[str, Any]) -> None:
            if message.get("event") == event and message.get("stage", "") == name:
                pid = int(
                    (Path(self.settings.worker.base_dir) / self.session / "worker.pid").read_text(encoding="ascii")
                )
                os.kill(pid, signal.SIGKILL)

        with self.assertRaises(ConversionError) as caught:
            self.adapt(*disks, choices=choices, on_event=watch)
        self.assertEqual(caught.exception.code, "ended")


class InspectionTests(ImageCase):
    def test_each_guest_is_recognized(self) -> None:
        wanted = {
            ("linux", "data"): [],
            ("windows",): [],
            ("old-windows",): ["guest_version", "guest_hibernated"],
            ("damaged-windows",): ["volume_damaged"],
            ("luks",): ["guest_encrypted"],
            ("linux", "windows"): ["several_guests"],
        }
        before = {image: digest(image) for image in STATE["guests"].glob("*.img")}
        with ThreadPoolExecutor(2) as pool:
            found = dict(zip(wanted, pool.map(lambda names: self.inspect(*names), wanted)))

        for names, codes in wanted.items():
            with self.subTest(disks=names):
                self.assertEqual([item["code"] for item in found[names]["refusals"]], codes)
        linux, windows = found[("linux", "data")]["systems"][0], found[("windows",)]["systems"][0]
        self.assertEqual(
            (linux["distribution"], linux["version"], linux["architecture"], linux["hostname"], linux["root"]),
            ("debian", "13", "x86_64", "linux-guest", "/dev/system/root"),
        )
        self.assertEqual([kernel["version"] for kernel in linux["kernels"]], ["6.12.10-amd64", "6.12.9-small"])
        self.assertIn("hv_vmbus", linux["kernels"][1]["modules"], "built into the kernel")
        self.assertNotIn("virtio_scsi", linux["kernels"][1]["modules"])
        self.assertEqual(
            (windows["name"], windows["build"], windows["variant"], windows["architecture"]),
            ("Windows Server 2025 Standard", 26100, "server", "x86_64"),
        )
        self.assertEqual({image: digest(image) for image in before}, before)
        self.assert_nothing_runs()

    @unittest.skipUnless(
        os.environ.get("ABR_CONVERT_TEST_TCG"), "set ABR_CONVERT_TEST_TCG=1 to read a guest without KVM"
    )
    def test_without_kvm_it_is_slower_but_works(self) -> None:
        self.settings = replace(self.settings, worker=replace(self.settings.worker, kvm="off"))
        found = self.inspect("windows")

        self.assertEqual((found["kvm"], found["refusals"]), (False, []))


class ChangeTests(ImageCase):
    def test_the_change_reaches_the_system_disk_alone(self) -> None:
        linux, data = self.copy("linux"), self.copy("data")
        before, events = digest(data), []
        report = self.adapt(self.serve(linux), self.serve(data), on_event=events.append)

        self.assertEqual(
            [(step["name"], step["state"]) for step in report["steps"]], [("space", "done"), ("record", "done")]
        )
        self.assertEqual(
            [item["code"] for item in report["warnings"]], ["kernel_cannot_start", "kernel_without_network"]
        )
        self.assertLess(report["changed_bytes"], 4 << 20)
        self.assertEqual(digest(data), before)
        stages = [event["stage"] for event in events if event["event"] == "stage"]
        self.assertEqual(stages, ["overlays", "launch", "inspect", "close", "commit"])
        again = self.adapt(self.serve(linux), self.serve(data))
        self.assertIn("after an earlier one of", again["changes"][-1])
        self.assertFalse(conversion_worker.commit_pending(self.session, self.settings))
        self.assert_nothing_runs()

    def test_a_windows_gets_its_driver_and_its_first_boot(self) -> None:
        image = self.copy("windows")
        report = self.adapt(self.serve(image), choices=WINDOWS)
        found = self.read(image)

        self.assertEqual(report["warnings"], [])
        self.assertEqual(
            {name: found[name] for name in ("vioscsi", "VMTools", "vmci")}, {"vioscsi": 0, "VMTools": 4, "vmci": 4}
        )
        self.assertEqual((found["AltaStorFirstBoot"], found["agent"]), (2, "the service of the first start"))
        for path, rights in found["files"].items():
            self.assertNotIn(EVERYONE, rights, path)
        ordered = {step["name"]: step for step in found["steps"]["steps"]}
        self.assertEqual(
            list(ordered),
            ["add_drivers", "remove_devices", "set_network", "remove_tools", "install_tools", "set_san_policy"],
        )
        adapter = ordered["set_network"]["adapters"][0]
        self.assertEqual((adapter["mac"], adapter["connection"]), ("BC:24:11:00:00:01", "Production"))
        self.assertEqual(adapter["ipv4"]["addresses"], ["10.20.30.40/24"])
        self.assertEqual(self.adapt(self.serve(image), choices=WINDOWS)["warnings"], [])
        self.assertEqual(self.read(image)["steps"]["steps"], found["steps"]["steps"], "a second change gives the same")

    def test_a_windows_without_the_driver_is_refused(self) -> None:
        image = self.copy("windows")
        before = digest(image)
        with self.assertRaisesRegex(ConversionError, "no driver for its disks on VMware: pvscsi") as caught:
            other = {"source_platform": "hyper-v", "target_platform": "vsphere", "disk_controller": "pvscsi"}
            self.adapt(self.serve(image), choices={**WINDOWS, **other, "adapter_model": "e1000e"})

        self.assertEqual(caught.exception.code, "guest_refused")
        self.assertEqual(digest(image), before)

    def test_a_refused_guest_stays_as_it_was(self) -> None:
        image = self.copy("old-windows")
        before = digest(image)
        with self.assertRaises(ConversionError) as caught:
            self.adapt(self.serve(image))

        self.assertEqual(caught.exception.code, "guest_refused")
        self.assertIn("shut down with Fast Startup", caught.exception.message)
        self.assertEqual(digest(image), before)

    def test_a_guest_without_room_stays_as_it_was(self) -> None:
        image = self.copy("linux")
        environment = {**os.environ, "LIBGUESTFS_CACHEDIR": self.settings.worker.cache_dir, "TMPDIR": str(self.folder)}
        subprocess.run([SYSTEM_PYTHON, "-I", "-c", FILL, str(image)], check=True, env=environment)
        before = digest(image)
        with self.assertRaisesRegex(ConversionError, r"/ has \d\d MiB free and needs 100") as caught:
            self.adapt(self.serve(image))

        self.assertEqual(caught.exception.code, "guest_full")
        self.assertEqual(digest(image), before)

    def test_a_stop_or_a_crash_before_the_commit_changes_nothing(self) -> None:
        image = self.copy("windows")
        before, disk, inspecting = digest(image), self.serve(image), threading.Event()
        with self.assertRaises(ConversionError) as caught:
            self.adapt(
                disk,
                choices=WINDOWS,
                on_event=lambda event: inspecting.set() if event.get("stage") == "inspect" else None,
                stopped=inspecting.is_set,
            )
        self.assertEqual(caught.exception.code, "stopped")
        self.assert_nothing_runs()

        self.kill_worker([disk], "stage", "close", WINDOWS)
        self.assert_nothing_runs()
        self.assertEqual(digest(image), before)
        self.assertFalse(conversion_worker.commit_pending(self.session, self.settings))

    def test_a_commit_that_broke_off_is_repeated_and_not_the_change(self) -> None:
        image = self.copy("linux")
        self.kill_worker([self.serve(image, write_delay=SLOW)], "stage", "commit")
        self.assert_nothing_runs()
        self.assertTrue(conversion_worker.commit_pending(self.session, self.settings))
        self.assertEqual(conversion_worker.remove_stale(self.settings), [self.session])

        committing = threading.Event()
        with self.assertRaises(ConversionError) as caught:
            self.adapt(
                self.serve(image, write_delay=SLOW),
                on_event=lambda event: committing.set() if event.get("stage") == "commit" else None,
                stopped=committing.is_set,
            )
        self.assertEqual(caught.exception.code, "stopped")
        self.assertTrue(conversion_worker.commit_pending(self.session, self.settings))

        events: list[dict[str, Any]] = []
        report = self.adapt(self.serve(image), on_event=events.append)
        self.assertEqual([event["stage"] for event in events if event["event"] == "stage"], ["commit"])
        self.assertEqual([step["name"] for step in report["steps"]], ["space", "record"])
        self.assertFalse(conversion_worker.commit_pending(self.session, self.settings))
        self.assertIn("after an earlier one of", self.adapt(self.serve(image))["changes"][-1])


del ImageCase


if __name__ == "__main__":
    unittest.main()
