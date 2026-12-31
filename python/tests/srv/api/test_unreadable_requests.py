# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import bson
from fastapi import FastAPI
from fastapi.testclient import TestClient

from python.srv import backup_server
from python.srv.core.mongo_db_wrapper import AUDIT_RECORDS
from python.srv.services import audit_service, auth_service, rbac, two_factor
from python.tests.srv.rbac.rbac_case import RbacApiCase

JSON = {"Content-Type": "application/json"}
SURROGATE = "\\ud800"
LATIN_1 = "\\udcf6"
LOGIN = "/api/v1/auth/login"


class WithoutASessionTests(RbacApiCase):
    def setUp(self) -> None:
        super().setUp()
        self.quiet = TestClient(backup_server.app, raise_server_exceptions=False)

    def post(self, path: str, body: str, **headers: str):
        return self.quiet.post(path, content=body.encode("ascii"), headers={**JSON, **headers})

    def test_json_nested_too_deep_is_refused_without_a_traceback(self) -> None:
        for path in (LOGIN, "/api/v1/repositories"):
            with self.subTest(path), self.assertNoLogs(backup_server.logger, level="ERROR"):
                self.assertEqual(self.post(path, "[" * 30_000).status_code, 400)

    def test_a_password_that_is_not_unicode_is_a_wrong_password_and_counts(self) -> None:
        answers = [self.post(LOGIN, f'{{"name": "nobody", "password": "{SURROGATE}"}}').status_code for _ in range(7)]

        self.assertEqual(answers, [401] * 5 + [429] * 2)

    def test_it_is_wrong_for_a_user_too_whatever_their_password_is_stored_as(self) -> None:
        self.assertEqual(self.post(LOGIN, f'{{"name": "audrey", "password": "{SURROGATE}"}}').status_code, 401)
        user = next(user for user in auth_service.USERS.values() if user["name"] == "audrey")
        user["passwd"] = auth_service._legacy_hash("audrey", "RolePassw0rd!")

        self.assertEqual(self.post(LOGIN, f'{{"name": "audrey", "password": "{SURROGATE}"}}').status_code, 401)
        self.login("audrey", "RolePassw0rd!")

    def test_a_recovery_code_that_is_not_unicode_is_a_wrong_code(self) -> None:
        self.assertNotEqual(two_factor.recovery_digest("user-1", "\ud800"), two_factor.recovery_digest("user-1", "\ud801"))
        user = next(user for user in auth_service.USERS.values() if user["name"] == "audrey")
        user.update(totp_enabled=True, totp_secret="JBSWY3DPEHPK3PXP", recovery_codes=[])

        answers = [
            self.post(LOGIN, f'{{"name": "audrey", "password": "RolePassw0rd!", "recovery_code": "{SURROGATE}"}}').status_code for _ in range(7)
        ]

        self.assertEqual(set(answers[:5]), {401})
        self.assertEqual(answers[-1], 429)

    def test_a_long_version_header_is_not_logged(self) -> None:
        with self.assertNoLogs(backup_server.logger, level="WARNING"):
            self.assertEqual(self.client.get("/health", headers={"X-ABR-API-Version": "1." + "9" * 4000}).status_code, 200)

    def test_the_name_of_a_refused_sign_in_is_one_short_line_in_the_audit_log(self) -> None:
        for sent, shown in (
            (f"x{SURROGATE}", "x?"),
            ("x\\nresult=allowed", "x\\nresult=allowed"),
            ("y" * 5000, "y" * 256 + "… (5000 characters)"),
            ("Zoë Smith".encode("unicode_escape").decode().replace("\\x", "\\u00"), "Zoë Smith"),
        ):
            with self.subTest(shown[:20]):
                AUDIT_RECORDS.clear()
                self.assertEqual(self.post(LOGIN, f'{{"name": "{sent}", "password": "wrong"}}').status_code, 401)
                self.assertEqual([record["user"] for record in AUDIT_RECORDS], [shown])


class WithASessionTests(RbacApiCase):
    def test_text_that_is_not_unicode_is_refused_with_the_reason(self) -> None:
        user_id = self.user_id("audrey")
        requests = (
            ("POST", "/api/v1/repositories", f'{{"name": "K{LATIN_1}ln", "type": "local", "path": "/mnt/none"}}'),
            ("POST", "/api/v1/jobs", f'{{"name": "n", "description": "K{LATIN_1}ln"}}'),
            ("PATCH", f"/api/v1/users/{user_id}", f'{{"fullName": "K{LATIN_1}ln"}}'),
            ("PATCH", f"/api/v1/users/{user_id}", f'{{"{LATIN_1}": 1}}'),
        )
        for method, path, body in requests:
            with self.subTest(f"{method} {path}"):
                response = self.client.request(method, path, content=body.encode(), headers=self.headers(rbac.ADMINISTRATOR, **JSON))
                self.assertEqual((response.status_code, response.json()["error"]["code"]), (422, "invalid_text"))
                self.assertIn("must be UTF-8", response.json()["error"]["message"])

    def test_raw_bytes_of_a_surrogate_are_refused_as_well(self) -> None:
        body = b'{"fullName": "\xed\xa0\x80"}'
        response = self.client.patch(f"/api/v1/users/{self.user_id('audrey')}", content=body, headers=self.headers(rbac.ADMINISTRATOR, **JSON))

        self.assertEqual((response.status_code, response.json()["error"]["code"]), (422, "invalid_text"))

    def test_every_other_script_goes_through(self) -> None:
        path = f"/api/v1/users/{self.user_id('audrey')}"
        for name in ("Zoë Köln", "Олена Ткач", "한글 이름", "Ann 😀", "\\ud800 as text"):
            for body in (json.dumps({"fullName": name}).encode(), json.dumps({"fullName": name}, ensure_ascii=False).encode()):
                with self.subTest(name=name, body=body):
                    response = self.client.patch(path, content=body, headers=self.headers(rbac.ADMINISTRATOR, **JSON))
                    self.assertEqual((response.status_code, response.json()["fullName"]), (200, name))

    def test_the_audit_log_has_a_refused_request_in_readable_text(self) -> None:
        body = f'{{"name": "K{LATIN_1}ln", "type": "local", "path": "/mnt/none"}}'.encode()
        self.client.post("/api/v1/repositories", content=body, headers=self.headers(rbac.ADMINISTRATOR, **JSON))

        [record] = AUDIT_RECORDS
        self.assertEqual((record["result"], record["error"]["code"], record["target"]["name"]), ("failed", "invalid_text", "K?ln"))
        json.dumps(record, ensure_ascii=False).encode("utf-8")

    def test_who_may_not_do_it_is_told_that_first(self) -> None:
        body = f'{{"fullName": "{SURROGATE}"}}'.encode()
        response = self.client.patch(f"/api/v1/users/{self.user_id('olga')}", content=body, headers=self.headers(rbac.AUDITOR, **JSON))
        self.assertEqual(response.status_code, 403)

        self.assertEqual(self.client.patch("/api/v1/users/x", content=body, headers=JSON).status_code, 401)

    def test_text_in_utf_16_is_checked_as_well(self) -> None:
        path = f"/api/v1/users/{self.user_id('audrey')}"
        for name, status in (("Zoë 😀", 200), ("K\ud800", 422)):
            body = json.dumps({"fullName": name}, ensure_ascii=False).encode("utf-16-le", "surrogatepass")
            with self.subTest(status):
                response = self.client.patch(path, content=body, headers=self.headers(rbac.ADMINISTRATOR, **JSON))
                self.assertEqual(response.status_code, status)

    def test_an_emoji_in_json_escapes_needs_no_second_look(self) -> None:
        for text, looked_at in (("\U0001f600", False), ("\U0001f600\U0001f600x", False), ("\ud83d", True), ("\ude00", True), ("\ud83dx\ude00", True), ("\\\ude00", True)):
            with self.subTest(ascii(text)):
                self.assertEqual(audit_service.may_hold_surrogates(json.dumps({"name": text}).encode()), looked_at)

    def test_a_client_that_leaves_early_changes_nothing_and_logs_nothing(self) -> None:
        for method, path in (("GET", "/api/v1/sessions"), ("POST", "/api/v1/auth/logout")):
            with self.subTest(path), self.assertNoLogs(backup_server.logger, level="ERROR"):
                self.assertEqual(asyncio.run(self._leave(method, path)), 200)
        self.assertEqual(self.client.get("/api/v1/sessions", headers=self.headers(rbac.ADMINISTRATOR)).status_code, 401)

    async def _leave(self, method: str, path: str) -> int:
        sent: list[dict] = []

        async def receive() -> dict:
            return {"type": "http.disconnect"}

        async def send(message: dict) -> None:
            sent.append(message)

        headers = [(b"authorization", self.headers(rbac.ADMINISTRATOR)["Authorization"].encode()), (b"host", b"testserver")]
        scope = {
            "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": method, "scheme": "https", "path": path,
            "raw_path": path.encode(), "query_string": b"", "headers": headers, "client": ("192.0.2.7", 1), "server": ("testserver", 443), "state": {},
        }
        await backup_server.app(scope, receive, send)
        return next(message["status"] for message in sent if message["type"] == "http.response.start")

    def test_an_action_is_recorded_whatever_else_its_request_held(self) -> None:
        path = f"/api/v1/users/{self.user_id('audrey')}"
        stored: list[dict] = []

        def insert(record: dict) -> None:
            bson.encode(record)
            stored.append(record)

        with patch.object(audit_service, "append_audit_record", side_effect=insert):
            for body in ('{"fullName": "A", "n": 99999999999999999999999}', '{"fullName": "B", "x\\u0000y": 1}'):
                with self.subTest(body):
                    self.assertEqual(self.client.patch(path, content=body.encode(), headers=self.headers(rbac.ADMINISTRATOR, **JSON)).status_code, 200)
                    self.assertEqual((stored[-1]["function_id"], stored[-1]["result"]), ("user.edit", "allowed"))
                    self.assertTrue(stored[-1]["details"]["parameters_not_kept"])
        self.assertEqual(len(stored), 2)

    def test_a_password_that_is_not_unicode_is_not_set(self) -> None:
        self.assertEqual(auth_service.password_problem("bob", "Passw0rd\ud800"), "Password must be valid Unicode text.")

    def test_positions_and_times_no_database_takes_are_refused(self) -> None:
        for query in (
            "audit?offset=999999999999999999999999999999",
            "audit?since=0001-01-01T00:00:00%2B14:00",
            "sessions?offset=999999999999999999999999999999",
            "sessions?page=999999999999999999999999999999",
            "sessions?since=0001-01-01T00:00:00%2B14:00",
        ):
            with self.subTest(query):
                response = self.client.get(f"/api/v1/{query}", headers=self.headers(rbac.ADMINISTRATOR))
                self.assertEqual(response.status_code, 422)
        self.assertEqual(self.client.get("/api/v1/sessions?page=2147483647&per_page=500", headers=self.headers(rbac.ADMINISTRATOR)).status_code, 200)

    def test_the_session_list_names_a_start_that_is_no_time_as_the_audit_log_does(self) -> None:
        for value in ("yesterday", "31.12.2026", "2026-13-01"):
            answers = []
            for area in ("sessions", "audit"):
                response = self.client.get(f"/api/v1/{area}", params={"since": value}, headers=self.headers(rbac.ADMINISTRATOR))
                answers.append((response.status_code, response.json()["error"]["code"], response.json()["error"]["message"]))
            with self.subTest(value):
                self.assertEqual(answers[0], (422, "invalid_argument", f"since must be an ISO 8601 timestamp, got {value!r}."))
                self.assertEqual(answers[0], answers[1])

    def test_every_form_of_a_time_still_works(self) -> None:
        for value in ("2026-12-31", "2026-12-30T02:00:00", "2026-12-30T02:00:00Z", "2026-12-30T02:00:00+02:00", ""):
            with self.subTest(value):
                response = self.client.get("/api/v1/sessions", params={"since": value}, headers=self.headers(rbac.ADMINISTRATOR))
                self.assertEqual(response.status_code, 200)


class WebFileTests(unittest.TestCase):
    def setUp(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        (root / "assets").mkdir()
        (root / "index.html").write_text("console", encoding="utf-8")
        (root / "assets" / "app.js").write_text("js", encoding="utf-8")
        app = FastAPI()
        backup_server.configure_web_ui(app, root)
        self.client = TestClient(app)
        self.assets = backup_server.WebAssets(directory=str(root / "assets"))

    def test_a_name_no_file_can_have_is_a_file_that_is_not_there(self) -> None:
        for path in ("/assets/%00", "/%00", "/" + "a" * 300, "/assets/" + "a" * 300, "/" + "a/" * 3000):
            with self.subTest(path[:20]):
                self.assertEqual(self.client.get(path).status_code, 404)
                self.assertEqual(self.client.get(path, headers={"Accept": "text/html"}).status_code, 200)

    def test_the_folder_of_the_assets_answers_the_same_by_itself(self) -> None:
        for name in ("\0", "a" * 300):
            self.assertEqual(self.assets.lookup_path(name), ("", None))
        self.assertIsNotNone(self.assets.lookup_path("app.js")[1])

    def test_real_files_are_served_as_before(self) -> None:
        self.assertEqual(self.client.get("/assets/app.js").text, "js")
        self.assertEqual(self.client.get("/").text, "console")


if __name__ == "__main__":
    unittest.main()
