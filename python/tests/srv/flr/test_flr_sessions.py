# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)
#
# File-level restore sessions in abr-core with a fake worker: the record, its owner, the limits, the reaper, the end
# of a session, what a stopped server left, and the chain and share a session holds.

from __future__ import annotations

import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from python.srv.core.mongo_db_wrapper import BACKUPS, JOBS, REPOSITORIES, TASKS
from python.srv.services import flr_sessions, repository_shares
from python.srv.services.api_errors import ApiError
from python.srv.services.engine import (
    chain_deletion,
    encryption_keys,
    point_records,
    repository_admin,
    session_records,
)
from python.srv.services.flr_worker import FlrWorkerError, WorkerSettings
from python.srv.services.restore_chains import ChainLayer, DiskChain, PluginArguments

INSTALLED_PROBLEM = flr_sessions.installed_problem
OWNER = {"user_id": "u-ann", "user_name": "ann", "role": "restore_operator"}
OTHER = {"user_id": "u-bob", "user_name": "bob", "role": "restore_operator"}
ADMIN = {"user_id": "u-root", "user_name": "root", "role": "administrator"}
LIMITS = {
    "ALTASTOR_FLR_SESSIONS_PER_SERVER": "3",
    "ALTASTOR_FLR_SESSIONS_PER_USER": "2",
    "ALTASTOR_FLR_IDLE_MINUTES": "30",
    "ALTASTOR_FLR_LIFETIME_HOURS": "8",
}
OPENED = {
    "protocol": 1,
    "kvm": True,
    "seconds": {"ready": 4.2},
    "os": [{"id": "os1", "type": "windows", "product": "Windows Server 2022 Standard"}],
    "volumes": [
        {"id": "v1", "device": "/dev/sda2", "type": "ntfs", "state": "mounted", "drive": "C",
         "notes": ["Windows did not close the volume: its log was replayed into the session's overlay"]},
        {"id": "v2", "device": "/dev/sdb1", "type": "ext4", "state": "mounted", "mountpoint": "/"},
        {"id": "v3", "device": "/dev/sdc1", "type": "crypto_LUKS", "state": "locked", "reason": "a LUKS encrypted volume"},
    ],
}


class FakeWorker:
    """Stands in for FlrWorker: answers at once, or fails or waits when a test says so."""

    instances: list[FakeWorker] = []
    fail_open: str | None = None
    hold_open: threading.Event | None = None
    hold_archive: threading.Event | None = None

    def __init__(self, session_id: str, on_event) -> None:
        self.session_id = session_id
        self.on_event = on_event
        self.closed = False
        self.died = False
        self.end_message = ""
        self.disks: list[dict] = []
        self.archived: list[tuple] = []
        self.archiving = False

    @classmethod
    def start(cls, session_id: str, settings=None, on_event=None) -> FakeWorker:
        worker = cls(session_id, on_event)
        cls.instances.append(worker)
        return worker

    def open(self, disks: list[dict]) -> dict:
        self.disks = disks
        self.on_event({"event": "stage", "stage": "launch"})
        self.on_event({"event": "log", "level": "warning", "message": "KVM is not available: TCG"})
        if self.hold_open is not None and not self.hold_open.wait(5):
            raise FlrWorkerError("timeout", "held too long")
        if self.closed:
            raise FlrWorkerError("ended", "The FLR worker ended")
        if self.fail_open:
            raise FlrWorkerError("open_failed", self.fail_open)
        return OPENED

    @property
    def alive(self) -> bool:
        return not self.closed and not self.died

    def close(self, timeout: float = 30) -> None:
        self.closed = True

    def log_tail(self, limit: int = 4000) -> str:
        return "qemu was killed"

    def volumes(self) -> dict:
        return {"os": OPENED["os"], "volumes": OPENED["volumes"]}

    def list(self, volume: str, path: str, *, cursor=None, limit=1000) -> dict:
        if path == "/missing":
            raise FlrWorkerError("not_found", f"{volume}:/missing: No such file or directory")
        if path == "/busy" or self.archiving:
            raise FlrWorkerError("busy", "An archive is being written in this session")
        return {"volume": volume, "path": path, "entries": [], "total": 0, "next_cursor": None}

    def archive(self, items, archive_format, sink, *, compression="deflate") -> dict:
        self.archived.append((items, archive_format))
        if self.hold_archive is not None:
            self.archiving = True
            sink(b"arch")
            self.hold_archive.wait(5)
            self.archiving = False
            sink(b"ive")
        else:
            sink(b"archive")
        return {"format": archive_format, "files": 2, "data_bytes": 7, "seconds": 0.1, "skipped": [],
                "skipped_count": 0, "errors": [{"path": "C/pagefile.sys", "message": "Input/output error"}],
                "error_count": 1}


def chains_of(point, repository, *, manifest_path=""):
    layer = ChainLayer(point_id=point["id"], folder=repository["path"], name="scsi0", store_mode="full")
    firmware = ChainLayer(point_id=point["id"], folder=repository["path"], name="efidisk0", store_mode="full")
    return [
        DiskChain(name="scsi0", index=1, label="scsi0", capacity_bytes=1 << 30, firmware=False, layers=(layer,)),
        DiskChain(name="efidisk0", index=2, label="efidisk0", capacity_bytes=1 << 20, firmware=True, layers=(firmware,)),
    ]


def arguments_of(repository, chains, *, key=None):
    return [PluginArguments((f"folder={repository['path']}", f"chain={chain.name}"), {"key": key} if key else {})
            for chain in chains]


class SessionsFixture(unittest.TestCase):
    def setUp(self) -> None:
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        for store in (BACKUPS, JOBS, REPOSITORIES, TASKS):
            store.clear()
        self.addCleanup(lambda: [store.clear() for store in (BACKUPS, JOBS, REPOSITORIES, TASKS)])
        flr_sessions.LIVE.clear()
        self.addCleanup(flr_sessions.LIVE.clear)
        FakeWorker.instances, FakeWorker.fail_open, FakeWorker.hold_open = [], None, None
        FakeWorker.hold_archive = None
        for patcher in (
            patch.dict("os.environ", LIMITS),
            patch.object(flr_sessions, "FlrWorker", FakeWorker),
            patch.object(flr_sessions, "installed_problem", return_value=None),
            patch.object(flr_sessions, "disk_chains", side_effect=chains_of),
            patch.object(flr_sessions, "plugin_arguments", side_effect=arguments_of),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.repository = repository_admin.create_repository_record({"name": "repo", "type": "local", "path": self.folder.name})
        for point_id, created in (("rp-1", "2026-12-01T01:00:00+00:00"), ("rp-2", "2026-12-02T01:00:00+00:00")):
            BACKUPS[point_id] = point_records.normalize_backup_point({
                "id": point_id, "job_id": "job-nightly", "job_name": "nightly", "vm_id": "vm-1", "vm_name": "sql-01",
                "inventory_id": "inv-1", "inventory_name": "pve", "repository_id": self.repository["id"],
                "repository_name": "repo", "execution_type": "ActiveFull" if point_id == "rp-1" else "Incremental",
                "hypervisor_kind": "proxmox-ve", "created_at": created, "status": "available",
                "parent_point_id": "rp-1" if point_id == "rp-2" else None,
                "artifact": {"manifest_path": f"{self.folder.name}/{point_id}.json", "backup_root": self.folder.name},
            })
        self.settings = WorkerSettings(base_dir=f"{self.folder.name}/flr")

    def open(self, user=OWNER, point="rp-2", **payload) -> dict:
        return flr_sessions.open_session({"restore_point_id": point, **payload}, user, settings=self.settings)

    def wait_state(self, session_id: str, *states: str) -> dict:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            task = TASKS.get(session_id) or {}
            if (task.get("result") or {}).get("file_browse", {}).get("state") in states:
                return task
            time.sleep(0.01)
        self.fail(f"session {session_id} did not reach {states}: {TASKS.get(session_id)}")

    def messages(self, session_id: str) -> list[str]:
        return [entry["message"] for entry in TASKS[session_id]["logs"]]

    def busy(self, session_id: str, user=OWNER) -> dict | None:
        return flr_sessions.get_session(session_id, user)["file_browse"]["busy"]


class OpenTests(SessionsFixture):
    def test_a_session_opens_its_point_and_records_what_it_found(self) -> None:
        FakeWorker.hold_open = threading.Event()
        session = self.open()
        self.assertEqual((session["type"], session["state"]), ("file_browse", "running"))
        self.assertEqual(session["file_browse"]["state"], "starting")
        self.assertEqual(session["restore_point_id"], "rp-2")
        self.assertEqual(session["vm_name"], "sql-01")
        FakeWorker.hold_open.set()
        task = self.wait_state(session["id"], "ready")
        browse = task["result"]["file_browse"]
        self.assertEqual((browse["owner"], browse["kvm"], len(browse["volumes"])), ({"id": "u-ann", "name": "ann"}, True, 3))
        self.assertEqual(task["result"]["message"], "Ready: 2 of 3 volume(s) can be read")
        messages = self.messages(session["id"])
        self.assertIn("ann opened restore point rp-2 of sql-01", messages[0])
        self.assertIn("KVM is not available: TCG", messages)
        self.assertTrue(any(message.startswith("Ready in 4.2 s: Windows Server 2022 Standard") for message in messages))
        self.assertIn("Volume v3 /dev/sdc1 crypto_LUKS cannot be read: a LUKS encrypted volume", messages)
        self.assertTrue(any("log was replayed" in message for message in messages))

    def test_the_worker_gets_data_disks_and_the_key_stays_out_of_the_record(self) -> None:
        with patch.object(encryption_keys, "restore_point_key", return_value="secret-key"):
            session = self.open()
        self.wait_state(session["id"], "ready")
        disks = FakeWorker.instances[0].disks
        self.assertEqual([disk["name"] for disk in disks], ["scsi0"])
        self.assertEqual(disks[0]["secrets"], {"key": "secret-key"})
        self.assertNotIn("secret-key", repr(TASKS[session["id"]]))

    def test_a_point_that_does_not_open_fails_the_session(self) -> None:
        FakeWorker.fail_open = "nbdkit for disk scsi0 ended with code 1: wrong key"
        session = self.open()
        task = self.wait_state(session["id"], "failed")
        self.assertEqual(task["status"], "failed")
        self.assertIn("did not open: nbdkit for disk scsi0 ended", task["result"]["message"])
        self.assertTrue(FakeWorker.instances[0].closed)
        self.assertNotIn(session["id"], flr_sessions.LIVE)

    def test_without_the_package_nothing_opens(self) -> None:
        with patch.object(flr_sessions, "installed_problem", return_value="nbdkit is not installed"):
            with self.assertRaises(ApiError) as caught:
                self.open()
        self.assertEqual((caught.exception.status_code, caught.exception.code), (503, "flr_not_installed"))
        self.assertEqual(TASKS, {})

    def test_the_plugin_missing_is_what_is_not_installed(self) -> None:
        problem = INSTALLED_PROBLEM(WorkerSettings(plugin=f"{self.folder.name}/none.so"))
        self.assertIn("nbdkit-abr-plugin is not at", problem)

    def test_an_unknown_or_unavailable_point_is_refused(self) -> None:
        with self.assertRaises(ApiError) as caught:
            self.open(point="rp-9")
        self.assertEqual(caught.exception.code, "restore_point_not_found")
        BACKUPS["rp-2"]["status"] = "corrupt"
        with self.assertRaises(ApiError) as caught:
            self.open()
        self.assertEqual(caught.exception.code, "restore_point_unavailable")

    def test_sessions_are_limited_per_user_and_per_server(self) -> None:
        self.open()
        self.open()
        with self.assertRaises(ApiError) as caught:
            self.open()
        self.assertEqual((caught.exception.status_code, caught.exception.code), (409, "flr_session_limit"))
        self.assertIn("You have 2", caught.exception.message)
        self.open(user=OTHER)
        with self.assertRaises(ApiError) as caught:
            self.open(user=ADMIN)
        self.assertIn("This server has 3", caught.exception.message)


class SystemNameTests(unittest.TestCase):
    def test_systems_are_named_by_distribution_and_version(self) -> None:
        cases = [
            ({"type": "linux", "distro": "debian", "product": "13.7", "hostname": "m5"}, "Debian 13.7 (m5)"),
            ({"type": "linux", "distro": "ubuntu", "product": "Ubuntu 24.04.1 LTS"}, "Ubuntu 24.04.1 LTS"),
            ({"type": "windows", "distro": "windows", "product": "Windows Server 2022 Standard"},
             "Windows Server 2022 Standard"),
        ]
        for system, name in cases:
            self.assertEqual(flr_sessions._system_name(system), name)


class AccessTests(SessionsFixture):
    def test_only_the_owner_and_administrators_see_a_session(self) -> None:
        session = self.open()
        self.wait_state(session["id"], "ready")
        with self.assertRaises(ApiError) as caught:
            flr_sessions.get_session(session["id"], OTHER)
        self.assertEqual((caught.exception.status_code, caught.exception.code), (404, "flr_session_not_found"))
        self.assertEqual(flr_sessions.get_session(session["id"], ADMIN)["id"], session["id"])
        self.assertEqual([item["id"] for item in flr_sessions.list_sessions(OWNER)], [session["id"]])
        self.assertEqual(flr_sessions.list_sessions(OTHER), [])
        with self.assertRaises(ApiError):
            flr_sessions.list_folder(session["id"], OTHER, "v2", "/")

    def test_requests_pass_to_the_worker_and_its_refusals_get_http_codes(self) -> None:
        session = self.open()
        self.wait_state(session["id"], "ready")
        self.assertEqual(flr_sessions.list_folder(session["id"], OWNER, "v2", "/etc")["path"], "/etc")
        for path, expected in (("/missing", (404, "flr_path_not_found")), ("/busy", (409, "flr_session_busy"))):
            with self.assertRaises(ApiError) as caught:
                flr_sessions.list_folder(session["id"], OWNER, "v2", path)
            self.assertEqual((caught.exception.status_code, caught.exception.code), expected)

    def test_a_session_that_is_still_opening_asks_to_wait(self) -> None:
        FakeWorker.hold_open = threading.Event()
        session = self.open()
        with self.assertRaises(ApiError) as caught:
            flr_sessions.volumes(session["id"], OWNER)
        self.assertEqual((caught.exception.status_code, caught.exception.code), (409, "flr_session_not_ready"))
        FakeWorker.hold_open.set()
        self.wait_state(session["id"], "ready")
        self.assertEqual(len(flr_sessions.volumes(session["id"], OWNER)["volumes"]), 3)

    def test_a_download_is_logged_with_every_path(self) -> None:
        session = self.open()
        self.wait_state(session["id"], "ready")
        received = bytearray()
        items = [{"volume": "v1", "path": "/Users/ann"}, {"volume": "v1", "path": "/pagefile.sys"}]
        result = flr_sessions.archive(session["id"], OWNER, items, received.extend)
        self.assertEqual((bytes(received), result["format"]), (b"archive", "zip"))
        messages = self.messages(session["id"])
        self.assertIn("ann downloads 2 item(s) as zip: v1:/Users/ann, v1:/pagefile.sys", messages)
        self.assertIn("The download as zip finished: 2 file(s), 7 bytes of data in 0.1 s", messages)
        self.assertTrue(any("could not read 1: C/pagefile.sys" in message for message in messages))
        flr_sessions.archive(session["id"], OWNER, [{"volume": "v2", "path": "/etc"}], received.extend)
        self.assertEqual(FakeWorker.instances[0].archived[-1][1], "tar.gz")


class BusyTests(SessionsFixture):
    def test_a_running_download_shows_in_the_session_and_refuses_other_requests(self) -> None:
        FakeWorker.hold_archive = threading.Event()
        session = self.open()
        self.wait_state(session["id"], "ready")
        self.assertIsNone(self.busy(session["id"]))
        received = bytearray()
        download = threading.Thread(
            target=flr_sessions.archive,
            args=(session["id"], OWNER, [{"volume": "v2", "path": "/etc"}], received.extend),
            kwargs={"filename": "sql-01-20261202-010000.tar.gz"},
        )
        download.start()
        deadline = time.monotonic() + 5
        while not (self.busy(session["id"]) or {}).get("bytes") and time.monotonic() < deadline:
            time.sleep(0.01)

        busy = self.busy(session["id"])
        self.assertEqual(
            {key: busy[key] for key in ("request", "filename", "format", "items", "bytes", "user")},
            {"request": "download", "filename": "sql-01-20261202-010000.tar.gz", "format": "tar.gz", "items": 1,
             "bytes": 4, "user": {"id": "u-ann", "name": "ann"}},
        )
        self.assertTrue(busy["started_at"])
        self.assertEqual(self.busy(session["id"], ADMIN)["request"], "download")
        self.assertEqual(flr_sessions.list_sessions(OWNER)[0]["file_browse"]["busy"]["request"], "download")

        with self.assertRaises(ApiError) as caught:
            flr_sessions.list_folder(session["id"], OWNER, "v2", "/")
        self.assertEqual((caught.exception.status_code, caught.exception.code), (409, "flr_session_busy"))
        self.assertIn("busy with a download of sql-01-20261202-010000.tar.gz by ann", caught.exception.message)
        self.assertEqual(caught.exception.details["busy"]["request"], "download")

        FakeWorker.hold_archive.set()
        download.join(5)
        self.assertEqual(bytes(received), b"archive")
        self.assertIsNone(self.busy(session["id"]))
        # The busy state lives in the server process: the catalog's record never holds it.
        self.assertNotIn("busy", TASKS[session["id"]]["result"]["file_browse"])

    def test_a_search_and_a_count_show_with_their_time_limits(self) -> None:
        session = self.open()
        self.wait_state(session["id"], "ready")
        worker = FakeWorker.instances[0]
        seen = []
        worker.find = lambda *args, **limits: seen.append(self.busy(session["id"])) or {}
        worker.size = lambda items, **limits: seen.append(self.busy(session["id"])) or {}

        flr_sessions.find(session["id"], OWNER, "v2", "/", "*.conf", seconds=None)
        flr_sessions.size(session["id"], OWNER, [{"volume": "v2", "path": "/etc"}], seconds=10)

        self.assertEqual([(busy["request"], busy["seconds"]) for busy in seen], [("find", 60), ("size", 10)])
        self.assertIsNone(self.busy(session["id"]))

    def test_a_busy_worker_without_a_download_keeps_its_own_words(self) -> None:
        session = self.open()
        self.wait_state(session["id"], "ready")
        with self.assertRaises(ApiError) as caught:
            flr_sessions.list_folder(session["id"], OWNER, "v2", "/busy")
        self.assertEqual(caught.exception.message, "An archive is being written in this session")
        self.assertNotIn("busy", caught.exception.details)


class EndTests(SessionsFixture):
    def test_close_ends_the_session_and_frees_the_chain(self) -> None:
        session = self.open()
        self.wait_state(session["id"], "ready")
        self.assertTrue(chain_deletion._sessions_reading_chain([BACKUPS["rp-1"], BACKUPS["rp-2"]]))
        closed = flr_sessions.close_session(session["id"], OWNER)
        self.assertEqual((closed["state"], closed["file_browse"]["state"]), ("completed", "ended"))
        self.assertEqual(closed["message"], "Closed by ann")
        self.assertTrue(FakeWorker.instances[0].closed)
        self.assertNotIn(session["id"], flr_sessions.LIVE)
        self.assertEqual(chain_deletion._sessions_reading_chain([BACKUPS["rp-1"], BACKUPS["rp-2"]]), [])
        with self.assertRaises(ApiError) as caught:
            flr_sessions.volumes(session["id"], OWNER)
        self.assertEqual((caught.exception.status_code, caught.exception.code), (410, "flr_session_ended"))

    def test_a_session_closed_while_it_opens_ends_with_its_worker(self) -> None:
        FakeWorker.hold_open = threading.Event()
        session = self.open()
        deadline = time.monotonic() + 5
        while not FakeWorker.instances and time.monotonic() < deadline:
            time.sleep(0.01)
        closing = threading.Thread(target=flr_sessions.close_session, args=(session["id"], OWNER))
        closing.start()
        FakeWorker.hold_open.set()
        closing.join(5)
        task = self.wait_state(session["id"], "ended")
        self.assertEqual(task["status"], "completed")
        self.assertTrue(FakeWorker.instances[0].closed)

    def test_the_reaper_closes_idle_old_stopped_and_dead_sessions(self) -> None:
        with patch.dict("os.environ", {"ALTASTOR_FLR_SESSIONS_PER_SERVER": "10"}):
            sessions = [self.open(user={**OWNER, "user_id": f"u-{index}"}) for index in range(5)]
        for session in sessions:
            self.wait_state(session["id"], "ready")
        idle, old, stopped, dead, busy = (flr_sessions.LIVE[session["id"]] for session in sessions)
        now = time.monotonic()
        idle.used_at = now - 31 * 60
        old.opened_at = now - 9 * 3600
        session_records.stop_session(stopped.id)
        dead.worker.died = True
        busy.used_at, busy.commands = now - 31 * 60, 1

        self.assertEqual(sorted(flr_sessions.reap_once(now)), sorted([idle.id, old.id, stopped.id, dead.id]))
        outcome = {live.id: (TASKS[live.id]["status"], TASKS[live.id]["result"]["message"])
                   for live in (idle, old, stopped, dead)}
        self.assertEqual(outcome[idle.id], ("completed", "Closed after 30 minutes without a request"))
        self.assertEqual(outcome[old.id], ("completed", "Closed at the end of its lifetime of 8 hours"))
        self.assertEqual(outcome[stopped.id], ("stopped", "Stopped from the session list"))
        self.assertEqual(outcome[dead.id], ("failed", "The FLR worker ended: qemu was killed"))
        self.assertIn(busy.id, flr_sessions.LIVE)

    def test_server_shutdown_closes_every_session(self) -> None:
        session = self.open()
        self.wait_state(session["id"], "ready")
        flr_sessions.shutdown()
        self.assertEqual(TASKS[session["id"]]["status"], "stopped")
        self.assertEqual(flr_sessions.LIVE, {})

    def test_at_start_the_sessions_of_a_stopped_server_end(self) -> None:
        TASKS["old"] = {"id": "old", "task_type": "file_browse", "status": "running", "result": {}, "logs": [],
                        "parameters": {"point_id": "rp-2"}}
        TASKS["restore"] = {"id": "restore", "task_type": "restore", "status": "running", "result": {}, "logs": []}
        leftover = Path(self.settings.base_dir) / "old"
        leftover.mkdir(parents=True)

        self.assertEqual(flr_sessions.recover_at_startup(self.settings), 1)
        self.assertEqual(TASKS["old"]["status"], "stopped")
        self.assertEqual(TASKS["old"]["result"]["file_browse"]["state"], "ended")
        self.assertIn("The server stopped while the session was open", TASKS["old"]["logs"][-1]["message"])
        self.assertEqual(TASKS["restore"]["status"], "running")
        self.assertFalse(leftover.exists())


class HoldTests(SessionsFixture):
    def test_an_open_session_holds_its_chain_and_its_repository(self) -> None:
        session = self.open()
        self.wait_state(session["id"], "ready")
        chain = str(BACKUPS["rp-2"]["chain_id"])
        with self.assertRaises(ApiError) as caught:
            chain_deletion.delete_backup_chain_request(chain, wait=False)
        self.assertEqual((caught.exception.status_code, caught.exception.code), (409, "backup_chain_in_use"))
        self.assertIn(f"File-level restore session {session['id']} is reading the restore points", caught.exception.message)
        self.assertIn("once that session is closed", caught.exception.message)
        busy = repository_shares.sessions_using(REPOSITORIES[self.repository["id"]])
        self.assertEqual([task["id"] for task in busy], [session["id"]])

    def test_the_session_list_shows_file_level_sessions(self) -> None:
        session = self.open()
        self.wait_state(session["id"], "ready")
        listed = session_records.list_sessions(session_type="file_browse", include_logs=False)
        self.assertEqual([item["id"] for item in listed], [session["id"]])
        self.assertEqual(listed[0]["file_browse"]["state"], "ready")


if __name__ == "__main__":
    unittest.main()
