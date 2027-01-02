# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)
#
# The file-level restore API with a fake worker: who may open and use a session, the one-time download links, the
# stream of an archive, and what the audit log and the session log keep of it.

from __future__ import annotations

import dataclasses
import re
import tempfile
import time
from unittest.mock import patch

from fastapi.testclient import TestClient

from python.srv.backup_server import app
from python.srv.core.mongo_db_wrapper import BACKUPS, REPOSITORIES, TASKS
from python.srv.services import audit_service, flr_downloads, flr_sessions, rbac
from python.srv.services.engine import point_records, repository_admin
from python.srv.services.flr_worker import FlrWorkerError
from python.tests.srv.rbac.rbac_case import USER_PASSWORD, RbacApiCase

from .test_flr_sessions import LIMITS, FakeWorker, arguments_of, chains_of

API = "/api/v1/restore/files"


class ApiWorker(FakeWorker):
    """The fake worker, with search, counting and an archive that a test can make fail."""

    archive_failure: FlrWorkerError | None = None
    break_after_first_chunk = False
    calls: list[tuple] = []

    def entry(self, volume: str, path: str) -> dict:
        return {"name": "hosts", "type": "file", "size": 9, "volume": volume, "path": path, "xattrs": []}

    def find(self, volume: str, path: str, pattern: str, **limits) -> dict:
        self.calls.append(("find", volume, path, pattern, limits))
        return {"volume": volume, "path": path, "matches": [], "truncated": None, "folders": 1, "unreadable": 0,
                "seconds": 0.1}

    def size(self, items, **limits) -> dict:
        self.calls.append(("size", items, limits))
        return {"files": 3, "folders": 1, "links": 0, "others": 0, "bytes": 1234, "unreadable": 0,
                "complete": True, "seconds": 0.1}

    def archive(self, items, archive_format, sink, *, compression="deflate") -> dict:
        self.calls.append(("archive", items, archive_format, compression))
        if self.archive_failure is not None:
            raise self.archive_failure
        sink(b"first-")
        if self.break_after_first_chunk:
            raise FlrWorkerError("io_error", "Input/output error reading the disk")
        sink(b"second")
        return {"format": archive_format, "files": len(items), "data_bytes": 12, "seconds": 0.1, "skipped": [],
                "skipped_count": 0, "errors": [], "error_count": 0}


class FileRestoreApiCase(RbacApiCase):
    def setUp(self) -> None:
        super().setUp()
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        for store in (BACKUPS, REPOSITORIES, TASKS):
            store.clear()
            self.addCleanup(store.clear)
        flr_sessions.LIVE.clear()
        self.addCleanup(flr_sessions.LIVE.clear)
        flr_downloads.clear_links()
        self.addCleanup(flr_downloads.clear_links)
        ApiWorker.instances, ApiWorker.calls = [], []
        ApiWorker.archive_failure, ApiWorker.break_after_first_chunk = None, False
        for patcher in (
            patch.dict("os.environ", {**LIMITS, "ALTASTOR_FLR_DOWNLOAD_LINK_SECONDS": "300"}),
            patch.object(flr_sessions, "FlrWorker", ApiWorker),
            patch.object(flr_sessions, "installed_problem", return_value=None),
            patch.object(flr_sessions, "disk_chains", side_effect=chains_of),
            patch.object(flr_sessions, "plugin_arguments", side_effect=arguments_of),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        repository = repository_admin.create_repository_record({"name": "repo", "type": "local", "path": self.folder.name})
        BACKUPS["rp-1"] = point_records.normalize_backup_point({
            "id": "rp-1", "job_id": "job-nightly", "job_name": "nightly", "vm_id": "vm-1", "vm_name": "sql-01",
            "inventory_id": "inv-1", "inventory_name": "pve", "repository_id": repository["id"],
            "repository_name": "repo", "execution_type": "ActiveFull", "hypervisor_kind": "proxmox-ve",
            "created_at": "2026-12-02T01:00:00+00:00", "status": "available",
            "artifact": {"manifest_path": f"{self.folder.name}/rp-1.json", "backup_root": self.folder.name},
        })
        self.create_user("rita", rbac.RESTORE_OPERATOR)
        self.rita = {"Authorization": f"Bearer {self.login('rita', USER_PASSWORD)}"}
        self.remy = self.headers(rbac.RESTORE_OPERATOR)

    def open_ready(self, headers: dict | None = None) -> str:
        response = self.client.post(f"{API}/sessions", json={"restore_point_id": "rp-1"}, headers=headers or self.remy)
        self.assertEqual(response.status_code, 200, response.text)
        session_id = response.json()["id"]
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            state = self.client.get(f"{API}/sessions/{session_id}", headers={**(headers or self.remy), "X-ABR-Refresh": "1"})
            if state.json()["file_browse"]["state"] == "ready":
                return session_id
            time.sleep(0.01)
        self.fail(f"session {session_id} did not open: {state.json()}")

    def link(self, session_id: str, items: list[dict], headers: dict | None = None, **body) -> dict:
        response = self.client.post(
            f"{API}/sessions/{session_id}/downloads", json={"items": items, **body}, headers=headers or self.remy
        )
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()


class SessionAccessTests(FileRestoreApiCase):
    def test_a_restore_operator_opens_a_point_and_lists_a_folder(self) -> None:
        session_id = self.open_ready()
        session = self.client.get(f"{API}/sessions/{session_id}", headers=self.remy).json()
        self.assertEqual(session["file_browse"]["point_created_at"], "2026-12-02T01:00:00+00:00")
        self.assertEqual([volume["id"] for volume in session["file_browse"]["volumes"]], ["v1", "v2", "v3"])

        listing = self.client.get(f"{API}/sessions/{session_id}/entries", params={"volume": "v2", "path": "/etc"},
                                  headers=self.remy)
        self.assertEqual(listing.status_code, 200, listing.text)
        self.assertEqual((listing.json()["volume"], listing.json()["path"]), ("v2", "/etc"))
        details = self.client.get(f"{API}/sessions/{session_id}/entry", params={"volume": "v2", "path": "/etc/hosts"},
                                  headers=self.remy)
        self.assertEqual(details.json()["name"], "hosts")

    def test_a_copied_point_is_shown_with_the_time_of_its_backup(self) -> None:
        name = "opened restore point rp-1 of sql-01, taken "
        for source, taken, logged in (
            (None, "2026-12-02T01:00:00+00:00", "2026-12-02T01:00:00+00:00, from repository repo"),
            (
                {"created_at": "2026-12-01T22:00:00+00:00"},
                "2026-12-01T22:00:00+00:00",
                "2026-12-01T22:00:00+00:00 (copied 2026-12-02T01:00:00+00:00), from repository repo",
            ),
            (
                {"created_at": "2026-12-01T23:00:00+00:00", "taken_at": "2026-12-01T22:00:00+00:00"},
                "2026-12-01T22:00:00+00:00",
                "2026-12-01T22:00:00+00:00 (copied 2026-12-02T01:00:00+00:00), from repository repo",
            ),
        ):
            with self.subTest(source=source):
                BACKUPS["rp-1"] = {**BACKUPS["rp-1"], "copy_source": source}
                session_id = self.open_ready()
                task = TASKS[session_id]
                self.assertEqual(task["result"]["file_browse"]["point_created_at"], taken)
                self.assertTrue(task["logs"][0]["message"].endswith(name + logged), task["logs"][0]["message"])
                stamp = re.sub(r"[^0-9]", "", taken)[:14]
                self.assertEqual(flr_downloads._filename(task, "zip"), f"sql-01-{stamp[:8]}-{stamp[8:]}.zip")
                self.client.delete(f"{API}/sessions/{session_id}", headers=self.remy)

    def test_roles_that_do_not_restore_cannot_open_a_session(self) -> None:
        for role in (rbac.BACKUP_OPERATOR, rbac.AUDITOR):
            with self.subTest(role=role):
                response = self.client.post(f"{API}/sessions", json={"restore_point_id": "rp-1"},
                                            headers=self.headers(role))
                self.assertEqual(response.status_code, 403, response.text)
                self.assertEqual(response.json()["error"]["details"]["function_id"], "restore.files_browse")
        self.assertEqual(flr_sessions.LIVE, {})

    def test_another_users_session_does_not_exist_for_them_but_does_for_an_administrator(self) -> None:
        session_id = self.open_ready()
        mine = self.client.get(f"{API}/sessions", headers=self.remy).json()["items"]
        self.assertEqual([session["id"] for session in mine], [session_id])

        self.assertEqual(self.client.get(f"{API}/sessions", headers=self.rita).json()["items"], [])
        refused = self.client.get(f"{API}/sessions/{session_id}/entries", params={"volume": "v2"}, headers=self.rita)
        self.assertEqual((refused.status_code, refused.json()["error"]["code"]), (404, "flr_session_not_found"))
        self.assertEqual(self.client.delete(f"{API}/sessions/{session_id}", headers=self.rita).status_code, 404)

        admin = self.headers(rbac.ADMINISTRATOR)
        self.assertEqual(self.client.get(f"{API}/sessions/{session_id}", headers=admin).status_code, 200)
        self.assertEqual(len(self.client.get(f"{API}/sessions", headers=admin).json()["items"]), 1)

    def test_a_closed_session_is_listed_only_with_the_ended_ones_and_serves_no_more(self) -> None:
        session_id = self.open_ready()
        closed = self.client.delete(f"{API}/sessions/{session_id}", headers=self.remy)
        self.assertEqual((closed.status_code, closed.json()["state"]), (200, "completed"))
        self.assertEqual(self.client.get(f"{API}/sessions", headers=self.remy).json()["items"], [])
        ended = self.client.get(f"{API}/sessions", params={"ended": "true"}, headers=self.remy).json()["items"]
        self.assertEqual(ended[0]["file_browse"]["state"], "ended")
        gone = self.client.get(f"{API}/sessions/{session_id}/entries", params={"volume": "v2"}, headers=self.remy)
        self.assertEqual((gone.status_code, gone.json()["error"]["code"]), (410, "flr_session_ended"))

    def test_the_session_says_what_holds_it_and_a_refused_request_names_it(self) -> None:
        session_id = self.open_ready()
        session = self.client.get(f"{API}/sessions/{session_id}", headers=self.remy).json()
        self.assertIsNone(session["file_browse"]["busy"])
        running = {"request": "download", "started_at": "2026-12-06T18:00:00Z",
                   "user": {"id": "u-remy", "name": "remy"}, "filename": "sql-01.tar.gz", "format": "tar.gz",
                   "items": 2, "bytes": 1048576}
        flr_sessions.LIVE[session_id].busy[0] = running

        session = self.client.get(f"{API}/sessions/{session_id}", headers=self.remy).json()
        self.assertEqual(session["file_browse"]["busy"], running)
        refused = self.client.get(f"{API}/sessions/{session_id}/entries", params={"volume": "v2", "path": "/busy"},
                                  headers=self.remy)
        self.assertEqual(refused.status_code, 409, refused.text)
        error = refused.json()["error"]
        self.assertEqual((error["code"], error["details"]["busy"]), ("flr_session_busy", running))
        self.assertIn("busy with a download of sql-01.tar.gz by remy", error["message"])

    def test_find_and_size_pass_their_bounds_to_the_worker(self) -> None:
        session_id = self.open_ready()
        found = self.client.post(f"{API}/sessions/{session_id}/find", headers=self.remy, json={
            "volume": "v2", "path": "/etc", "pattern": "*.conf", "limit": 50, "seconds": 5, "case_sensitive": True,
        })
        self.assertEqual(found.status_code, 200, found.text)
        sized = self.client.post(f"{API}/sessions/{session_id}/size", headers=self.remy,
                                 json={"items": [{"volume": "v2", "path": "/etc"}], "seconds": 7})
        self.assertEqual(sized.json()["bytes"], 1234)
        self.assertEqual(ApiWorker.calls, [
            ("find", "v2", "/etc", "*.conf", {"limit": 50, "seconds": 5, "case_sensitive": True}),
            ("size", [{"volume": "v2", "path": "/etc"}], {"seconds": 7}),
        ])

    def test_a_search_needs_a_volume_and_a_pattern(self) -> None:
        session_id = self.open_ready()
        for body in ({"pattern": "*.conf"}, {"volume": "v2"}, {"volume": 2, "pattern": "x"}):
            with self.subTest(body=body):
                response = self.client.post(f"{API}/sessions/{session_id}/find", json=body, headers=self.remy)
                self.assertEqual((response.status_code, response.json()["error"]["code"]), (422, "invalid_argument"))


class DownloadTests(FileRestoreApiCase):
    def test_a_link_downloads_once_without_the_session_token(self) -> None:
        session_id = self.open_ready()
        link = self.link(session_id, [{"volume": "v2", "path": "/etc"}])
        self.assertEqual((link["format"], link["filename"]), ("tar.gz", "sql-01-20261202-010000.tar.gz"))
        self.assertTrue(link["url"].endswith(link["token"]))

        response = self.client.get(link["url"])
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.content, b"first-second")
        self.assertEqual(response.headers["content-type"], "application/gzip")
        self.assertNotIn("content-encoding", response.headers)  # a browser would unpack the archive as it saves it
        self.assertEqual(response.headers["content-disposition"],
                         'attachment; filename="sql-01-20261202-010000.tar.gz"')
        self.assertEqual(response.headers["cache-control"], "no-store")

        again = self.client.get(link["url"])
        self.assertEqual((again.status_code, again.json()["error"]["code"]), (404, "link_not_found"))

    def test_windows_drives_download_as_zip_unless_another_format_is_asked_for(self) -> None:
        session_id = self.open_ready()
        self.assertEqual(self.link(session_id, [{"volume": "v1", "path": "/Users"}])["format"], "zip")
        mixed = [{"volume": "v1", "path": "/Users"}, {"volume": "v2", "path": "/etc"}]
        self.assertEqual(self.link(session_id, mixed)["format"], "tar.gz")
        self.assertEqual(self.link(session_id, mixed, format="zip", compression="store")["compression"], "store")

    def test_a_plain_tar_is_refused(self) -> None:
        response = self.client.post(f"{API}/sessions/{self.open_ready()}/downloads", headers=self.remy,
                                    json={"items": [{"volume": "v2", "path": "/etc"}], "format": "tar"})
        self.assertEqual((response.status_code, response.json()["error"]["code"]), (422, "invalid_argument"))

    def test_a_download_is_audited_with_the_point_and_the_first_paths_and_logged_in_full(self) -> None:
        session_id = self.open_ready()
        items = [{"volume": "v2", "path": f"/home/user{number}"} for number in range(12)]
        link = self.link(session_id, items)
        self.assertEqual(self.client.get(link["url"]).status_code, 200)

        asked, downloaded = self.audit(function_id="restore.files_download")
        for entry in (asked, downloaded):
            self.assertEqual((entry["user"], entry["result"]), ("remy", audit_service.ALLOWED))
            self.assertEqual(entry["target"], {"type": "session", "id": session_id, "name": "sql-01"})
            self.assertEqual(entry["details"]["paths_count"], 12)
            self.assertEqual(entry["details"]["paths"], [f"v2:/home/user{number}" for number in range(10)])
            self.assertEqual(entry["details"]["format"], "tar.gz")
        self.assertEqual([asked["details"]["step"], downloaded["details"]["step"]], ["link", "download"])
        self.assertEqual(downloaded["details"]["restore_point_id"], "rp-1")
        self.assertNotIn(link["token"], repr(downloaded))

        log = [entry["message"] for entry in TASKS[session_id]["logs"]]
        self.assertTrue(any(message.startswith("remy downloads 12 item(s) as tar.gz:") and "v2:/home/user11" in message
                            for message in log))
        self.assertTrue(any(message.startswith("The download as tar.gz finished") for message in log))

    def test_opening_a_session_is_audited_even_when_the_request_calls_itself_a_refresh(self) -> None:
        session_id = self.open_ready({**self.remy, "X-ABR-Refresh": "1"})
        [opened] = self.audit(function_id="restore.files_browse", session_id=session_id)
        self.assertEqual(opened["target"], {"type": "restore_point", "id": "rp-1", "name": "sql-01"})
        self.assertEqual(len(self.audit(function_id="restore.files_browse")), 1)

    def test_a_link_is_refused_once_its_user_may_no_longer_download(self) -> None:
        session_id = self.open_ready()
        link = self.link(session_id, [{"volume": "v2", "path": "/etc"}])
        self.client.patch(f"/api/v1/users/{self.user_id('remy')}", json={"role": rbac.AUDITOR},
                          headers=self.headers(rbac.ADMINISTRATOR))
        response = self.client.get(link["url"])
        self.assertEqual((response.status_code, response.json()["error"]["code"]), (403, "permission_denied"))
        denied = self.audit(function_id="restore.files_download")[-1]
        self.assertEqual((denied["user"], denied["role"], denied["result"]), ("remy", rbac.AUDITOR, audit_service.DENIED))
        self.assertEqual(denied["target"]["id"], session_id)

    def test_another_users_link_is_not_served_to_them_and_stays_for_its_user(self) -> None:
        session_id = self.open_ready()
        link = self.link(session_id, [{"volume": "v2", "path": "/etc"}])
        refused = self.client.get(link["url"], headers=self.rita)
        self.assertEqual((refused.status_code, refused.json()["error"]["code"]), (404, "link_not_found"))
        self.assertEqual(self.client.get(link["url"], headers=self.remy).status_code, 200)

    def test_an_expired_link_is_refused(self) -> None:
        session_id = self.open_ready()
        link = self.link(session_id, [{"volume": "v2", "path": "/etc"}])
        for key, stored in list(flr_downloads._LINKS.items()):
            flr_downloads._LINKS[key] = dataclasses.replace(stored, expires_at=time.monotonic() - 1)
        response = self.client.get(link["url"])
        self.assertEqual((response.status_code, response.json()["error"]["code"]), (404, "link_not_found"))

    def test_a_link_needs_readable_volumes_of_the_session(self) -> None:
        session_id = self.open_ready()
        cases = (([{"volume": "v3", "path": "/"}], 409, "flr_volume_unreadable"),
                 ([{"volume": "v9", "path": "/"}], 404, "flr_volume_not_found"),
                 ([], 422, "invalid_argument"),
                 ([{"volume": "v2", "path": "/etc"}] * 10_001, 422, "invalid_argument"))
        for items, status, code in cases:
            with self.subTest(code=code, items=len(items)):
                response = self.client.post(f"{API}/sessions/{session_id}/downloads", json={"items": items},
                                            headers=self.remy)
                self.assertEqual((response.status_code, response.json()["error"]["code"]), (status, code))
        bad_format = self.client.post(f"{API}/sessions/{session_id}/downloads", headers=self.remy,
                                      json={"items": [{"volume": "v2", "path": "/"}], "format": "rar"})
        self.assertEqual(bad_format.status_code, 422)

    def test_a_selection_the_worker_cannot_read_answers_with_its_error(self) -> None:
        session_id = self.open_ready()
        ApiWorker.archive_failure = FlrWorkerError("not_found", "v2:/gone: No such file or directory")
        link = self.link(session_id, [{"volume": "v2", "path": "/gone"}])
        response = self.client.get(link["url"])
        self.assertEqual((response.status_code, response.json()["error"]["code"]), (404, "flr_path_not_found"))

    def test_a_download_that_breaks_off_does_not_end_as_a_whole_archive(self) -> None:
        session_id = self.open_ready()
        ApiWorker.break_after_first_chunk = True
        link = self.link(session_id, [{"volume": "v2", "path": "/etc"}])
        sent: list[dict] = []

        async def recording(scope, receive, send):
            # What the whole application sends, every middleware included: that is what the client gets.
            async def keep(message):
                sent.append(message)
                await send(message)

            await app(scope, receive, keep)

        with self.assertLogs(flr_downloads.LOGGER, "WARNING"):
            TestClient(recording).get(link["url"])
        self.assertEqual(sent[0]["status"], 200)
        self.assertEqual(b"".join(message.get("body", b"") for message in sent[1:]), b"first-")
        self.assertTrue(all(message.get("more_body", False) for message in sent[1:]))

        ApiWorker.break_after_first_chunk = False
        sent.clear()
        self.assertEqual(TestClient(recording).get(self.link(session_id, [{"volume": "v2", "path": "/etc"}])["url"]).content,
                         b"first-second")
        self.assertFalse(sent[-1].get("more_body", False))
        log = [entry["message"] for entry in TASKS[session_id]["logs"]]
        self.assertTrue(any("did not finish: Input/output error" in message for message in log))

    def test_a_user_holds_a_bounded_number_of_unused_links(self) -> None:
        session_id = self.open_ready()
        for _ in range(flr_downloads.LINKS_PER_USER):
            self.link(session_id, [{"volume": "v2", "path": "/etc"}])
        response = self.client.post(f"{API}/sessions/{session_id}/downloads", headers=self.remy,
                                    json={"items": [{"volume": "v2", "path": "/etc"}]})
        self.assertEqual((response.status_code, response.json()["error"]["code"]), (409, "flr_download_links"))
