# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from python.srv.api.schemas import ApiErrorDTO, RepositoryDTO, RepositoryErrorDTO
from python.srv.backup_server import app
from python.srv.core.mongo_db_wrapper import REPOSITORIES
from python.srv.services import rbac
from python.srv.services.api_errors import api_error
from python.tests.srv.rbac.rbac_case import RbacApiCase

DOCUMENTED = (
    ("/api/v1/repositories", "post", "RepositoryErrorDTO"),
    ("/api/v1/repositories/{repository_id}", "patch", "RepositoryErrorDTO"),
    ("/api/v1/repositories/test-smb", "post", "ApiErrorDTO"),
)
CHECKED = DOCUMENTED[:2]


class RefusalListTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.spec = app.openapi()

    def test_create_edit_and_test_smb_list_both_smb_refusals_with_the_error_body(self) -> None:
        for path, method, schema in DOCUMENTED:
            with self.subTest(f"{method} {path}"):
                refused = self.spec["paths"][path][method]["responses"]["422"]
                body = refused["content"]["application/json"]

                self.assertEqual(body["schema"], {"$ref": f"#/components/schemas/{schema}"})
                for code in ("share_mount_failed", "invalid_repository", "validation_error"):
                    self.assertIn(code, refused["description"])
                    self.assertEqual(body["examples"][code]["value"]["error"]["code"], code)

    def test_the_mount_errors_a_client_meets_are_named(self) -> None:
        description = self.spec["paths"]["/api/v1/repositories/test-smb"]["post"]["responses"]["422"]["description"]

        for number in ("13", "2", "113", "111"):
            self.assertIn(f" {number} ", description)

    def test_every_example_is_a_body_the_server_sends(self) -> None:
        examples = self.spec["paths"]["/api/v1/repositories"]["post"]["responses"]["422"]["content"]["application/json"]["examples"]

        for name, example in examples.items():
            with self.subTest(name):
                ApiErrorDTO.model_validate(example["value"])
                RepositoryErrorDTO.model_validate(example["value"])
        ApiErrorDTO.model_validate(api_error(422, "share_mount_failed", "mount error 13", repository="r").to_payload())

    def test_create_and_edit_name_the_failed_check_and_describe_its_checks(self) -> None:
        for path, method, _schema in CHECKED:
            with self.subTest(f"{method} {path}"):
                refused = self.spec["paths"][path][method]["responses"]["422"]
                example = refused["content"]["application/json"]["examples"]["repository_validation_failed"]["value"]["error"]

                self.assertIn("repository_validation_failed", refused["description"])
                self.assertIn("error.details.checks", refused["description"])
                self.assertEqual(example["code"], "repository_validation_failed")
                self.assertEqual(example["details"]["checks"][-1]["status"], "failed")
                self.assertEqual(example["message"], example["details"]["checks"][-1]["message"])

    def test_the_checks_have_a_documented_shape(self) -> None:
        schemas = self.spec["components"]["schemas"]
        body = schemas["RepositoryErrorBodyDTO"]["properties"]["details"]
        checks = schemas["RepositoryErrorDetailsDTO"]["properties"]["checks"]
        check = schemas["VerifyCheckDTO"]["properties"]

        self.assertIn({"$ref": "#/components/schemas/RepositoryErrorDetailsDTO"}, body["anyOf"])
        self.assertIn({"items": {"$ref": "#/components/schemas/VerifyCheckDTO"}, "type": "array"}, checks["anyOf"])
        for field in ("name", "status", "message", "share", "path", "found"):
            self.assertIn("description", check[field], field)
        for name in ("share_mount", "share_account", "session_lock"):
            self.assertIn(name, check["name"]["description"])
        for status in ("ok", "warning", "failed", "skipped"):
            self.assertIn(status, check["status"]["description"])

    def test_test_smb_says_a_failed_check_is_answered_with_status_error(self) -> None:
        responses = self.spec["paths"]["/api/v1/repositories/test-smb"]["post"]["responses"]

        self.assertEqual(responses["200"]["content"]["application/json"]["schema"], {"$ref": "#/components/schemas/S3TestResult"})
        self.assertIn("error when the share or the folder failed a check", responses["200"]["description"])
        self.assertNotIn("repository_validation_failed:", responses["422"]["description"])

    def test_other_routes_keep_their_responses(self) -> None:
        responses = self.spec["paths"]["/api/v1/repositories/test-s3"]["post"]["responses"]

        self.assertEqual(responses["422"]["content"]["application/json"]["schema"], {"$ref": "#/components/schemas/HTTPValidationError"})



class FailedCheckAnswerTests(RbacApiCase):
    def setUp(self) -> None:
        super().setUp()
        REPOSITORIES.clear()
        self.addCleanup(REPOSITORIES.clear)
        folder = tempfile.TemporaryDirectory(prefix="abr-failed-check-")
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.documented = app.openapi()["paths"]

    def test_a_repository_that_fails_its_check_is_refused_with_the_documented_body(self) -> None:
        locked = self.folder / "read-only"
        locked.mkdir(mode=0o500)
        self.addCleanup(locked.chmod, 0o700)
        body = {"name": "R", "type": "local", "path": str(locked), "shared": False}

        response = self.client.post("/api/v1/repositories", json=body, headers=self.headers(rbac.ADMINISTRATOR))

        self.assertEqual(response.status_code, 422, response.text)
        error = RepositoryErrorDTO.model_validate(response.json()).error
        self.assertEqual(error.code, "repository_validation_failed")
        self.assertIn(("writable", "failed"), [(check.name, check.status) for check in error.details.checks])
        self.assertIn(error.code, self.documented["/api/v1/repositories"]["post"]["responses"]["422"]["description"])

    def test_test_smb_answers_a_folder_that_is_not_the_share_with_status_error_and_its_checks(self) -> None:
        body = {"name": "R", "type": "smb", "path": str(self.folder), "address": "\\\\files01\\backups", "username": "u", "password": "p"}

        response = self.client.post("/api/v1/repositories/test-smb", json=body, headers=self.headers(rbac.ADMINISTRATOR))

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["status"], "error")
        share_mount = response.json()["checks"][-1]
        self.assertEqual((share_mount["name"], share_mount["status"]), ("share_mount", "failed"))
        self.assertEqual((share_mount["share"], share_mount["path"]), ("\\\\files01\\backups", str(self.folder)))
        self.assertIn("is not the share", response.json()["message"])


PROTECTION = ("/api/v1/repositories/{repository_id}/share/protection", "put")
PROTECTION_REFUSALS = {
    "404": ("repository_not_found",),
    "409": (
        "repository_not_shared",
        "repository_share_busy",
        "repository_share_not_protected",
        "repository_share_check_failed",
        "smbclient_missing",
        "repository_share_refused",
    ),
    "422": ("validation_error",),
}


class ShareProtectionRefusalTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        path, method = PROTECTION
        cls.responses = app.openapi()["paths"][path][method]["responses"]

    def test_the_call_lists_404_409_and_422_with_the_error_body_the_server_sends(self) -> None:
        self.assertEqual(sorted(self.responses), ["200", "404", "409", "422"])
        for status in PROTECTION_REFUSALS:
            with self.subTest(status):
                body = self.responses[status]["content"]["application/json"]
                self.assertEqual(body["schema"], {"$ref": "#/components/schemas/ApiErrorDTO"})

    def test_each_code_is_named_in_the_description_of_its_status(self) -> None:
        for status, codes in PROTECTION_REFUSALS.items():
            for code in codes:
                with self.subTest(status=status, code=code):
                    self.assertIn(code, self.responses[status]["description"])

    def test_which_refusals_answer_both_directions_and_which_only_true(self) -> None:
        description = self.responses["409"]["description"]

        for code in ("repository_not_shared", "repository_share_busy"):
            self.assertIn(f"{code}: ", description)
            self.assertIn("for true and false alike", description.split(f"{code}: ", 1)[1].split(". ", 1)[0])
        for code in ("repository_share_not_protected", "repository_share_check_failed", "smbclient_missing"):
            self.assertTrue(description.split(f"{code}: ", 1)[1].startswith("true only"))
        self.assertIn("error.details.sessions", description)

    def test_every_example_is_a_body_the_server_sends_under_its_own_code(self) -> None:
        for status, codes in PROTECTION_REFUSALS.items():
            examples = self.responses[status]["content"]["application/json"]["examples"]
            for name, example in examples.items():
                with self.subTest(status=status, example=name):
                    ApiErrorDTO.model_validate(example["value"])
                    self.assertEqual(example["value"]["error"]["code"], name)
                    self.assertIn(name, codes)
        busy = self.responses["409"]["content"]["application/json"]["examples"]["repository_share_busy"]["value"]
        self.assertEqual(list(busy["error"]["details"]), ["sessions"])


class ManagedMountFieldTests(unittest.TestCase):
    def test_managed_mount_is_a_documented_field_of_the_repository_metadata(self) -> None:
        schemas = app.openapi()["components"]["schemas"]
        metadata = schemas["RepositoryDTO"]["properties"]["metadata"]
        field = schemas["RepositoryMetadataDTO"]["properties"]["managed_mount"]

        self.assertIn({"$ref": "#/components/schemas/RepositoryMetadataDTO"}, metadata["anyOf"])
        self.assertEqual(field["type"], "boolean")
        self.assertIn("/run/altastor-backup-mounts/<repository id>", field["description"])

    def test_the_answer_keeps_every_metadata_key_and_adds_none(self) -> None:
        stored = {"server": "files01", "share": "backups", "username": "svc", "password": "********", "managed_mount": True, "last_scan_at": None}
        repository = {
            "id": "r1", "name": "R", "type": "smb", "status": "available", "created_at": "t", "updated_at": "t",
            "storage": {"available": True}, "metadata": stored,
        }

        dumped = RepositoryDTO.model_validate(repository).model_dump(exclude_unset=True)

        self.assertEqual(dumped["metadata"], stored)
        s3 = {**repository, "metadata": {"s3": {"bucket": "b"}, "last_scan_at": None}}
        self.assertEqual(RepositoryDTO.model_validate(s3).model_dump(exclude_unset=True)["metadata"], s3["metadata"])


if __name__ == "__main__":
    unittest.main()
