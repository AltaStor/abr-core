# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)
#
# The FLR worker on small disks that the tests build and back up as chains, served by nbdkit-abr-plugin and
# read by libguestfs. They need a Debian 13 host with libguestfs, python3-guestfs, nbdkit and qemu, KVM for speed,
# and the plugin and abr-nbd-tool of abr-disk-tools, so they run only when asked:
#
#   ABR_FLR_TEST_PLUGIN=.../nbdkit-abr-plugin.so ABR_FLR_TEST_NBD_TOOL=.../abr-nbd-tool \
#       .venv/bin/python -m unittest python.tests.srv.flr.test_flr_worker_images
#
# ABR_FLR_TEST_DIR keeps the disks and the appliance cache between runs; the default is a new temporary folder.
# ABR_FLR_TEST_TCG=1 also opens a session with TCG emulation, which takes about half a minute more.

from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import textwrap
import threading
import time
import unittest
import zipfile
from pathlib import Path

from python.srv.services.flr_worker import FlrWorker, FlrWorkerError, WorkerSettings, remove_leftovers

PLUGIN = os.environ.get("ABR_FLR_TEST_PLUGIN", "")
NBD_TOOL = os.environ.get("ABR_FLR_TEST_NBD_TOOL", "")
SYSTEM_PYTHON = "/usr/bin/python3"
BUILDER = Path(__file__).with_name("build_test_disks.py")
REPO_ROOT = Path(__file__).resolve().parents[4]


def missing() -> str:
    if not PLUGIN or not NBD_TOOL:
        return "set ABR_FLR_TEST_PLUGIN and ABR_FLR_TEST_NBD_TOOL to run the FLR image tests"
    for tool in ("nbdkit", "qemu-img", "qemu-storage-daemon"):
        if shutil.which(tool, path="/usr/sbin:/usr/bin:/sbin:/bin") is None:
            return f"{tool} is not installed"
    if subprocess.run([SYSTEM_PYTHON, "-I", "-c", "import guestfs"], capture_output=True).returncode:
        return "python3-guestfs is not installed"
    return ""


SKIP = missing()
STATE: dict = {}


def setUpModule() -> None:
    if SKIP:
        return
    given = os.environ.get("ABR_FLR_TEST_DIR")
    if given:
        base = Path(given)
        base.mkdir(parents=True, exist_ok=True)
    else:
        STATE["temporary"] = tempfile.TemporaryDirectory(prefix="flr-")
        base = Path(STATE["temporary"].name)
    disks = base / "disks"
    if not (disks / "expected.json").exists():
        shutil.rmtree(disks, ignore_errors=True)
        environment = {**os.environ, "LIBGUESTFS_CACHEDIR": str(base / "cache"), "TMPDIR": str(base)}
        (base / "cache").mkdir(exist_ok=True)
        subprocess.run([SYSTEM_PYTHON, "-I", str(BUILDER), str(disks), NBD_TOOL], check=True, env=environment)
    STATE["expected"] = json.loads((disks / "expected.json").read_text(encoding="utf-8"))
    STATE["settings"] = WorkerSettings(
        plugin=PLUGIN, base_dir=str(base / "sessions"), cache_dir=str(base / "cache"), open_seconds=300
    )


def tearDownModule() -> None:
    if "temporary" in STATE:
        STATE["temporary"].cleanup()


def disks() -> list[dict]:
    expected = STATE["expected"]
    folder = expected["folder"]
    return [
        {"name": "disk1", "parameters": [f"folder={folder}", f"chain={expected['disks']['disk1']}"]},
        {"name": "disk2", "parameters": [f"folder={folder}", f"chain={expected['disks']['disk2']}"],
         "secrets": {"key": expected["key"]}},
    ]


def processes_using(path: Path) -> list[str]:
    """Processes whose command line names the folder: nbdkit by its socket, qemu by its overlay."""
    found = []
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            command = (entry / "cmdline").read_bytes().replace(b"\0", b" ").decode("utf-8", "replace")
        except OSError:
            continue
        if str(path) in command and "unittest" not in command:
            found.append(f"{entry.name}: {command[:120]}")
    return found


def wait_for(test: unittest.TestCase, condition, what: str, seconds: float = 30) -> None:
    deadline = time.monotonic() + seconds
    while not condition():
        if time.monotonic() > deadline:
            test.fail(f"{what} within {seconds} s")
        time.sleep(0.2)


@unittest.skipIf(SKIP, SKIP)
class OpenSessionTests(unittest.TestCase):
    """One session for the reading tests: opening takes a few seconds."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.events: list[dict] = []
        cls.worker = FlrWorker.start(f"images-{os.getpid()}", STATE["settings"], cls.events.append)
        cls.opened = cls.worker.open(disks())
        cls.by_place = {}
        for volume in cls.opened["volumes"]:
            place = volume.get("mountpoint") or volume.get("drive") or volume.get("label") or volume["device"]
            cls.by_place[place] = volume

    @classmethod
    def tearDownClass(cls) -> None:
        cls.worker.close()

    def tar_of(self, items: list[dict]) -> tuple[dict, tarfile.TarFile]:
        buffer = io.BytesIO()
        result = self.worker.archive(items, "tar.gz", buffer.write)
        buffer.seek(0)
        return result, tarfile.open(fileobj=buffer, mode="r:gz")

    def volume(self, place: str) -> str:
        return self.by_place[place]["id"]

    def test_open_finds_the_guest_and_its_volumes(self) -> None:
        system = self.opened["os"][0]
        self.assertEqual((system["type"], system["distro"], system["hostname"]), ("linux", "debian", "flr-test-inc"))
        places = {place: (volume["type"], volume["state"]) for place, volume in self.by_place.items()}
        self.assertEqual(places["/"], ("ext4", "mounted"))
        self.assertEqual(places["/home"], ("ext4", "mounted"))
        self.assertEqual(places["/boot/efi"], ("vfat", "mounted"))
        self.assertEqual(places["/srv"], ("xfs", "mounted"))
        self.assertEqual(places["DATA"], ("ntfs", "mounted"))
        self.assertNotIn("mountpoint", self.by_place["DATA"])
        self.assertEqual(self.by_place["/"]["device"], "/dev/vgflr/root")
        self.assertEqual([event["stage"] for event in self.events if event["event"] == "stage"],
                         ["disks", "launch", "inspect", "mount"])
        self.assertLess(self.opened["seconds"]["ready"], 120)

    def test_the_session_shows_the_point_of_the_incremental(self) -> None:
        names = [entry["name"] for entry in self.worker.list(self.volume("/"), "/data")["entries"]]
        self.assertIn("added.txt", names)
        with self.assertRaises(FlrWorkerError) as caught:
            self.worker.entry(self.volume("/"), "/data/tree/a/removed.txt")
        self.assertEqual(caught.exception.code, "not_found")
        _, archive = self.tar_of([{"volume": self.volume("/home"), "path": "/user/doc.txt"}])
        self.assertEqual(archive.extractfile("home/user/doc.txt").read(), b"version 2\n")

    def test_a_large_folder_comes_in_pages(self) -> None:
        names, cursor = [], None
        while True:
            page = self.worker.list(self.volume("/"), "/data/many", cursor=cursor)
            names += [entry["name"] for entry in page["entries"]]
            cursor = page["next_cursor"]
            if cursor is None:
                break
        self.assertEqual(names, [f"f{index:04d}.txt" for index in range(2500)])

    def test_details_show_owner_mode_attributes_acl_and_links(self) -> None:
        root = self.volume("/")
        owned = self.worker.entry(root, "/data/meta/owned.txt")
        self.assertEqual((owned["uid"], owned["gid"], owned["mode"], owned["nlink"]), (1000, 1001, 0o640, 2))
        self.assertEqual(owned["xattrs"], [{"name": "user.flr", "size": 5, "value": "aGVsbG8="}])
        self.assertIn("user:1002:r--", owned["acl"]["access"])
        self.assertEqual(self.worker.entry(root, "/data/meta/link")["link"], "owned.txt")
        through = self.worker.list(root, "/data/meta/abs-link")
        self.assertEqual(through["path"], "/data/tree")

    def test_find_and_size(self) -> None:
        found = self.worker.find(self.volume("/"), "/data", "notes")
        self.assertEqual(sorted(match["path"] for match in found["matches"]),
                         ["/data/tree/a/b/c/deep-notes.txt", "/data/tree/x/Notes.TXT"])
        size = self.worker.size([{"volume": self.volume("/"), "path": "/data/many"}])
        self.assertEqual((size["files"], size["complete"]), (2500, True))

    def test_tar_gz_matches_the_guest_with_its_metadata(self) -> None:
        root = self.volume("/")
        result, archive = self.tar_of([
            {"volume": root, "path": "/data"},
            {"volume": root, "path": "/etc/hostname"},
            {"volume": self.volume("/srv"), "path": "/www"},
            {"volume": self.volume("/boot/efi"), "path": "/"},
        ])
        files = STATE["expected"]["files"]
        checked = 0
        for member in archive.getmembers():
            if member.isreg() and member.name in files:
                digest = hashlib.sha256(archive.extractfile(member).read()).hexdigest()
                self.assertEqual(digest, files[member.name], member.name)
                checked += 1
        wanted = [name for name in files if name.split("/")[0] in ("data", "etc", "srv", "boot")]
        self.assertEqual(checked, len(wanted) - 1)  # owned.txt and hard.txt are one file
        members = {member.name: member for member in archive.getmembers()}
        pair = [members["data/meta/owned.txt"], members["data/meta/hard.txt"]]
        owned = next(member for member in pair if member.isreg())
        self.assertEqual(next(member for member in pair if member.islnk()).linkname, owned.name)
        self.assertEqual((owned.uid, owned.gid, owned.mode), (1000, 1001, 0o640))
        self.assertEqual(owned.pax_headers["SCHILY.xattr.user.flr"], "hello")
        self.assertIn("user:1002:r--", owned.pax_headers["SCHILY.acl.access"])
        self.assertEqual(members["data/meta/abs-link"].linkname, "/data/tree")
        self.assertEqual(result["error_count"], 0)

    def test_zip_of_an_ntfs_volume(self) -> None:
        buffer = io.BytesIO()
        result = self.worker.archive([{"volume": self.volume("DATA"), "path": "/Docs"}], "zip", buffer.write)
        files = STATE["expected"]["files"]
        with zipfile.ZipFile(buffer) as archive:
            for name in ("Docs/report.txt", "Docs/Sub/deep.txt", "Docs/Отчёт.txt"):
                content = archive.read(f"volumes/DATA/{name}")
                self.assertEqual(hashlib.sha256(content).hexdigest(), files[f"volumes/DATA/{name}"])
        self.assertEqual(result["files"], 3)

    def test_a_cancelled_archive_ends_and_the_session_goes_on(self) -> None:
        received = [0]
        started = threading.Event()

        def slow(chunk: bytes) -> None:
            received[0] += len(chunk)
            started.set()
            time.sleep(0.05)

        outcome: dict = {}

        def download() -> None:
            try:
                self.worker.archive([{"volume": self.volume("/"), "path": "/data/big.bin"}], "tar.gz", slow)
            except FlrWorkerError as exc:
                outcome["code"] = exc.code

        thread = threading.Thread(target=download)
        thread.start()
        self.assertTrue(started.wait(30))
        with self.assertRaises(FlrWorkerError) as caught:
            self.worker.list(self.volume("/"), "/")
        self.assertEqual(caught.exception.code, "busy")
        self.worker.cancel()
        thread.join(30)
        self.assertEqual(outcome, {"code": "cancelled"})
        self.assertLess(received[0], 48 << 20)
        self.assertIn("data", [entry["name"] for entry in self.worker.list(self.volume("/"), "/")["entries"]])


@unittest.skipIf(SKIP, SKIP)
class EndingTests(unittest.TestCase):
    """Nothing stays behind a session: not when it is closed, and not when the worker or abr-core is killed."""

    def open_worker(self, name: str) -> FlrWorker:
        worker = FlrWorker.start(f"{name}-{os.getpid()}", STATE["settings"])
        worker.open(disks())
        self.assertTrue(processes_using(worker.work_dir))
        return worker

    def test_close_stops_everything_and_removes_the_folder(self) -> None:
        worker = self.open_worker("closed")
        worker.close()
        self.assertIsNotNone(worker.process.poll())
        self.assertFalse(worker.work_dir.exists())
        self.assertEqual(processes_using(worker.work_dir), [])

    def test_sigterm_ends_the_session_as_a_close_does(self) -> None:
        worker = self.open_worker("terminated")
        os.kill(worker.process.pid, signal.SIGTERM)
        self.assertEqual(worker.process.wait(30), 0)
        self.assertFalse(worker.work_dir.exists())
        self.assertEqual(processes_using(worker.work_dir), [])
        worker.close()

    def test_an_open_that_fails_ends_the_worker(self) -> None:
        worker = FlrWorker.start(f"no-key-{os.getpid()}", STATE["settings"])
        without_key = [{**disk, "secrets": {}} for disk in disks()]
        with self.assertRaises(FlrWorkerError) as caught:
            worker.open(without_key)
        self.assertEqual(caught.exception.code, "open_failed")
        self.assertIn("disk2", caught.exception.message)
        self.assertEqual(worker.process.wait(30), 0)
        self.assertFalse(worker.work_dir.exists())
        worker.close()

    def test_a_killed_worker_takes_nbdkit_and_qemu_with_it(self) -> None:
        worker = self.open_worker("killed")
        work_dir = worker.work_dir
        os.kill(worker.process.pid, signal.SIGKILL)
        worker.process.wait(10)
        wait_for(self, lambda: not processes_using(work_dir), "nbdkit and qemu did not end")
        self.assertTrue(work_dir.exists())
        self.assertIn(work_dir.name, remove_leftovers(STATE["settings"].base_dir))
        self.assertFalse(work_dir.exists())
        worker.close()

    def test_a_killed_server_leaves_nothing(self) -> None:
        settings = STATE["settings"]
        script = textwrap.dedent(f"""
            import json, sys, time
            from python.srv.services.flr_worker import FlrWorker, WorkerSettings
            settings = WorkerSettings(**{json.dumps(settings.__dict__)})
            worker = FlrWorker.start("server-{os.getpid()}", settings)
            worker.open({json.dumps(disks())})
            print(json.dumps({{"pid": worker.process.pid, "work_dir": str(worker.work_dir)}}), flush=True)
            time.sleep(600)
        """)
        server = subprocess.Popen([sys.executable, "-c", script], cwd=REPO_ROOT, stdout=subprocess.PIPE, text=True)
        try:
            started = json.loads(server.stdout.readline())
        finally:
            server.kill()
            server.wait(10)
            server.stdout.close()
        work_dir = Path(started["work_dir"])
        wait_for(self, lambda: not Path(f"/proc/{started['pid']}").exists(), "the worker did not end")
        wait_for(self, lambda: not processes_using(work_dir), "nbdkit and qemu did not end")
        self.assertFalse(work_dir.exists())


@unittest.skipIf(SKIP or not os.environ.get("ABR_FLR_TEST_TCG"), SKIP or "set ABR_FLR_TEST_TCG=1 to open with TCG")
class TcgTests(unittest.TestCase):
    def test_without_kvm_the_session_opens_with_a_warning(self) -> None:
        events: list[dict] = []
        settings = WorkerSettings(**{**STATE["settings"].__dict__, "kvm": "off"})
        worker = FlrWorker.start(f"tcg-{os.getpid()}", settings, events.append)
        try:
            opened = worker.open(disks())
            self.assertFalse(opened["kvm"])
            warnings = [event["message"] for event in events if event.get("level") == "warning"]
            self.assertTrue(any("TCG" in message for message in warnings), warnings)
            names = [entry["name"] for entry in worker.list(opened["volumes"][0]["id"], "/")["entries"]]
            self.assertIn("etc", names)
        finally:
            worker.close()


if __name__ == "__main__":
    unittest.main()
