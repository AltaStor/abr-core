# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import unittest
from datetime import datetime, timezone
from unittest.mock import patch

from python.srv.core import s3_diagnosis
from python.srv.core.s3_diagnosis import (
    BUCKET_ACCESS,
    BUCKET_EXISTS,
    CONNECTIVITY,
    CREDENTIALS,
    DELETE_PERMISSION,
    ENDPOINT_TLS,
    READ_PERMISSION,
    REGION,
    S3Failure,
    S3Reply,
    describe_delete_failure,
    describe_probe_failure,
    describe_s3_failure,
    signed_list_request,
    tool_detail,
    without_create_hint,
)
from python.srv.core.storage_tool import ProbeStepError, StorageToolError

CONFIG = {
    "bucket": "backups",
    "region": "us-east-1",
    "endpoint_url": "http://s3.example:3900",
    "access_key": "PLACEHOLDERKEY",
    "secret_key": "placeholder-secret",
    "path_style": True,
    "verify_tls": True,
}
NO_BODY = (
    "S3 bucket 'backups' is not accessible at endpoint http://s3.example:3900: No response body.. Create the bucket "
    "or enable bucket auto-creation.\nFailed to initialize backup manager!\n"
    "Error: failed to initialize 's3' backup storage at 'backups'"
)


def _from_tool(text: str, config: dict | None = None) -> S3Failure:
    return describe_s3_failure(config or CONFIG, text, ask_server=False)


class ToolTextTests(unittest.TestCase):
    def test_the_tool_framing_is_dropped(self) -> None:
        text = (
            "Failed to create S3 bucket 'backups' at endpoint http://s3.example:3900: Unable to parse ExceptionName: "
            "AuthorizationHeaderMalformed Message: Authorization header malformed\nFailed to initialize backup manager!"
        )

        self.assertEqual(tool_detail(text), "AuthorizationHeaderMalformed Authorization header malformed")

    def test_a_garage_region_names_the_expected_one(self) -> None:
        failure = _from_tool(
            "Failed to create S3 bucket 'backups' at endpoint http://s3.example:3900: Unable to parse ExceptionName: "
            "AuthorizationHeaderMalformed Message: Authorization header malformed, unexpected scope: "
            "'20261201/us-east-1/s3/aws4_request', expected: '20261201/garage/s3/aws4_request'"
        )

        self.assertEqual(failure.check, REGION)
        self.assertIn("refused the region 'us-east-1': it expects 'garage'", failure.message)
        self.assertNotIn("create", failure.message.lower())

    def test_an_aws_style_region_message_names_the_expected_one(self) -> None:
        failure = _from_tool(
            "AuthorizationHeaderMalformed Message: The authorization header is malformed; the region 'us-east-1' is "
            "wrong; expecting 'garage'"
        )

        self.assertEqual((failure.check, "'garage'" in failure.message), (REGION, True))

    def test_unknown_access_keys_from_each_backend(self) -> None:
        for text in (
            "The Access Key Id you provided does not exist in our records.",
            "Forbidden: No such key: PLACEHOLDERKEY",
            "InvalidAccessKeyId",
        ):
            with self.subTest(text=text):
                failure = _from_tool(text)
                self.assertEqual(failure.check, CREDENTIALS)
                self.assertIn("does not know the access key 'PLACEHOLDERKEY'", failure.message)

    def test_wrong_secret_keys_from_each_backend(self) -> None:
        for text in (
            "The request signature we calculated does not match the signature you provided.",
            "Forbidden: Invalid signature",
            "SignatureDoesNotMatch",
        ):
            with self.subTest(text=text):
                failure = _from_tool(text)
                self.assertEqual(failure.check, CREDENTIALS)
                self.assertIn("Check the secret key", failure.message)

    def test_https_on_a_plain_http_port_says_to_use_http(self) -> None:
        config = dict(CONFIG, endpoint_url="https://s3.example:3900")
        failure = _from_tool(
            "S3 bucket 'backups' is not accessible at endpoint https://s3.example:3900: curlCode: 35, SSL connect "
            "error; Details: TLS connect error: error:0A00010B:SSL routines::wrong version number",
            config,
        )

        self.assertEqual(failure.check, ENDPOINT_TLS)
        self.assertIn("give it as http://s3.example:3900", failure.message)

    def test_an_untrusted_certificate_says_how_to_go_on(self) -> None:
        config = dict(CONFIG, endpoint_url="https://s3.example")
        failure = _from_tool("curlCode: 60, SSL peer certificate or SSH remote key was not OK", config)

        self.assertEqual(failure.check, ENDPOINT_TLS)
        self.assertIn("not trusted", failure.message)
        self.assertIn("--no-verify-tls", failure.message)

    def test_a_missing_bucket_keeps_the_create_bucket_advice(self) -> None:
        failure = _from_tool("NoSuchBucket: The specified bucket does not exist")

        self.assertEqual(failure.check, BUCKET_EXISTS)
        self.assertIn("S3 bucket 'backups' does not exist", failure.message)
        self.assertIn("--create-bucket", failure.message)

    def test_a_plain_denial_names_both_possible_causes(self) -> None:
        failure = _from_tool("AccessDenied: Access Denied")

        self.assertEqual(failure.check, BUCKET_ACCESS)
        self.assertIn("the bucket does not exist, or the key may not use it", failure.message)

    def test_a_text_without_a_cause_falls_back_to_the_tools_words(self) -> None:
        failure = _from_tool("curlCode: 28, Timeout was reached")

        self.assertEqual(failure.check, CONNECTIVITY)
        self.assertIn("Timeout was reached", failure.message)


class UncreatedBucketTests(unittest.TestCase):
    MISSING = S3Reply(404, "NoSuchBucket", "The specified bucket does not exist", "")
    DENIED = S3Reply(403, "AccessDenied", "Access Denied", "")

    def _refused(self, reason: str, reply: S3Reply | S3Failure | None = MISSING) -> S3Failure:
        text = (
            f"Failed to create S3 bucket 'backups' at endpoint http://s3.example:3900: {reason}\n"
            "Failed to initialize backup manager!\nError: failed to initialize 's3' backup storage at 'backups'"
        )
        with patch.object(s3_diagnosis, "ask_bucket", return_value=reply):
            return describe_probe_failure(
                CONFIG, ProbeStepError("write", "repo-probe-0123", StorageToolError(text)), create_bucket=True
            )

    def test_a_key_that_may_not_create_buckets_is_named_with_the_reason_of_each_storage(self) -> None:
        for reason in (
            "not entitled",
            "Access Denied",
            "User: arn:aws:iam::000000000000:user/backup is not authorized to perform: s3:CreateBucket",
            "Forbidden: Access key PLACEHOLDERKEY is not allowed to create buckets",
        ):
            with self.subTest(reason=reason):
                failure = self._refused(reason)
                self.assertEqual(failure.check, BUCKET_ACCESS)
                self.assertIn(
                    "S3 bucket 'backups' does not exist at http://s3.example:3900, and the access key 'PLACEHOLDERKEY' may "
                    f"not create it: {reason}. ",
                    failure.message,
                )
                self.assertIn("leave out --create-bucket", failure.message)
                self.assertNotIn("pass --create-bucket", failure.message)

    def test_a_bucket_that_may_exist_for_someone_else_is_not_said_to_be_missing(self) -> None:
        for reply in (self.DENIED, None):
            with self.subTest(reply=reply):
                failure = self._refused("not entitled", reply)
                self.assertEqual(failure.check, BUCKET_ACCESS)
                self.assertIn(
                    "or the access key 'PLACEHOLDERKEY' may not use it, and the key may not create it: not entitled",
                    failure.message,
                )

    def test_another_reason_is_shown_without_blaming_the_key(self) -> None:
        failure = self._refused("You have attempted to create more buckets than allowed")

        self.assertEqual(failure.check, BUCKET_EXISTS)
        self.assertTrue(
            failure.message.endswith("and it could not be created: You have attempted to create more buckets than allowed.")
        )
        self.assertEqual(self._refused("Slow down", self.DENIED).check, BUCKET_ACCESS)

    def test_a_wrong_key_region_or_certificate_wins_over_the_creation(self) -> None:
        tls = S3Failure(ENDPOINT_TLS, "TLS with https://s3.example failed.")
        for failure, check in (
            (self._refused("SignatureDoesNotMatch"), CREDENTIALS),
            (self._refused("not entitled", S3Reply(403, "InvalidAccessKeyId", "", "")), CREDENTIALS),
            (self._refused("not entitled", S3Reply(400, "AuthorizationHeaderMalformed", "", "garage")), REGION),
            (self._refused("not entitled", tls), ENDPOINT_TLS),
        ):
            with self.subTest(check=check):
                self.assertEqual(failure.check, check)

    def test_a_bucket_that_answers_meanwhile_is_not_said_to_be_missing(self) -> None:
        failure = self._refused("not entitled", S3Reply(200, "", "", ""))

        self.assertEqual(failure.check, CONNECTIVITY)
        self.assertIn("could not be used at http://s3.example:3900: not entitled", failure.message)

    def test_create_bucket_is_not_advised_when_it_was_passed(self) -> None:
        for text, end in (
            ("NoSuchBucket", "Check its name."),
            ("Error: putObject: Access Denied", "Check the bucket's name and the key's permissions."),
        ):
            with self.subTest(text=text):
                failure = describe_s3_failure(CONFIG, text, ask_server=False, create_bucket=True)
                self.assertTrue(failure.message.endswith(end), failure.message)
                self.assertIn("pass --create-bucket", _from_tool(text).message)


class CreateHintTests(unittest.TestCase):
    def test_the_tools_advice_to_create_the_bucket_is_taken_out_and_the_rest_kept(self):
        self.assertEqual(
            without_create_hint(
                "S3 bucket 'b' is not accessible at endpoint http://s3:9000: No response body.. Create the bucket or "
                "enable bucket auto-creation.; Failed to initialize backup manager!"
            ),
            "S3 bucket 'b' is not accessible at endpoint http://s3:9000: No response body.; Failed to initialize backup "
            "manager!",
        )
        self.assertEqual(without_create_hint("curlCode: 7, Couldn't connect to server"), "curlCode: 7, Couldn't connect to server")
        self.assertEqual(without_create_hint(None), "")


class DeleteFailureTests(unittest.TestCase):
    DENIED = (
        "deleteObject: AccessDenied: User: k is not authorized to perform: s3:DeleteObject\n"
        "deleteObject: AccessDenied: User: k is not authorized to perform: s3:DeleteObject on scsi0.abri\n"
        "failed to remove backup 'scsi0'"
    )

    def _with_reply(self, text, reply) -> S3Failure:
        with patch.object(s3_diagnosis, "ask_bucket", return_value=reply):
            return describe_delete_failure(CONFIG, text)

    def test_a_denied_delete_from_a_bucket_the_key_may_list_names_the_delete_permission(self) -> None:
        failure = self._with_reply(self.DENIED, S3Reply(200, "", "", ""))

        self.assertEqual(failure.check, DELETE_PERMISSION)
        self.assertIn("may use S3 bucket 'backups' but not delete from it", failure.message)
        self.assertIn("not delete from it: deleteObject: AccessDenied: User: k is not authorized to perform: s3:DeleteObject. ", failure.message)
        self.assertNotIn("scsi0", failure.message)
        self.assertNotIn("--create-bucket", failure.message)

    def test_a_denied_delete_from_a_bucket_the_key_may_not_list_stays_a_bucket_access_refusal(self) -> None:
        for reply in (S3Reply(403, "AccessDenied", "Access Denied", ""), None):
            with self.subTest(reply=reply):
                self.assertEqual(self._with_reply(self.DENIED, reply).check, BUCKET_ACCESS)

    def test_a_refused_key_and_a_lock_are_described_as_before(self) -> None:
        refused = self._with_reply(NO_BODY, S3Reply(403, "InvalidAccessKeyId", "", ""))
        locked = self._with_reply("deleteObject: AccessDenied: object is WORM protected", S3Reply(200, "", "", ""))

        self.assertEqual(refused.check, CREDENTIALS)
        self.assertIn("does not know the access key 'PLACEHOLDERKEY'", refused.message)
        self.assertEqual(locked.check, BUCKET_ACCESS)


class ServerAnswerTests(unittest.TestCase):
    def _with_reply(self, reply) -> S3Failure:
        with patch.object(s3_diagnosis, "ask_bucket", return_value=reply) as ask:
            failure = describe_s3_failure(CONFIG, NO_BODY)
        ask.assert_called_once_with(CONFIG)
        return failure

    def test_a_bodiless_refusal_asks_the_server_for_the_reason(self) -> None:
        cases = (
            (S3Reply(403, "InvalidAccessKeyId", "The Access Key Id you provided does not exist", ""), CREDENTIALS),
            (S3Reply(403, "SignatureDoesNotMatch", "", ""), CREDENTIALS),
            (S3Reply(400, "AuthorizationHeaderMalformed", "region is wrong", "garage"), REGION),
            (S3Reply(301, "PermanentRedirect", "", "eu-west-1"), REGION),
            (S3Reply(301, "", "", "eu-west-1"), REGION),
            (S3Reply(404, "NoSuchBucket", "", ""), BUCKET_EXISTS),
            (S3Reply(404, "", "", ""), BUCKET_EXISTS),
            (S3Reply(403, "AccessDenied", "Access Denied", ""), BUCKET_ACCESS),
            (S3Reply(403, "", "", ""), BUCKET_ACCESS),
        )
        for reply, check in cases:
            with self.subTest(reply=reply):
                self.assertEqual(self._with_reply(reply).check, check)

    def test_the_region_from_the_answer_is_named(self) -> None:
        failure = self._with_reply(S3Reply(400, "AuthorizationHeaderMalformed", "", "garage"))

        self.assertIn("it expects 'garage'", failure.message)

    def test_a_tls_failure_of_the_question_is_kept(self) -> None:
        failure = self._with_reply(S3Failure(ENDPOINT_TLS, "TLS with https://s3.example failed."))

        self.assertEqual(failure.check, ENDPOINT_TLS)

    def test_no_answer_falls_back_to_the_tools_words(self) -> None:
        failure = self._with_reply(None)

        self.assertEqual(failure.check, CONNECTIVITY)
        self.assertIn("No response body", failure.message)

    def test_a_server_that_reads_the_bucket_now_gives_no_cause(self) -> None:
        self.assertEqual(self._with_reply(S3Reply(200, "", "", "")).check, CONNECTIVITY)

    def test_a_text_with_a_cause_needs_no_question(self) -> None:
        with patch.object(s3_diagnosis, "ask_bucket") as ask:
            describe_s3_failure(CONFIG, "SignatureDoesNotMatch")

        ask.assert_not_called()


class ProbeStepTests(unittest.TestCase):
    def _probe(self, step: str, text: str) -> S3Failure:
        error = ProbeStepError(step, "repo-probe-0123", StorageToolError(text))
        with patch.object(s3_diagnosis, "ask_bucket", return_value=None):
            return describe_probe_failure(dict(CONFIG, prefix="site-a"), error)

    def test_a_refused_delete_names_the_missing_permission(self) -> None:
        failure = self._probe("delete", "Error: deleteObject: AccessDenied: Access Denied")

        self.assertEqual(failure.check, DELETE_PERMISSION)
        self.assertIn("may write to S3 bucket 'backups' but not delete from it", failure.message)
        self.assertIn("s3:DeleteObject", failure.message)
        self.assertIn("repo-probe-0123 stays under the prefix 'site-a'", failure.message)

    def test_a_refused_read_names_the_missing_permission(self) -> None:
        failure = self._probe("read", "Error Getting object: Access Denied")

        self.assertEqual(failure.check, READ_PERMISSION)
        self.assertIn("s3:GetObject", failure.message)

    def test_a_refused_write_stays_a_bucket_access_problem(self) -> None:
        self.assertEqual(self._probe("write", "Error: putObject: Access Denied").check, BUCKET_ACCESS)

    def test_a_locked_object_is_not_called_a_permission_problem(self) -> None:
        failure = self._probe("delete", "Error: deleteObject: AccessDenied: Object is WORM protected and cannot be overwritten")

        self.assertEqual(failure.check, BUCKET_ACCESS)

    def test_a_credentials_problem_wins_over_the_step(self) -> None:
        self.assertEqual(self._probe("delete", "SignatureDoesNotMatch").check, CREDENTIALS)


class SignedRequestTests(unittest.TestCase):
    NOW = datetime(2026, 12, 1, 12, 0, 0, tzinfo=timezone.utc)

    def test_a_path_style_request_lists_no_keys_of_the_bucket(self) -> None:
        url, headers = signed_list_request(CONFIG, now=self.NOW)

        self.assertEqual(url, "http://s3.example:3900/backups?list-type=2&max-keys=1&prefix=.abr-no-such-object%2F")
        self.assertEqual(headers["Host"], "s3.example:3900")
        self.assertEqual(headers["x-amz-date"], "20261201T120000Z")
        self.assertTrue(
            headers["Authorization"].startswith(
                "AWS4-HMAC-SHA256 Credential=PLACEHOLDERKEY/20261201/us-east-1/s3/aws4_request, "
                "SignedHeaders=host;x-amz-content-sha256;x-amz-date, Signature="
            )
        )

    def test_a_virtual_host_request_puts_the_bucket_in_the_host(self) -> None:
        url, headers = signed_list_request(dict(CONFIG, path_style=False), now=self.NOW)

        self.assertEqual(url, "http://backups.s3.example:3900/?list-type=2&max-keys=1&prefix=.abr-no-such-object%2F")
        self.assertEqual(headers["Host"], "backups.s3.example:3900")

    def test_aws_without_an_endpoint_goes_to_the_regions_host(self) -> None:
        url, _headers = signed_list_request(
            dict(CONFIG, endpoint_url=None, path_style=False, region="eu-west-1"), now=self.NOW
        )

        self.assertEqual(url, "https://backups.s3.eu-west-1.amazonaws.com/?list-type=2&max-keys=1&prefix=.abr-no-such-object%2F")

    def test_the_signature_follows_the_secret_and_the_region(self) -> None:
        signature = signed_list_request(CONFIG, now=self.NOW)[1]["Authorization"]

        self.assertNotEqual(signature, signed_list_request(dict(CONFIG, secret_key="other"), now=self.NOW)[1]["Authorization"])
        self.assertNotEqual(signature, signed_list_request(dict(CONFIG, region="garage"), now=self.NOW)[1]["Authorization"])
        self.assertEqual(signature, signed_list_request(dict(CONFIG), now=self.NOW)[1]["Authorization"])

    def test_nothing_is_asked_without_usable_credentials(self) -> None:
        with patch("urllib.request.urlopen") as opened:
            self.assertIsNone(s3_diagnosis.ask_bucket(dict(CONFIG, access_key=None)))
            self.assertIsNone(s3_diagnosis.ask_bucket(dict(CONFIG, secret_key="")))
            with patch.object(s3_diagnosis, "is_encrypted", return_value=True):
                self.assertIsNone(s3_diagnosis.ask_bucket(CONFIG))

        opened.assert_not_called()


if __name__ == "__main__":
    unittest.main()
