# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import json
import unittest
from typing import Any
from unittest.mock import patch

from python.srv.core.mongo_db_wrapper import HYPERVISORS, RESOURCES_BY_HV
from python.srv.plugins.hyperv import hyperv, kerberos
from python.srv.plugins.hyperv.hyperv import HyperVAuthError, HyperVNode, HyperVPermissionError
from python.srv.services.api_errors import ApiError
from python.srv.services.engine import inventory_admin

HOST = "192.0.2.70"
POLICY = "LocalAccountTokenFilterPolicy"
ADMINISTRATOR = json.dumps({"administrator": True, "filtered": False})
FILTERED = json.dumps({"administrator": False, "filtered": True})
NO_MEMBER = json.dumps({"administrator": False, "filtered": False})
LEARNED = {
    "account": "CORP\\backup",
    "principal": "backup@CORP.TEST",
    "realms": [],
    "hosts": [{"address": HOST, "name": "hv-a.corp.test"}],
}


class AuthenticationError(Exception):
    """The WinRM library's error for a refused account; the server looks at the name of the class."""


class _Client:
    def __init__(self, answer: str | Exception) -> None:
        self.answer = answer

    def execute_ps(self, script: str) -> tuple[str, None, bool]:
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer, None, False


class _HostTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.answer: str | Exception = ADMINISTRATOR
        self.tries: list[str] = []
        kerberos.forget_failures()
        self.addCleanup(kerberos.forget_failures)
        self._patch(hyperv, "_port_is_open", return_value=True)
        self._patch(hyperv, "keep_signed_in")
        self._patch(kerberos, "available", return_value=True)
        self._patch(kerberos, "prepare")
        self._patch(HyperVNode, "_build_client", side_effect=self._build)

    def _patch(self, target: Any, name: str, **kwargs: Any) -> None:
        patcher = patch.object(target, name, **kwargs)
        self.addCleanup(patcher.stop)
        patcher.start()

    def _build(self, host: str, port: int, protocol: str, *, principal: str = "", dns_name: str = "") -> _Client:
        self.tries.append("Kerberos" if principal else "NTLM")
        return _Client(self.answer)

    def _connect(self, user: str, learned: dict[str, Any] | None = None) -> HyperVNode:
        node = HyperVNode(HOST, user, "secret", protocol="https", kerberos_names=learned)
        node.connect()
        return node

    def _refused(self, error: type[Exception], user: str, learned: dict[str, Any] | None = None) -> str:
        with self.assertLogs(hyperv.logger, level="WARNING") as logs, self.assertRaises(error) as caught:
            self._connect(user, learned)
        self.assertEqual(len(logs.output), 1)
        return str(caught.exception)


class RightsAtTheSignInTests(_HostTestCase):
    def test_an_administrator_gets_in(self) -> None:
        self._connect("abradmin")

        self.assertEqual(self.tries, ["NTLM"])

    def test_an_account_whose_rights_windows_filters_is_refused_with_the_policy(self) -> None:
        self.answer = FILTERED

        message = self._refused(HyperVPermissionError, "abradmin")

        self.assertIn(f"abradmin may sign in to {HOST} but lacks the rights this needs", message)
        self.assertIn(POLICY, message)

    def test_an_account_that_is_no_administrator_is_refused_without_the_policy(self) -> None:
        self.answer = NO_MEMBER

        message = self._refused(HyperVPermissionError, "operator")

        self.assertIn("not a local administrator", message)
        self.assertNotIn(POLICY, message)

    def test_an_account_without_rights_is_not_tried_with_ntlm_after_kerberos(self) -> None:
        self.answer = NO_MEMBER

        self._refused(HyperVPermissionError, "CORP\\backup", LEARNED)

        self.assertEqual(self.tries, ["Kerberos"])

    def test_the_other_nodes_of_a_cluster_are_checked_too(self) -> None:
        node = self._connect("abradmin")
        self.answer = FILTERED

        with self.assertLogs(hyperv.logger, level="WARNING"), self.assertRaisesRegex(HyperVPermissionError, POLICY):
            node._open("192.0.2.71")

    def test_an_answer_that_does_not_name_the_rights_changes_nothing(self) -> None:
        for self.answer in ("", "HV-01", "[]", "null", "{}"):
            with self.subTest(answer=self.answer):
                self._connect("abradmin")


class RefusedSignInTests(_HostTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.answer = AuthenticationError("Failed to authenticate the user with ntlm")

    def test_a_local_account_is_told_of_the_policy(self) -> None:
        for user in ("abradmin", ".\\abradmin", "HV-01\\abradmin"):
            with self.subTest(user=user):
                message = self._refused(HyperVAuthError, user)

                self.assertIn(f"rejected the credentials for {user}: Failed to authenticate", message)
                self.assertIn("If the password is right and this is a local account", message)
                self.assertIn(POLICY, message)

    def test_the_built_in_administrator_and_domain_accounts_are_not(self) -> None:
        for user in ("Administrator", "HV-01\\administrator", "backup@corp.test", "corp.test\\backup"):
            with self.subTest(user=user):
                self.assertNotIn(POLICY, self._refused(HyperVAuthError, user))

    def test_an_account_the_last_scan_found_in_a_domain_is_not(self) -> None:
        with patch.object(kerberos, "available", return_value=False):
            message = self._refused(HyperVAuthError, "CORP\\backup", LEARNED)

        self.assertNotIn(POLICY, message)


class AddingAnInventoryTests(_HostTestCase):
    def setUp(self) -> None:
        super().setUp()
        for catalog in (HYPERVISORS, RESOURCES_BY_HV):
            catalog.clear()
            self.addCleanup(catalog.clear)

    def test_an_account_without_administrator_rights_is_refused_when_the_inventory_is_added(self) -> None:
        self.answer = FILTERED
        payload = {"name": "hv", "type": "hyper-v", "address": HOST, "username": "abradmin", "password": "secret"}

        with self.assertLogs(hyperv.logger, level="WARNING"), self.assertRaises(ApiError) as caught:
            inventory_admin.create_inventory_record(payload)

        self.assertEqual(caught.exception.details.get("reason"), "permission")
        self.assertIn(POLICY, caught.exception.message)
        self.assertEqual(list(HYPERVISORS), [])


if __name__ == "__main__":
    unittest.main()
