# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import unittest
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import requests

from python.srv.plugins.hyperv import kerberos, winrm_session

TICKET_SECONDS = 300
NO_CONTROLLER_ANSWERS = -1765328228


class Krb5Error(Exception):
    """The name and the code are all the server looks at, so the tests need no Kerberos library."""

    def __init__(self, code: int) -> None:
        super().__init__(f"Kerberos error {code}")
        self.err_code = code


class WinRMTransportError(Exception):
    """As pypsrp raises it for an HTTP error, with the code and the text of the answer."""

    def __init__(self, code: int, response_text: str = "") -> None:
        super().__init__(f"Bad HTTP response returned from the server. Code: {code}, Content: '{response_text}'")
        self.code = code
        self.response_text = response_text


class _Session:
    def __init__(self, name: str) -> None:
        self.name = name
        self.closed = False

    def close(self) -> None:
        self.closed = True


class _Transport:
    """A WinRM transport that signs in when it has no session, as pypsrp's does, and a host that reads only what was
    sealed for the connection it has."""

    endpoint = "http://192.0.2.81:5985/wsman"

    def __init__(self, sign_in_error: Exception | None = None) -> None:
        self.session: _Session | None = _Session("first")
        self.encryption: object | None = "sealed by first"
        self.sign_in_error = sign_in_error
        self.sent: list[tuple[str, bytes]] = []
        self.refusals: list[Exception] = []

    def send(self, message: bytes, **options: Any) -> bytes:
        if self.session is None:
            if self.sign_in_error:
                raise self.sign_in_error
            self.session, self.encryption = _Session("second"), "sealed by second"
        if self.refusals:
            raise self.refusals.pop(0)
        self.sent.append((self.session.name, message))
        return b"answer"


class _SessionTestCase(unittest.TestCase):
    def setUp(self) -> None:
        patcher = patch.object(winrm_session.time, "monotonic", side_effect=lambda: self.now)
        self.now = 1000.0
        patcher.start()
        self.addCleanup(patcher.stop)

    def _keep(self, transport: _Transport, again_after: float | None = TICKET_SECONDS) -> _Transport:
        winrm_session.keep_signed_in(SimpleNamespace(wsman=SimpleNamespace(transport=transport)), again_after)
        return transport


class TicketTests(_SessionTestCase):
    def test_a_client_signs_in_again_after_a_while_and_then_not_for_every_message(self) -> None:
        transport = self._keep(_Transport())
        first = transport.session

        self.assertEqual(transport.send(b"one"), b"answer")
        self.now += TICKET_SECONDS
        self.assertEqual(transport.send(b"two"), b"answer")
        transport.send(b"three")

        self.assertEqual(transport.sent, [("first", b"one"), ("second", b"two"), ("second", b"three")])
        self.assertTrue(first.closed)

    def test_without_a_new_ticket_the_sign_in_at_hand_is_used_on(self) -> None:
        transport = self._keep(_Transport(Krb5Error(NO_CONTROLLER_ANSWERS)))

        self.now += TICKET_SECONDS
        with self.assertLogs(winrm_session.logger, level="WARNING") as logs:
            self.assertEqual(transport.send(b"one"), b"answer")
        transport.send(b"two")

        self.assertEqual(transport.sent, [("first", b"one"), ("first", b"two")])
        self.assertEqual(transport.encryption, "sealed by first")
        self.assertEqual(len(logs.output), 1)

    def test_a_lost_connection_is_left_to_the_caller(self) -> None:
        transport = self._keep(_Transport(requests.ConnectionError("reset by peer")))

        self.now += TICKET_SECONDS
        with self.assertRaises(requests.ConnectionError):
            transport.send(b"one")

        self.assertEqual(transport.sent, [])


class ClosedConnectionTests(_SessionTestCase):
    """Windows closes a connection after two idle minutes, and the next message is sealed for the closed one."""

    def test_a_message_the_host_could_not_read_is_sent_again_after_a_new_sign_in(self) -> None:
        for again_after in (None, TICKET_SECONDS):
            with self.subTest(again_after=again_after):
                transport = self._keep(_Transport(), again_after)
                first = transport.session
                transport.send(b"one")
                transport.refusals = [WinRMTransportError(400)]

                self.assertEqual(transport.send(b"two"), b"answer")
                transport.send(b"three")

                self.assertEqual(transport.sent, [("first", b"one"), ("second", b"two"), ("second", b"three")])
                self.assertTrue(first.closed)

    def test_the_new_sign_in_counts_for_the_ticket(self) -> None:
        transport = self._keep(_Transport())
        self.now += TICKET_SECONDS - 1
        transport.refusals = [WinRMTransportError(400)]
        transport.send(b"one")
        second = transport.session

        self.now += TICKET_SECONDS - 1
        transport.send(b"two")

        self.assertIs(transport.session, second)

    def test_a_host_that_still_cannot_read_it_is_an_error(self) -> None:
        transport = self._keep(_Transport(), None)
        transport.refusals = [WinRMTransportError(400), WinRMTransportError(400)]

        with self.assertRaises(WinRMTransportError):
            transport.send(b"one")

        self.assertEqual(transport.sent, [])

    def test_an_error_the_host_explains_is_not_tried_again(self) -> None:
        for refusal in (WinRMTransportError(400, "<s:Fault/>"), WinRMTransportError(500), requests.ReadTimeout()):
            with self.subTest(refusal=refusal):
                transport = self._keep(_Transport(), None)
                transport.refusals = [refusal]

                with self.assertRaises(type(refusal)):
                    transport.send(b"one")

                self.assertEqual(transport.session.name, "first")


if __name__ == "__main__":
    unittest.main()
