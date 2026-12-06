# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import unittest

from python.srv.api.schemas import ApiErrorDTO, RepositoryDTO
from python.srv.backup_server import app
from python.srv.services.api_errors import api_error

DOCUMENTED = (
    ("/api/v1/repositories", "post"),
    ("/api/v1/repositories/{repository_id}", "patch"),
    ("/api/v1/repositories/test-smb", "post"),
)


class RefusalListTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.spec = app.openapi()

    def test_create_edit_and_test_smb_list_both_smb_refusals_with_the_error_body(self) -> None:
        for path, method in DOCUMENTED:
            with self.subTest(f"{method} {path}"):
                refused = self.spec["paths"][path][method]["responses"]["422"]
                body = refused["content"]["application/json"]

                self.assertEqual(body["schema"], {"$ref": "#/components/schemas/ApiErrorDTO"})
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
        ApiErrorDTO.model_validate(api_error(422, "share_mount_failed", "mount error 13", repository="r").to_payload())

    def test_other_routes_keep_their_responses(self) -> None:
        responses = self.spec["paths"]["/api/v1/repositories/test-s3"]["post"]["responses"]

        self.assertEqual(responses["422"]["content"]["application/json"]["schema"], {"$ref": "#/components/schemas/HTTPValidationError"})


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
