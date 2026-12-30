# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import asyncio
import base64
import json
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from fastapi.testclient import TestClient

from python.srv.api import request_limit
from python.srv.backup_server import app
from python.srv.core import mongo_db_wrapper
from python.srv.core.mongo_db_wrapper import SESSIONS, USERS, renew_session
from python.srv.services import auth_service
from python.srv.services.engine import catalog_snapshots
from python.tests.cheap_passwords import set_up_module

KIB, MIB = 2**10, 2**20
LOGIN, REPOSITORIES, IMPORT = "/api/v1/auth/login", "/api/v1/repositories", "/api/v1/system/catalog-restore"
SMALL_LIMITS = {"ABR_MAX_REQUEST_BYTES": str(100 * KIB), "ABR_MAX_IMPORT_BYTES": str(200 * KIB)}


def setUpModule() -> None:
    set_up_module()


def _chunks(body: bytes):
    for start in range(0, len(body), 16 * KIB):
        yield body[start : start + 16 * KIB]


class RequestLimitTests(unittest.TestCase):
    def setUp(self) -> None:
        self._forget()
        self.addCleanup(self._forget)
        environment = {
            "ABR_BOOTSTRAP_ADMIN_USER": "admin", "ABR_BOOTSTRAP_ADMIN_PASSWORD": "placeholder-password", **SMALL_LIMITS
        }
        self.enterContext(patch.dict("os.environ", environment))
        self.client = self.enterContext(TestClient(app))
        self.token = self._login().json()["token"]

    @staticmethod
    def _forget() -> None:
        USERS.clear()
        SESSIONS.clear()
        auth_service.reset_login_lockout_state_for_testing()

    def _login(self, **extra):
        return self.client.post(LOGIN, json={"name": "admin", "password": "placeholder-password", **extra})

    def _post(self, path: str, size: int, *, token: str | None = None, chunked: bool = False):
        frame = len(json.dumps({"password": "x", "archive_base64": ""}))
        body = json.dumps({"password": "x", "archive_base64": "A" * (size - frame)}).encode()
        headers = {"Content-Type": "application/json"} | ({"Authorization": f"Bearer {token}"} if token else {})
        return self.client.post(path, content=_chunks(body) if chunked else body, headers=headers)

    def _assert_refused(self, response, status: int, code: str, limit: int | None = None) -> None:
        self.assertEqual(response.status_code, status, response.text)
        error = response.json()["error"]
        self.assertEqual(error["code"], code)
        if limit is not None:
            self.assertEqual(error["details"], {"limit_bytes": limit})
        self.assertEqual(response.headers["connection"], "close")
        self.assertIn("X-ABR-API-Version", response.headers)
        self.assertIn("X-Frame-Options", response.headers)

    def test_a_request_over_the_limit_is_refused_with_and_without_a_length(self) -> None:
        for chunked in (False, True):
            for path, limit in ((REPOSITORIES, 100), (IMPORT, 200)):
                with self.subTest(path, chunked=chunked):
                    refused = self._post(path, limit * KIB + 1, token=self.token, chunked=chunked)
                    self._assert_refused(refused, 413, "request_too_large", limit * KIB)

    def test_a_request_of_the_limit_is_served(self) -> None:
        for chunked in (False, True):
            for path, limit in ((REPOSITORIES, 100), (IMPORT, 200)):
                with self.subTest(path, chunked=chunked):
                    served = self._post(path, limit * KIB, token=self.token, chunked=chunked)
                    self.assertNotIn(served.status_code, (401, 413))

    def test_without_a_sign_in_64_kib_is_the_most(self) -> None:
        for chunked in (False, True):
            for path in (LOGIN, REPOSITORIES, IMPORT):
                with self.subTest(path, chunked=chunked):
                    self._assert_refused(self._post(path, 64 * KIB + 1, chunked=chunked), 413, "request_too_large", 64 * KIB)
                    self.assertNotEqual(self._post(path, 64 * KIB, chunked=chunked).status_code, 413)

    def test_the_import_limit_is_for_those_who_may_import(self) -> None:
        auth_service.create_user({"name": "et-auditor", "password": "placeholder-password", "role": "auditor"})
        auditor = self._login(name="et-auditor").json()["token"]
        for chunked in (False, True):
            with self.subTest(chunked=chunked):
                refused = self._post(IMPORT, 150 * KIB, token=auditor, chunked=chunked)
                self._assert_refused(refused, 403, "permission_denied")
                self.assertNotIn(self._post(IMPORT, 150 * KIB, token=self.token, chunked=chunked).status_code, (401, 403, 413))
        with patch("python.srv.services.audit_service.append_audit_record") as recorded:
            self.assertEqual(self._post(IMPORT, 90 * KIB, token=auditor).status_code, 403)
        recorded.assert_called()

    def test_an_expired_session_is_told_to_sign_in(self) -> None:
        renew_session(self.token, {"expires_at": (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()})
        for chunked in (False, True):
            with self.subTest(chunked=chunked):
                self._assert_refused(self._post(IMPORT, 150 * KIB, token=self.token, chunked=chunked), 401, "unauthorized")

    def test_the_sign_in_keeps_its_limit_for_a_signed_in_client(self) -> None:
        self._assert_refused(self._post(LOGIN, 65 * KIB, token=self.token), 413, "request_too_large", 64 * KIB)

    def test_an_import_takes_the_larger_of_the_two_settings(self) -> None:
        with patch.dict("os.environ", {"ABR_MAX_REQUEST_BYTES": str(300 * KIB)}):
            self.assertEqual(request_limit.request_limit(IMPORT), (300 * KIB, "ABR_MAX_IMPORT_BYTES"))

    def test_a_setting_that_would_refuse_every_request_is_replaced_by_the_default(self) -> None:
        with patch.dict("os.environ", {"ABR_MAX_REQUEST_BYTES": "0"}):
            self.assertEqual(request_limit.request_limit(REPOSITORIES), (16 * MIB, "ABR_MAX_REQUEST_BYTES"))

    def test_a_refused_request_leaves_no_session_in_use_and_no_audit_record(self) -> None:
        with patch("python.srv.services.audit_service.append_audit_record") as recorded:
            self._post(REPOSITORIES, 101 * KIB, token=self.token, chunked=True)
            self._post(LOGIN, 101 * KIB, chunked=True)
        recorded.assert_not_called()
        self.assertEqual(mongo_db_wrapper._SESSION_USES, {})

    def test_a_configuration_export_larger_than_other_requests_is_imported(self) -> None:
        padding = base64.b85encode(b"".join(index.to_bytes(4, "big") for index in range(40_000))).decode()
        USERS["et-large"] = {"id": "et-large", "name": "et-large", "role": "viewer", "enabled": True, "note": padding}
        _, archive = catalog_snapshots.catalog_snapshot_archive("placeholder-password")
        del USERS["et-large"]
        body = {"password": "placeholder-password", "archive_base64": base64.b64encode(archive).decode()}
        self.assertGreater(len(json.dumps(body)), 100 * KIB)
        with patch.dict("os.environ", {"ABR_MAX_IMPORT_BYTES": str(2 * MIB)}):
            imported = self.client.post(IMPORT, json=body, headers={"Authorization": f"Bearer {self.token}"})
        self.assertEqual(imported.status_code, 200, imported.text)
        self.assertEqual(USERS["et-large"]["note"], padding)


class RefusedRequestTests(unittest.IsolatedAsyncioTestCase):
    async def _call(self, messages, inner, headers=(), path=REPOSITORIES):
        sent = []
        incoming = iter(messages)

        async def receive():
            message = next(incoming, None)
            if message is None:
                await asyncio.Event().wait()
            return message

        async def send(message) -> None:
            sent.append(message)

        scope = {"type": "http", "method": "POST", "path": path, "headers": list(headers), "client": None}
        await request_limit.RequestLimitMiddleware(inner)(scope, receive, send)
        return sent

    async def test_the_answer_goes_out_before_the_rest_of_the_body_is_discarded(self) -> None:
        async def unused(*_args) -> None:
            self.fail("the application must not see the request")

        late = [{"type": "http.request", "body": b"x" * 10, "more_body": more} for more in (True, True, False)]
        sent = await self._call(late, unused, [(b"content-length", str(65 * KIB).encode())])
        self.assertEqual([message["type"] for message in sent], ["http.response.start"] + ["http.response.body"] * 2)
        self.assertEqual((sent[0]["status"], sent[1]["more_body"], sent[2]["more_body"]), (413, True, False))
        self.assertIn(b"request_too_large", sent[1]["body"])

    async def test_a_line_break_in_the_path_does_not_reach_the_log(self) -> None:
        with self.assertLogs(request_limit.LOGGER, "WARNING") as logged:
            await self._call([{"type": "http.disconnect"}], None, [(b"content-length", b"99999")], path="/x\nforged line")
        self.assertNotIn("\n", logged.records[0].getMessage())
        self.assertIn("/x%0Aforged%20line", logged.records[0].getMessage())

    async def test_a_client_that_neither_sends_nor_leaves_is_not_waited_for_long(self) -> None:
        with patch.object(request_limit, "LATE_BODY_SECONDS", 0.01):
            sent = await self._call([], None, [(b"content-length", str(65 * KIB).encode())])
        self.assertEqual(sent[-1], {"type": "http.response.body", "body": b"", "more_body": False})

    async def test_a_request_refused_at_its_last_part_is_answered_without_waiting(self) -> None:
        async def reader(_scope, receive, _send) -> None:
            await receive()

        with patch.object(request_limit, "LATE_BODY_SECONDS", 60):
            call = self._call([{"type": "http.request", "body": b"x" * 65 * KIB, "more_body": False}], reader)
            sent = await asyncio.wait_for(call, 5)
        self.assertEqual((sent[0]["status"], sent[-1]["more_body"]), (413, False))

    async def test_a_client_that_leaves_ends_the_request(self) -> None:
        sent = await self._call([{"type": "http.disconnect"}], None, [(b"content-length", str(65 * KIB).encode())])
        self.assertEqual(sent[0]["status"], 413)

    async def test_the_application_gets_nothing_more_once_the_limit_is_passed(self) -> None:
        seen = []

        async def reader(_scope, receive, send) -> None:
            for _ in range(4):
                seen.append((await receive())["type"])
            await send({"type": "http.response.start", "status": 200, "headers": []})
            raise RuntimeError("the client is gone")

        body = [{"type": "http.request", "body": b"x" * 40 * KIB, "more_body": True} for _ in range(3)]
        sent = await self._call([*body, {"type": "http.disconnect"}], reader)
        self.assertEqual(seen, ["http.request", "http.disconnect", "http.disconnect", "http.disconnect"])
        self.assertEqual([message.get("status") for message in sent], [413, None, None])

    async def test_a_failure_of_the_application_is_not_hidden(self) -> None:
        async def broken(*_args) -> None:
            raise RuntimeError("broken")

        with self.assertRaisesRegex(RuntimeError, "broken"):
            await self._call([], broken)


if __name__ == "__main__":
    unittest.main()
