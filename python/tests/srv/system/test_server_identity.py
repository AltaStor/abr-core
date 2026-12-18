# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import asyncio
import json
import os
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from typing import Any
from unittest.mock import patch

from pymongo.errors import AutoReconnect, OperationFailure

from python.srv import backup_server
from python.srv.core import mongo_db_wrapper, systemd_status
from python.srv.services import server_identity
from python.srv.services.server_identity import CatalogDatabaseMissing


class FakeDatabase:
    """A catalog database: the collections that hold records, and system_state."""

    def __init__(self, records: dict[str, int] | None = None, identity: dict[str, Any] | None = None) -> None:
        self.records = dict(records or {})
        self.state: dict[str, dict[str, Any]] = {}
        if identity:
            self.state[server_identity.STATE_ID] = identity

    def count(self, collection: str, _query: dict) -> int:
        return self.records.get(collection, 0)

    def get(self, collection: str, _field: str, doc_id: str) -> dict[str, Any] | None:
        return self.state.get(doc_id) if collection == "system_state" else None

    def upsert(self, collection: str, _field: str, document: dict[str, Any]) -> None:
        if collection == "system_state":
            self.state[str(document["id"])] = dict(document)


class CatalogCase(unittest.TestCase):
    def setUp(self) -> None:
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(server_identity, "credential_key_path", return_value=self.folder / "credentials.key"))
        self.enterContext(patch.object(server_identity, "mongodb_uri", return_value="mongodb://127.0.0.1:27017"))
        self.enterContext(patch.object(server_identity, "mongodb_db_name", return_value="backup_db"))
        self.enterContext(patch.dict(os.environ, {server_identity.DATABASE_WAIT_ENV: "0"}))
        os.environ.pop(server_identity.EMPTY_CATALOG_ENV, None)
        self.enterContext(patch.object(server_identity, "_SERVER_ID", None))
        self.enterContext(patch.dict(mongo_db_wrapper.SYSTEM_STATE, clear=True))

    def use(self, db: FakeDatabase | None, status: str = mongo_db_wrapper.DATABASE_OK) -> None:
        self.enterContext(patch.object(server_identity, "database_status", return_value=status))
        self.enterContext(patch.object(server_identity, "get_database", return_value=db))
        self.enterContext(patch.object(mongo_db_wrapper, "get_database", return_value=db))

    def marker(self) -> dict | None:
        path = self.folder / server_identity.MARKER_NAME
        return json.loads(path.read_text()) if path.exists() else None


class CatalogCheckTests(CatalogCase):
    def test_a_first_start_creates_the_identity_and_its_marker(self) -> None:
        db = FakeDatabase()
        self.use(db)

        server_identity.check_catalog_database()

        server_id = db.state[server_identity.STATE_ID]["server_id"]
        self.assertEqual(self.marker()["server_id"], server_id)
        self.assertEqual(server_identity.server_id(), server_id)

    def test_a_database_of_an_earlier_version_gets_an_identity_and_starts(self) -> None:
        db = FakeDatabase({"jobs": 3, "backups": 40})
        self.use(db)

        server_identity.check_catalog_database()

        self.assertIn(server_identity.STATE_ID, db.state)

    def test_an_unreachable_database_keeps_the_server_from_starting(self) -> None:
        self.use(None, status=mongo_db_wrapper.DATABASE_UNAVAILABLE)

        with self.assertRaises(CatalogDatabaseMissing) as raised:
            server_identity.check_catalog_database()

        self.assertIn("cannot be reached", str(raised.exception))

    def test_a_missing_or_empty_database_of_a_server_that_had_a_catalog_keeps_it_from_starting(self) -> None:
        (self.folder / server_identity.MARKER_NAME).write_text(json.dumps({"server_id": "srv-1", "created_at": "2026-12-01"}))
        db = FakeDatabase()
        self.use(db)

        with self.assertRaises(CatalogDatabaseMissing) as raised:
            server_identity.check_catalog_database()

        self.assertIn("missing or empty", str(raised.exception))
        self.assertIn(server_identity.EMPTY_CATALOG_ENV, str(raised.exception))
        self.assertEqual(db.state, {})

    def test_the_admin_lets_it_start_empty_once_under_the_same_server_id(self) -> None:
        (self.folder / server_identity.MARKER_NAME).write_text(json.dumps({"server_id": "srv-1"}))
        db = FakeDatabase()
        self.use(db)

        with patch.dict(os.environ, {server_identity.EMPTY_CATALOG_ENV: "1"}):
            server_identity.check_catalog_database()

        self.assertEqual(db.state[server_identity.STATE_ID]["server_id"], "srv-1")
        os.environ.pop(server_identity.EMPTY_CATALOG_ENV, None)
        server_identity.check_catalog_database()

    def test_the_database_of_another_server_is_refused(self) -> None:
        (self.folder / server_identity.MARKER_NAME).write_text(json.dumps({"server_id": "srv-1"}))
        self.use(FakeDatabase({"jobs": 1}, identity={"id": server_identity.STATE_ID, "server_id": "srv-2"}))

        with self.assertRaises(CatalogDatabaseMissing) as raised:
            server_identity.check_catalog_database()

        self.assertIn("srv-2", str(raised.exception))

    def test_a_server_without_a_configured_database_is_not_checked(self) -> None:
        with patch.object(server_identity, "mongodb_uri", return_value=None):
            server_identity.check_catalog_database()

        self.assertIsNone(self.marker())

    def test_an_import_hands_the_restored_server_its_id(self) -> None:
        db = FakeDatabase()
        self.use(db)
        server_identity.check_catalog_database()

        server_identity.adopt_server_id({"server_id": "srv-old", "created_at": "2026-11-01"})

        self.assertEqual(server_identity.server_id(), "srv-old")
        self.assertEqual(self.marker()["server_id"], "srv-old")


class CatalogStatusTests(CatalogCase):

    def setUp(self) -> None:
        super().setUp()
        self.reports = self.enterContext(patch.object(systemd_status, "report"))

    def refusal(self) -> CatalogDatabaseMissing:
        with self.assertRaises(CatalogDatabaseMissing) as raised:
            server_identity.check_catalog_database()
        return raised.exception

    def test_a_database_that_never_answers_is_waited_for_and_then_unavailable(self) -> None:
        self.enterContext(patch.dict(os.environ, {server_identity.DATABASE_WAIT_ENV: "6"}))
        self.use(None, status=mongo_db_wrapper.DATABASE_UNAVAILABLE)
        clock = iter([0.0, 0.0, 3.0, 7.0])
        self.enterContext(patch.object(server_identity.time, "monotonic", lambda: next(clock)))
        self.enterContext(patch.object(server_identity.time, "sleep"))

        refusal = self.refusal()

        self.assertEqual(refusal.status, systemd_status.UNAVAILABLE)
        self.assertEqual([call.args[0] for call in self.reports.call_args_list], [systemd_status.WAITING])

    def test_the_wait_is_reported_before_the_first_answer_so_a_restart_shows_it_at_once(self) -> None:
        order = []
        self.reports.side_effect = lambda text: order.append(text)
        self.use(FakeDatabase())
        server_identity.database_status.side_effect = lambda: order.append("asked") or mongo_db_wrapper.DATABASE_OK

        server_identity.check_catalog_database()

        self.assertEqual(order, [systemd_status.WAITING, "asked"])

    def test_a_database_that_cannot_be_opened_is_unavailable(self) -> None:
        self.use(None)

        self.assertEqual(self.refusal().status, systemd_status.UNAVAILABLE)

    def test_an_empty_catalog_or_one_of_another_server_is_missing(self) -> None:
        (self.folder / server_identity.MARKER_NAME).write_text(json.dumps({"server_id": "srv-1"}))
        for db in (FakeDatabase(), FakeDatabase({"jobs": 1}, identity={"id": server_identity.STATE_ID, "server_id": "srv-2"})):
            self.use(db)
            with self.subTest(identity=bool(db.state)):
                self.assertEqual(self.refusal().status, systemd_status.MISSING)

    def test_a_marker_that_cannot_be_read_has_its_own_text(self) -> None:
        (self.folder / server_identity.MARKER_NAME).write_text("{not json")
        self.use(FakeDatabase())

        self.assertEqual(self.refusal().status, systemd_status.MARKER_UNREADABLE)

    def test_every_refusal_text_for_systemd_is_one_of_the_table(self) -> None:
        self.assertIn(CatalogDatabaseMissing("x").status, systemd_status.STATUS_TEXTS)


class StartupStatusTests(unittest.TestCase):

    def setUp(self) -> None:
        self.reports = self.enterContext(patch.object(systemd_status, "report"))
        self.watch = self.enterContext(patch.object(backup_server, "DATABASE_WATCH"))

    def test_a_refused_catalog_is_reported_with_its_fixed_text(self) -> None:
        refusal = CatalogDatabaseMissing(
            "The catalog database cannot be reached at mongodb://abr:s3cret@10.0.0.5:27017 after 120 seconds",
            status=systemd_status.UNAVAILABLE,
        )

        async def start() -> None:
            async with backup_server.lifespan(backup_server.app):
                pass

        with (
            patch.object(backup_server.server_identity, "check_catalog_database", side_effect=refusal),
            self.assertLogs(backup_server.logger, "CRITICAL"),
            self.assertRaises(CatalogDatabaseMissing),
        ):
            asyncio.run(start())

        self.reports.assert_called_once_with(systemd_status.UNAVAILABLE)
        self.watch.start.assert_not_called()

    def test_a_catalog_that_passes_clears_the_status_and_starts_the_watch(self) -> None:
        events = []
        self.reports.side_effect = lambda text: events.append(("report", text))
        self.watch.start.side_effect = lambda: events.append(("watch", None))

        with (
            patch.object(backup_server.server_identity, "check_catalog_database"),
            patch.object(backup_server, "load_registered_hypervisors", side_effect=RuntimeError("stop here")),
            self.assertLogs(backup_server.logger, "ERROR"),
            self.assertRaises(RuntimeError),
        ):
            asyncio.run(self.start())

        self.assertEqual(events[:2], [("report", systemd_status.ALL_WELL), ("watch", None)])
        self.assertNotIn(("report", systemd_status.UNAVAILABLE), events)
        self.watch.stop.assert_called_once()

    def test_a_database_lost_during_the_start_is_reported_unavailable(self) -> None:
        lost = (
            ("catalog check", "check_catalog_database", OperationFailure("not authorized on backup_db to execute find")),
            ("catalog load", "load_registered_hypervisors", AutoReconnect("10.0.0.5:27017: connection refused")),
        )
        for name, step, failure in lost:
            with self.subTest(name):
                self.reports.reset_mock()
                with ExitStack() as stack:
                    stack.enter_context(patch.object(backup_server.server_identity, "check_catalog_database"))
                    target = backup_server.server_identity if step == "check_catalog_database" else backup_server
                    stack.enter_context(patch.object(target, step, side_effect=failure))
                    stack.enter_context(self.assertLogs(backup_server.logger, "ERROR"))
                    stack.enter_context(self.assertRaises(type(failure)))
                    asyncio.run(self.start())

                self.assertEqual(self.reports.call_args.args, (systemd_status.UNAVAILABLE,))

    @staticmethod
    async def start() -> None:
        async with backup_server.lifespan(backup_server.app):
            pass


class ServerExitTests(unittest.TestCase):
    """What the server's process ends with, which decides whether systemd starts it again."""

    def serve(self, *, started: bool) -> None:
        class Server:
            """A uvicorn that returns from its run, as some releases do after a failed startup too."""

            def __init__(self, _config: Any) -> None:
                self.started = False

            def run(self) -> None:
                self.started = started

        with patch.object(backup_server.uvicorn, "Server", Server):
            backup_server.serve(None)

    def test_a_startup_that_only_returns_ends_with_a_failure(self) -> None:
        with self.assertRaises(SystemExit) as stopped:
            self.serve(started=False)

        self.assertEqual(stopped.exception.code, 3)

    def test_a_server_that_ran_ends_normally(self) -> None:
        self.serve(started=True)


if __name__ == "__main__":
    unittest.main()
