# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import unittest
from unittest.mock import patch

from python.srv.core import task_pool
from python.srv.core.mongo_db_wrapper import JOBS, REPOSITORIES, TASKS
from python.srv.core.repository_failure import describe_repository_failure
from python.srv.services.engine import job_records, session_records
from python.srv.services.engine import session_records as engine_session_records

REPO = {"id": "repo-1", "name": "nightly-repo", "type": "local", "path": "/data/repos/nightly-repo"}
MANIFEST = "/data/repos/nightly-repo/job-1/vm-1/run-1/.manifest.json.tmp"
PARAMETERS = {"repository_id": "repo-1", "repository_name": "nightly-repo"}


class RepositoryFailureWordingTests(unittest.TestCase):
    def setUp(self) -> None:
        patcher = patch.dict(REPOSITORIES, {"repo-1": dict(REPO)}, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_a_missing_folder_names_the_repository_and_what_to_do(self) -> None:
        raw = f"[Errno 2] No such file or directory: '{MANIFEST}'"

        text, detail = describe_repository_failure(raw, PARAMETERS)

        self.assertIn("The folder of repository 'nightly-repo' (/data/repos/nightly-repo) is missing", text)
        self.assertIn("abr repo verify --name nightly-repo", text)
        self.assertNotIn("Errno", text)
        self.assertEqual(detail, raw)

    def test_each_errno_gets_its_own_words(self) -> None:
        cases = {
            13: "permission denied",
            1: "permission denied",
            28: "is full",
            122: "is full",
            30: "read-only",
            5: "I/O error",
            36: "could not be written: File name too long",
        }
        for code, words in cases.items():
            with self.subTest(code=code):
                reason = "File name too long" if code == 36 else "Something"
                text, _detail = describe_repository_failure(f"[Errno {code}] {reason}: '{MANIFEST}'", PARAMETERS)
                self.assertIn(words, text)

    def test_the_repository_is_found_by_path_when_the_run_named_another(self) -> None:
        with patch.dict(REPOSITORIES, {"repo-2": {"id": "repo-2", "name": "other", "path": "/data/repos/other"}}):
            text, _detail = describe_repository_failure(f"[Errno 2] No such file or directory: '{MANIFEST}'", {"repository_id": "repo-2"})

        self.assertIn("'nightly-repo'", text)

    def test_other_failures_are_left_alone(self) -> None:
        for message in (
            "[Errno 2] No such file or directory: '/etc/other/file'",
            "VM et-test not found",
            "[Errno 2] No such file or directory",
            "",
        ):
            with self.subTest(message=message):
                self.assertIsNone(describe_repository_failure(message, PARAMETERS))

    def test_a_sibling_folder_with_the_same_prefix_is_not_the_repository(self) -> None:
        self.assertIsNone(
            describe_repository_failure("[Errno 2] No such file or directory: '/data/repos/nightly-repo-2/x'", PARAMETERS)
        )


class UnfinishedRunFactsTests(unittest.TestCase):
    def setUp(self) -> None:
        patcher = patch.dict(REPOSITORIES, {"repo-1": dict(REPO)}, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_a_failed_run_keeps_the_bytes_it_reported_and_gets_the_words(self) -> None:
        result = {"message": f"[Errno 2] No such file or directory: '{MANIFEST}'"}
        previous = {"processed_bytes": 10737418240, "transferred_bytes": 636093878, "progress": 85}

        task_pool._keep_unfinished_run_facts(result, previous, {"parameters": PARAMETERS})

        self.assertEqual((result["processed_bytes"], result["transferred_bytes"]), (10737418240, 636093878))
        self.assertTrue(result["message"].startswith("The folder of repository 'nightly-repo'"))
        self.assertIn("[Errno 2]", result["detail"])

    def test_bytes_the_outcome_reports_itself_win(self) -> None:
        result = {"message": "stopped", "processed_bytes": 5, "transferred_bytes": 3}

        task_pool._keep_unfinished_run_facts(result, {"processed_bytes": 9, "transferred_bytes": 9}, {"parameters": {}})

        self.assertEqual((result["processed_bytes"], result["transferred_bytes"]), (5, 3))
        self.assertNotIn("detail", result)

    def test_a_run_that_reported_nothing_stays_without_bytes(self) -> None:
        result = {"message": "VM et-test not found"}

        task_pool._keep_unfinished_run_facts(result, {"progress": 5}, {"parameters": PARAMETERS})

        self.assertEqual(result, {"message": "VM et-test not found"})


def _task(**extra) -> dict:
    task = {
        "id": "run-1",
        "job_id": "job-1",
        "task_type": "backup",
        "status": "failed",
        "created_at": "2026-12-01T20:09:02+00:00",
        "parameters": dict(PARAMETERS),
        "result": {"message": "The folder of repository 'nightly-repo' is missing", "detail": "[Errno 2] ..."},
        "logs": [{"message": "Job nightly: ActiveFull (FirstRun) of vm-a from inventory vc to repository nightly-repo"}],
    }
    task.update(extra)
    return task


class DeletedJobSessionTests(unittest.TestCase):
    def setUp(self) -> None:
        for mapping, content in ((REPOSITORIES, {"repo-1": dict(REPO)}), (JOBS, {}), (TASKS, {})):
            patcher = patch.dict(mapping, content, clear=True)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_a_run_of_a_deleted_job_keeps_the_stored_name(self) -> None:
        dto = engine_session_records.session_to_dto(_task(parameters={**PARAMETERS, "job_name": "nightly-renamed"}))

        self.assertEqual(dto["job"], {"id": "job-1", "name": "nightly-renamed", "deleted": True})

    def test_an_older_run_takes_the_name_from_its_log(self) -> None:
        dto = engine_session_records.session_to_dto(_task())

        self.assertEqual(dto["job"]["name"], "nightly")
        self.assertTrue(dto["job"]["deleted"])

    def test_a_run_whose_name_cannot_be_found_still_says_its_job_is_gone(self) -> None:
        dto = engine_session_records.session_to_dto(_task(logs=[]))

        self.assertEqual(dto["job"], {"id": "job-1", "name": None, "deleted": True})

    def test_a_live_job_is_shown_as_before(self) -> None:
        JOBS["job-1"] = {"id": "job-1", "name": "nightly", "job_type": "backup"}
        with patch.object(job_records, "resolve_job", return_value={"id": "job-1", "name": "nightly"}):
            dto = engine_session_records.session_to_dto(_task())

        self.assertEqual(dto["job"], {"id": "job-1", "name": "nightly"})

    def test_a_run_without_a_job_has_none(self) -> None:
        dto = engine_session_records.session_to_dto(_task(job_id=None, task_type="restore"))

        self.assertIsNone(dto["job"])

    def test_the_error_carries_its_technical_detail_and_the_repository_is_linked(self) -> None:
        dto = engine_session_records.session_to_dto(_task())

        self.assertEqual(dto["errors"], [{"message": "The folder of repository 'nightly-repo' is missing", "detail": "[Errno 2] ..."}])
        self.assertEqual(dto["repository"], {"id": "repo-1", "name": "nightly-repo", "exists": True})

    def test_a_removed_repository_is_named_from_the_run(self) -> None:
        REPOSITORIES.clear()

        dto = engine_session_records.session_to_dto(_task())

        self.assertEqual(dto["repository"], {"id": "repo-1", "name": "nightly-repo", "exists": False})

    def test_a_job_name_filter_keeps_out_the_runs_of_a_deleted_job_of_that_name(self) -> None:
        TASKS["run-1"] = _task(parameters={**PARAMETERS, "job_name": "nightly"})

        self.assertEqual(engine_session_records.list_sessions(job_name="nightly"), [])

    def test_deleting_a_job_keeps_its_name_on_its_runs(self) -> None:
        TASKS["run-1"] = _task(logs=[])
        TASKS["run-2"] = _task(id="run-2", logs=[], parameters={**PARAMETERS, "job_name": "nightly"})
        TASKS["other"] = _task(id="other", job_id="job-9", logs=[])
        with patch.object(session_records, "persist_task", side_effect=lambda task: TASKS.__setitem__(task["id"], task)) as persisted:
            engine_session_records._keep_job_name_on_sessions({"id": "job-1", "name": "nightly"})

        self.assertEqual(TASKS["run-1"]["parameters"]["job_name"], "nightly")
        self.assertNotIn("job_name", TASKS["other"]["parameters"])
        self.assertEqual([call.args[0]["id"] for call in persisted.call_args_list], ["run-1"])


if __name__ == "__main__":
    unittest.main()
