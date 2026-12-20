# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import copy
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import requests

from python.srv.core.mongo_db_wrapper import HYPERVISORS
from python.srv.plugins import build_hypervisor_plugin
from python.srv.plugins.hyperv import hyperv, hyperv_backup, kerberos
from python.srv.plugins.hyperv.hyperv import HyperVAuthError, HyperVNode, node_options, record_kerberos_names

ACCOUNT = "CORP\\backup"
PRINCIPAL = "backup@CORP.TEST"
CLUSTER = "192.0.2.80"
NODE_A, NODE_B = "192.0.2.81", "192.0.2.82"
ANSWER = {
    "host": "hv-a.corp.test",
    "user": "backup",
    "domain": "corp.test",
    "realms": [{"domain": "corp.test", "controllers": ["192.0.2.7", "dc2.corp.test"]}],
}
HOSTS = {NODE_A: "hv-a.corp.test", NODE_B: "hv-b.corp.test", CLUSTER: "hv-a.corp.test"}
LEARNED = kerberos.learned_names(ACCOUNT, ANSWER, HOSTS)

WRONG_PASSWORD = -1765328360
UNKNOWN_ACCOUNT = -1765328378
NO_CONTROLLER_ANSWERS = -1765328228
TICKET_OF_ANOTHER_HOST = 2529638953


class Krb5Error(Exception):
    """The name and the code are all the server looks at, so the tests need no Kerberos library."""

    def __init__(self, code: int) -> None:
        super().__init__(f"Kerberos error {code}")
        self.err_code = code


class SpnegoError(Exception):
    def __init__(self, code: int) -> None:
        super().__init__("Unspecified GSS failure")
        self.__cause__ = type("GSSError", (Exception,), {"min_code": code})()


class _Client:
    def __init__(self, error: Exception | None) -> None:
        self.error = error

    def execute_ps(self, script: str) -> tuple[str, None, bool]:
        if self.error:
            raise self.error
        return "HV", None, False


class _SignInTestCase(unittest.TestCase):
    def setUp(self) -> None:
        kerberos.forget_failures()
        self.addCleanup(kerberos.forget_failures)
        self.tries: list[tuple[str, str]] = []
        self.kerberos_errors: dict[str, Exception] = {}
        self.ntlm_error: Exception | None = None
        self.prepared = self._patch(kerberos, "prepare")
        self.kept = self._patch(kerberos, "keep_signed_in")
        self.available = self._patch(kerberos, "available", return_value=True)
        self._patch(hyperv, "_port_is_open", return_value=True)
        self._patch(HyperVNode, "_build_client", side_effect=self._build)

    def _patch(self, target: Any, name: str, **kwargs: Any) -> Any:
        patcher = patch.object(target, name, **kwargs)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def _build(self, host: str, port: int, protocol: str, *, principal: str = "", dns_name: str = "") -> _Client:
        self.tries.append((principal or "NTLM", dns_name))
        return _Client(self.kerberos_errors.get(dns_name) if principal else self.ntlm_error)

    def _connect(self, host: str = NODE_A, user: str = ACCOUNT, learned: dict[str, Any] | None = LEARNED) -> None:
        HyperVNode(host, user, "secret", protocol="https", kerberos_names=learned).connect()


class SignInTests(_SignInTestCase):
    def test_a_learned_account_signs_in_with_kerberos_to_the_name_of_the_host(self) -> None:
        with self.assertLogs(hyperv.logger, level="DEBUG") as logs:
            self._connect()

        self.assertEqual(self.tries, [(PRINCIPAL, "hv-a.corp.test")])
        self.assertIn("with Kerberos", logs.output[-1])
        self.prepared.assert_called_once_with(LEARNED)
        self.kept.assert_called_once()

    def test_the_first_connection_and_a_local_account_use_ntlm(self) -> None:
        self._connect(learned=None)
        self._connect(
            user="Administrator", learned=kerberos.learned_names("Administrator", {**ANSWER, "domain": ""}, HOSTS)
        )

        self.assertEqual(self.tries, [("NTLM", "")] * 2)

    def test_names_learned_for_another_account_are_not_used_for_this_one(self) -> None:
        self._connect(user="CORP\\other")

        self.assertEqual(self.tries, [("NTLM", "")])

    def test_user_at_domain_needs_nothing_learned_when_the_host_is_given_by_name(self) -> None:
        self._connect(host="HV-A.corp.test", user="backup@corp.test", learned=None)

        self.assertEqual(self.tries, [(PRINCIPAL, "hv-a.corp.test")])

    def test_the_address_of_a_cluster_is_tried_with_the_name_of_each_node(self) -> None:
        self.kerberos_errors["hv-a.corp.test"] = SpnegoError(TICKET_OF_ANOTHER_HOST)

        self._connect(host=CLUSTER)

        self.assertEqual(self.tries, [(PRINCIPAL, "hv-a.corp.test"), (PRINCIPAL, "hv-b.corp.test")])

    def test_a_server_without_the_modules_uses_ntlm(self) -> None:
        self.available.return_value = False

        self._connect()

        self.assertEqual(self.tries, [("NTLM", "")])


class FallbackTests(_SignInTestCase):
    def test_a_wrong_password_is_not_tried_a_second_time_with_ntlm(self) -> None:
        self.kerberos_errors["hv-a.corp.test"] = Krb5Error(WRONG_PASSWORD)

        with self.assertLogs(hyperv.logger, level="WARNING"), self.assertRaisesRegex(
            HyperVAuthError, "password is wrong"
        ):
            self._connect()

        self.assertEqual(self.tries, [(PRINCIPAL, "hv-a.corp.test")])

    def test_another_failure_falls_back_to_ntlm_and_stays_there_for_a_while(self) -> None:
        self.kerberos_errors["hv-a.corp.test"] = Krb5Error(UNKNOWN_ACCOUNT)

        with self.assertLogs(hyperv.logger, level="WARNING") as logs:
            self._connect()
        self._connect()

        self.assertEqual(self.tries, [(PRINCIPAL, "hv-a.corp.test"), ("NTLM", ""), ("NTLM", "")])
        self.assertIn("NTLM is used for the next 10 minutes", logs.output[0])

    def test_that_failure_holds_for_its_host_alone(self) -> None:
        self.kerberos_errors["hv-a.corp.test"] = Krb5Error(UNKNOWN_ACCOUNT)

        with self.assertLogs(hyperv.logger, level="WARNING"):
            self._connect()
        self._connect(host=NODE_B)

        self.assertEqual(self.tries[-1], (PRINCIPAL, "hv-b.corp.test"))

    def test_controllers_that_do_not_answer_are_waited_for_once_and_not_for_every_host(self) -> None:
        self.kerberos_errors["hv-a.corp.test"] = Krb5Error(NO_CONTROLLER_ANSWERS)

        with self.assertLogs(hyperv.logger, level="WARNING"):
            self._connect()
        self._connect(host=NODE_B)

        self.assertEqual(self.tries, [(PRINCIPAL, "hv-a.corp.test"), ("NTLM", ""), ("NTLM", "")])

    def test_the_reason_is_told_without_the_codes_of_the_library(self) -> None:
        library = (
            "SpnegoError (4294967295): Major (851968): Unspecified GSS failure.  "
            "Minor code may provide more information, "
            "Minor (2529639068): Cannot contact any KDC for realm 'CORP.TEST', Context: Processing security token"
        )

        self.assertEqual(kerberos.failure_reason(Exception(library)), "Cannot contact any KDC for realm 'CORP.TEST'")
        self.assertEqual(
            kerberos.failure_reason(Exception("Client 'x@CORP.TEST' not found in Kerberos database -1765328378")),
            "Client 'x@CORP.TEST' not found in Kerberos database",
        )

    def test_a_failure_of_the_network_is_not_taken_for_one_of_the_sign_in(self) -> None:
        self.kerberos_errors["hv-a.corp.test"] = ConnectionResetError("reset by peer")

        with self.assertLogs(hyperv.logger, level="WARNING"), self.assertRaises(hyperv.HyperVUnreachableError):
            self._connect()

        self.assertEqual(self.tries, [(PRINCIPAL, "hv-a.corp.test")])


class _Session:
    def __init__(self, name: str) -> None:
        self.name = name
        self.closed = False

    def close(self) -> None:
        self.closed = True


class _Transport:
    """A WinRM transport that signs in when it has no session, as pypsrp's does."""

    endpoint = "http://192.0.2.81:5985/wsman"

    def __init__(self, sign_in_error: Exception | None = None) -> None:
        self.session: _Session | None = _Session("first")
        self.encryption: object | None = "sealed by first"
        self.sign_in_error = sign_in_error
        self.sent: list[tuple[str, bytes]] = []

    def send(self, message: bytes, **options: Any) -> bytes:
        if self.session is None:
            if self.sign_in_error:
                raise self.sign_in_error
            self.session, self.encryption = _Session("second"), "sealed by second"
        self.sent.append((self.session.name, message))
        return b"answer"


class LongRunTests(unittest.TestCase):
    def setUp(self) -> None:
        patcher = patch.object(kerberos.time, "monotonic", side_effect=lambda: self.now)
        self.now = 1000.0
        patcher.start()
        self.addCleanup(patcher.stop)

    def _keep(self, transport: _Transport) -> _Transport:
        kerberos.keep_signed_in(SimpleNamespace(wsman=SimpleNamespace(transport=transport)))
        return transport

    def test_a_client_signs_in_again_after_a_while_and_then_not_for_every_message(self) -> None:
        transport = self._keep(_Transport())
        first = transport.session

        self.assertEqual(transport.send(b"one"), b"answer")
        self.now += kerberos.SIGN_IN_AGAIN_SECONDS
        self.assertEqual(transport.send(b"two"), b"answer")
        transport.send(b"three")

        self.assertEqual(transport.sent, [("first", b"one"), ("second", b"two"), ("second", b"three")])
        self.assertTrue(first.closed)

    def test_without_a_new_ticket_the_sign_in_at_hand_is_used_on(self) -> None:
        transport = self._keep(_Transport(Krb5Error(NO_CONTROLLER_ANSWERS)))

        self.now += kerberos.SIGN_IN_AGAIN_SECONDS
        with self.assertLogs(kerberos.logger, level="WARNING") as logs:
            self.assertEqual(transport.send(b"one"), b"answer")
        transport.send(b"two")

        self.assertEqual(transport.sent, [("first", b"one"), ("first", b"two")])
        self.assertEqual(transport.encryption, "sealed by first")
        self.assertEqual(len(logs.output), 1)

    def test_a_lost_connection_is_left_to_the_caller(self) -> None:
        transport = self._keep(_Transport(requests.ConnectionError("reset by peer")))

        self.now += kerberos.SIGN_IN_AGAIN_SECONDS
        with self.assertRaises(requests.ConnectionError):
            transport.send(b"one")

        self.assertEqual(transport.sent, [])


class LearnedNamesTests(unittest.TestCase):
    def test_the_answer_of_a_host_becomes_an_account_controllers_and_host_names(self) -> None:
        self.assertEqual(LEARNED["principal"], PRINCIPAL)
        self.assertEqual(LEARNED["realms"], [{"name": "CORP.TEST", "controllers": ["192.0.2.7", "dc2.corp.test"]}])
        self.assertIn({"address": NODE_B, "name": "hv-b.corp.test"}, LEARNED["hosts"])

    def test_what_could_change_the_configuration_file_is_left_out(self) -> None:
        answer = copy.deepcopy(ANSWER)
        answer["realms"] = [
            {"domain": "corp.test", "controllers": ["192.0.2.7\n}\n[libdefaults]", "2001:db8::7", "192.0.2.8"]},
            {"domain": "evil = {", "controllers": ["192.0.2.9"]},
        ]

        learned = kerberos.learned_names(ACCOUNT, answer, {NODE_A: "hv-a.corp.test\nx = y", NODE_B: "HV-B"})

        self.assertEqual(learned["realms"], [{"name": "CORP.TEST", "controllers": ["[2001:db8::7]", "192.0.2.8"]}])
        self.assertEqual(learned["hosts"], [])
        self.assertEqual(kerberos.learned_names(ACCOUNT, {**ANSWER, "user": "a/b@X"}, HOSTS), {})

    def test_one_controller_comes_as_text_and_not_as_a_list(self) -> None:
        answer = {**ANSWER, "realms": [{"domain": "corp.test", "controllers": "192.0.2.7"}]}

        self.assertEqual(kerberos.learned_names(ACCOUNT, answer, HOSTS)["realms"][0]["controllers"], ["192.0.2.7"])

    def test_a_node_learns_the_names_of_all_nodes_and_of_the_address_it_was_registered_with(self) -> None:
        node = HyperVNode(CLUSTER, ACCOUNT, "secret")
        cluster = {
            "computer": "HV-A",
            "cluster": "hv",
            "nodes": [
                {"name": "hv-a", "fqdn": "hv-a.corp.test", "addresses": [NODE_A]},
                {"name": "hv-b", "fqdn": "hv-b.corp.test", "addresses": [NODE_B]},
            ],
        }
        node._client = object()
        with patch.object(node, "_run_json", side_effect=[[cluster], [ANSWER]]):
            learned = node.learn_kerberos_names()

        names = {row["address"]: row["name"] for row in learned["hosts"]}
        self.assertEqual(
            names,
            {
                CLUSTER: "hv-a.corp.test",
                NODE_A: "hv-a.corp.test",
                "hv-a": "hv-a.corp.test",
                "hv-a.corp.test": "hv-a.corp.test",
                NODE_B: "hv-b.corp.test",
                "hv-b": "hv-b.corp.test",
                "hv-b.corp.test": "hv-b.corp.test",
            },
        )


class ConfigurationFileTests(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / kerberos.CONFIG_FILE_NAME
        for patcher in (
            patch.object(kerberos, "credential_key_path", return_value=Path(folder.name) / "credentials.key"),
            patch.dict(kerberos._realms, clear=True),
            patch.dict(os.environ),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        os.environ.pop("KRB5_CONFIG", None)

    def test_the_controllers_are_written_for_the_library_behind_the_administrators_own_file(self) -> None:
        kerberos.prepare(LEARNED)
        kerberos.prepare(LEARNED)

        text = self.path.read_text(encoding="utf-8")
        self.assertIn("    CORP.TEST = {\n        kdc = 192.0.2.7\n        kdc = dc2.corp.test\n    }\n", text)
        self.assertIn("    .corp.test = CORP.TEST\n", text)
        self.assertEqual(os.environ["KRB5_CONFIG"], f"/etc/krb5.conf:{self.path}")

    def test_the_domains_of_several_inventories_share_the_file(self) -> None:
        kerberos.prepare(LEARNED)
        kerberos.prepare({"realms": [{"name": "OTHER.TEST", "controllers": ["192.0.2.9"]}]})

        text = self.path.read_text(encoding="utf-8")
        self.assertIn("CORP.TEST = {", text)
        self.assertIn("OTHER.TEST = {", text)

    def test_a_configuration_named_by_the_administrator_is_kept_in_front(self) -> None:
        os.environ["KRB5_CONFIG"] = "/etc/site/krb5.conf"

        kerberos.prepare(LEARNED)

        self.assertEqual(os.environ["KRB5_CONFIG"], f"/etc/site/krb5.conf:{self.path}")


class StoredNamesTests(unittest.TestCase):
    def setUp(self) -> None:
        metadata = {"host": CLUSTER, "protocol": "https", "credentials": {"username": ACCOUNT, "password": "secret"}}
        record = {"id": "inv-krb", "name": "hv", "type": "hyper-v", "kind": "hyper-v", "metadata": metadata}
        patcher = patch.dict(HYPERVISORS, {"inv-krb": record}, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_learned_names_are_kept_once_and_every_connection_gets_them(self) -> None:
        record_kerberos_names("inv-krb", LEARNED)
        with patch.object(hyperv, "update_hypervisor_fields") as update:
            record_kerberos_names("inv-krb", copy.deepcopy(LEARNED))
        update.assert_not_called()

        stored = HYPERVISORS["inv-krb"]
        self.assertEqual(node_options(stored["metadata"])["kerberos_names"], LEARNED)
        self.assertEqual(build_hypervisor_plugin(stored).kerberos_names, LEARNED)
        opened = hyperv_backup.open_node(hyperv_backup.connection_settings(stored))
        self.assertEqual(opened.kerberos_names, LEARNED)

    def test_a_local_account_leaves_the_record_as_it_is(self) -> None:
        with patch.object(hyperv, "update_hypervisor_fields") as update:
            record_kerberos_names("inv-krb", {})

        update.assert_not_called()


if __name__ == "__main__":
    unittest.main()
