# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import patch

import requests

from python.cli import abr_cli, token_store
from python.cli.exit_codes import GENERAL_ERROR, INVALID_STATE, UNAUTHORIZED

UNREADABLE = (
    "The sessions of repository broken cannot be listed: Directory does not exist '/data/repos/broken'!\n"
    "Failed to initialize backup manager!"
)


def _response(status_code: int, payload: dict) -> requests.Response:
    response = requests.Response()
    response.status_code = status_code
    response._content = json.dumps(payload).encode("utf-8")
    response.headers["Content-Type"] = "application/json"
    return response


def _report(name: str, dry_run: bool) -> dict:
    return {
        "repository_name": name,
        "dry_run": dry_run,
        "sessions_found": 2,
        "already_registered": 0,
        "registered": {"points": 2, "from_manifests": 2},
        "chains": 1,
        "manifests_read": 2,
        "classes": {"complete": 2},
    }


def _documents(text: str) -> list[dict]:
    decoder, found, index = json.JSONDecoder(), [], 0
    while text[index:].strip():
        while text[index].isspace():
            index += 1
        document, index = decoder.raw_decode(text, index)
        found.append(document)
    return found


class RebuildAllTests(unittest.TestCase):
    def setUp(self) -> None:
        config_dir = tempfile.TemporaryDirectory()
        self.addCleanup(config_dir.cleanup)
        env = patch.dict(os.environ, {token_store.CONFIG_DIR_ENV_VAR: config_dir.name})
        env.start()
        self.addCleanup(env.stop)
        self.repositories = [("r-broken", "broken"), ("r-copy", "copy"), ("r-initial", "Initial Repo")]
        self.answers: dict[str, tuple[int, dict]] = {
            "r-broken": (
                502,
                {"error": {"code": "repository_unreadable", "message": UNREADABLE, "details": {"repository_id": "r-broken"}}},
            )
        }
        self.posted: list[tuple[str, dict]] = []
        bridge = patch("python.cli.api.client.requests.Session.request", side_effect=self._serve)
        bridge.start()
        self.addCleanup(bridge.stop)

    def _serve(self, method, url, *, json=None, **_kwargs):
        if method == "GET" and url.endswith("/api/v1/repositories"):
            return _response(200, {"items": [{"id": rid, "name": name} for rid, name in self.repositories]})
        repository_id = url.split("/repositories/")[1].split("/")[0]
        if method == "GET":
            name = dict(self.repositories)[repository_id]
            return _response(200, {"items": [{"id": repository_id, "name": name}]})
        self.posted.append((repository_id, json))
        if repository_id in self.answers:
            return _response(*self.answers[repository_id])
        return _response(200, _report(dict(self.repositories)[repository_id], bool(json.get("dry_run"))))

    def run_cli(self, *argv: str) -> tuple[int, str, str]:
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            try:
                code = abr_cli.main(["--base-url", "http://example.test", *argv])
            except SystemExit as exit_:
                code = int(exit_.code or 0)
        return code, stdout.getvalue(), stderr.getvalue()

    def test_an_unreadable_repository_is_named_and_the_others_are_rebuilt(self) -> None:
        code, out, err = self.run_cli("repo", "rebuild", "--all")

        self.assertEqual(code, GENERAL_ERROR)
        self.assertEqual([rid for rid, _ in self.posted], ["r-broken", "r-copy", "r-initial"])
        self.assertIn("Repository copy: 2 session folder(s)", out)
        self.assertIn("Repository Initial Repo: 2 session folder(s)", out)
        self.assertIn("Error: Repository broken was not rebuilt: The sessions of repository broken cannot be listed", err)
        self.assertIn("Rebuilt 2 of 3 repositories; not rebuilt: broken", err)

    def test_a_dry_run_checks_the_repositories_after_the_unreadable_one(self) -> None:
        code, out, err = self.run_cli("repo", "rebuild", "--all", "--dry-run")

        self.assertEqual(code, GENERAL_ERROR)
        self.assertEqual([body["dry_run"] for _, body in self.posted], [True, True, True])
        self.assertIn("Would register 2 restore point(s)", out)
        self.assertIn("Error: Repository broken was not checked:", err)
        self.assertIn("Checked 2 of 3 repositories; not checked: broken", err)

    def test_json_gives_each_report_and_the_error_of_the_unreadable_repository(self) -> None:
        code, out, err = self.run_cli("--output", "json", "repo", "rebuild", "--all", "--dry-run")

        self.assertEqual(code, GENERAL_ERROR)
        self.assertEqual([report["repository_name"] for report in _documents(out)], ["copy", "Initial Repo"])
        error = _documents(err[err.index("{"):])[0]["error"]
        self.assertEqual(error["code"], "repository_unreadable")
        self.assertEqual(error["message"], UNREADABLE)
        self.assertEqual(error["details"], {"repository_id": "r-broken", "repository_name": "broken"})

    def test_a_repository_refused_with_409_gives_the_exit_it_gives_alone(self) -> None:
        self.answers = {
            "r-copy": (409, {"error": {"code": "repository_used_by_another_server", "message": "Another server writes into copy"}})
        }

        code, out, err = self.run_cli("repo", "rebuild", "--all")

        self.assertEqual(code, INVALID_STATE)
        self.assertEqual(len(self.posted), 3)
        self.assertIn("Repository Initial Repo:", out)
        self.assertIn("Error: Repository copy was not rebuilt: Another server writes into copy", err)
        self.assertIn("Rebuilt 2 of 3 repositories; not rebuilt: copy", err)

    def test_an_answer_without_an_error_envelope_gives_the_exit_and_text_it_gives_alone(self) -> None:
        self.answers = {"r-broken": (409, {"detail": "busy"})}

        code, out, err = self.run_cli("repo", "rebuild", "--all")

        self.assertEqual(code, INVALID_STATE)
        self.assertIn("Error: Repository broken was not rebuilt: Request failed: 409", err)
        self.assertIn("{'detail': 'busy'}", err)
        self.assertIn("Repository copy:", out)

    def test_the_first_failure_gives_the_exit_code(self) -> None:
        self.answers["r-copy"] = (409, {"error": {"code": "repository_used_by_another_server", "message": "busy"}})

        code, _out, err = self.run_cli("repo", "rebuild", "--all")

        self.assertEqual(code, GENERAL_ERROR)
        self.assertIn("not rebuilt: broken, copy", err)

    def test_an_expired_session_ends_the_run_at_once(self) -> None:
        self.answers = {"r-broken": (401, {"error": {"code": "unauthorized", "message": "Session expired"}})}

        code, _out, _err = self.run_cli("repo", "rebuild", "--all")

        self.assertEqual(code, UNAUTHORIZED)
        self.assertEqual([rid for rid, _ in self.posted], ["r-broken"])

    def test_every_repository_rebuilt_exits_0_without_a_summary(self) -> None:
        self.answers = {}

        code, out, err = self.run_cli("repo", "rebuild", "--all")

        self.assertEqual(code, 0, err)
        self.assertEqual(out.count("Registered 2 restore point(s)"), 3)
        self.assertNotIn("not rebuilt", err)

    def test_one_repository_by_id_still_ends_with_its_error(self) -> None:
        code, out, err = self.run_cli("--output", "json", "repo", "rebuild", "--id", "r-broken")

        self.assertEqual(code, GENERAL_ERROR)
        self.assertEqual(out, "")
        error = _documents(err[err.index("{"):])[0]["error"]
        self.assertEqual(error["details"], {"repository_id": "r-broken"})

    def incomplete(self, **found) -> None:
        report = {**_report("copy", False), **found}
        self.answers = {"r-copy": (200, report)}

    def test_an_unreadable_manifest_exits_4_in_both_forms(self) -> None:
        self.incomplete(classes={"complete": 0, "unreadable": 1})

        for output in ("table", "json"):
            for dry_run in ((), ("--dry-run",)):
                with self.subTest(output=output, dry_run=bool(dry_run)):
                    code, _out, err = self.run_cli("--output", output, "repo", "rebuild", "--id", "r-copy", *dry_run)
                    self.assertEqual(code, INVALID_STATE, err)

    def test_a_session_without_a_parent_exits_4_in_both_forms(self) -> None:
        self.incomplete(broken_links=[{"session_id": "s-2", "reason": "no parent"}])

        for output in ("table", "json"):
            with self.subTest(output=output):
                code, _out, err = self.run_cli("--output", output, "repo", "rebuild", "--id", "r-copy")
                self.assertEqual(code, INVALID_STATE, err)

    def test_json_of_every_repository_with_an_unreadable_manifest_gives_each_report_and_exits_4(self) -> None:
        self.incomplete(classes={"complete": 0, "unreadable": 1})

        code, out, _err = self.run_cli("--output", "json", "repo", "rebuild", "--all")

        self.assertEqual(code, INVALID_STATE)
        self.assertEqual([report["repository_name"] for report in _documents(out)], ["broken", "copy", "Initial Repo"])

    def test_json_of_a_complete_rebuild_exits_0(self) -> None:
        self.answers = {}

        code, out, err = self.run_cli("--output", "json", "repo", "rebuild", "--id", "r-copy")

        self.assertEqual(code, 0, err)
        self.assertEqual(_documents(out)[0]["classes"], {"complete": 2})

    def test_a_repository_that_fails_gives_its_exit_over_an_unreadable_manifest_of_another(self) -> None:
        self.answers["r-copy"] = (200, {**_report("copy", False), "classes": {"complete": 0, "unreadable": 1}})

        code, _out, _err = self.run_cli("--output", "json", "repo", "rebuild", "--all")

        self.assertEqual(code, GENERAL_ERROR)


if __name__ == "__main__":
    unittest.main()
