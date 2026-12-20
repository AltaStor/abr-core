# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""The CLI against local TLS servers: the server's key is checked on the connection that carries the request, so the
session token never reaches a server with another key."""

from __future__ import annotations

import json
import socket
import ssl
import tempfile
import threading
import time
import unittest
from argparse import Namespace
from pathlib import Path
from unittest.mock import patch

import requests
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

from python.cli.api import client as client_module
from python.cli.cli_context import TOKEN_ENV_VAR, CliContext
from python.cli.errors import CliStructuredError
from python.cli.token_store import CONFIG_DIR_ENV_VAR
from python.tests.cli.test_tls_trust import _certificate

TOKEN = "secret-session-token"
ANSWER = (
    b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nSet-Cookie: abr=1; Path=/\r\nContent-Length: 2\r\n\r\n{}"
)


def _read_head(connection: socket.socket) -> bytes:
    data = b""
    while b"\r\n\r\n" not in data:
        chunk = connection.recv(4096)
        if not chunk:
            break
        data += chunk
    return data


class _Server:
    """Presents on each connection the key the plan names: "pinned", "other", or "reset" to drop the connection. After
    the plan every connection gets the last one. Keeps the head of every request with the key it came over."""

    def __init__(self, directory: Path) -> None:
        self.contexts = {name: self._context(directory, name) for name in ("pinned", "other")}
        self.plan: list[str] = ["pinned"]
        self.connections = 0
        self.requests: list[tuple[str, str]] = []
        self.listener = socket.create_server(("127.0.0.1", 0))
        self.port = self.listener.getsockname()[1]
        self.url = f"https://127.0.0.1:{self.port}"
        threading.Thread(target=self._accept, daemon=True).start()

    @staticmethod
    def _context(directory: Path, name: str) -> ssl.SSLContext:
        key = ec.generate_private_key(ec.SECP256R1())
        pem = directory / f"{name}.pem"
        pem.write_bytes(
            key.private_bytes(
                serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
            )
            + _certificate(name, name, key, key, ca=False).public_bytes(serialization.Encoding.PEM)
        )
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(str(pem))
        return context

    def _accept(self) -> None:
        while True:
            try:
                connection, _ = self.listener.accept()
            except OSError:
                return
            self.connections += 1
            step = self.plan.pop(0) if len(self.plan) > 1 else self.plan[0]
            threading.Thread(target=self._serve, args=(connection, step), daemon=True).start()

    def _serve(self, connection: socket.socket, step: str) -> None:
        with connection:
            if step == "reset":
                return
            try:
                with self.contexts[step].wrap_socket(connection, server_side=True) as tls:
                    while head := _read_head(tls):
                        self.requests.append((step, head.decode()))
                        tls.sendall(ANSWER)
            except OSError:
                return

    def close(self) -> None:
        self.listener.shutdown(socket.SHUT_RDWR)
        self.listener.close()


class _Proxy:
    """An HTTP proxy that opens the tunnel a CONNECT request asks for."""

    def __init__(self) -> None:
        self.targets: list[str] = []
        self.listener = socket.create_server(("127.0.0.1", 0))
        self.url = f"http://127.0.0.1:{self.listener.getsockname()[1]}"
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self) -> None:
        while True:
            try:
                client, _ = self.listener.accept()
            except OSError:
                return
            target = _read_head(client).split()[1].decode()
            self.targets.append(target)
            host, port = target.rsplit(":", 1)
            server = socket.create_connection((host, int(port)))
            client.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
            threading.Thread(target=self._tunnel, args=(client, server), daemon=True).start()

    def _tunnel(self, client: socket.socket, server: socket.socket) -> None:
        with client, server:
            answers = threading.Thread(target=self._pump, args=(server, client), daemon=True)
            answers.start()
            self._pump(client, server)
            answers.join()

    @staticmethod
    def _pump(source: socket.socket, sink: socket.socket) -> None:
        try:
            while data := source.recv(65536):
                sink.sendall(data)
            sink.shutdown(socket.SHUT_WR)
        except OSError:
            pass

    def close(self) -> None:
        self.listener.shutdown(socket.SHUT_RDWR)
        self.listener.close()


class PinnedSessionTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = Path(tmp.name) / "trusted_certs.json"
        self.enterContext(
            patch.dict("os.environ", {CONFIG_DIR_ENV_VAR: tmp.name, TOKEN_ENV_VAR: TOKEN, "NO_PROXY": ""}, clear=False)
        )
        self.server = _Server(Path(tmp.name))
        self.addCleanup(self.server.close)

    def _client(self) -> client_module.AltaStorApiClient:
        return CliContext.from_args(Namespace(base_url=self.server.url, output="json", command="job list")).api_client

    def _pin(self) -> dict[str, str]:
        """The first contact with the server, which stores its key."""
        self._client().get("api/v1/jobs")
        self.server.requests.clear()
        self.server.connections = 0
        return json.loads(self.store.read_text())

    def test_the_first_request_stores_the_key_under_host_and_port(self) -> None:
        self.assertEqual(list(self._pin()), [f"127.0.0.1:{self.server.port}"])

    def test_the_pinned_key_lets_the_request_through(self) -> None:
        self._pin()

        self.assertEqual(self._client().get("api/v1/jobs"), {})

        (key, head), = self.server.requests
        self.assertEqual(key, "pinned")
        self.assertIn(f"Authorization: Bearer {TOKEN}", head)

    def test_another_key_gets_no_request(self) -> None:
        pins = self._pin()
        self.server.plan = ["other"]

        with self.assertRaises(CliStructuredError) as caught:
            self._client().get("api/v1/jobs")

        self.assertEqual(caught.exception.code, "tls_server_key_changed")
        self.assertEqual(self.server.requests, [])
        self.assertEqual(json.loads(self.store.read_text()), pins)

    def test_another_key_on_a_later_connection_of_the_command_gets_no_request(self) -> None:
        self._pin()
        self.server.plan = ["pinned", "other"]
        client = self._client()
        client.get("api/v1/jobs")
        client._session.close()

        with self.assertRaises(CliStructuredError):
            client.post("api/v1/auth/login", json={"password": "secret"})

        self.assertEqual([key for key, _head in self.server.requests], ["pinned"])

    def test_a_reset_connection_does_not_skip_the_check(self) -> None:
        self._pin()
        self.server.plan = ["reset", "other"]
        client = self._client()

        with self.assertRaises(requests.ConnectionError):
            client.get("api/v1/jobs")
        with self.assertRaises(CliStructuredError):
            client.get("api/v1/jobs")

        self.assertEqual(self.server.requests, [])

    def test_a_download_checks_the_key_too(self) -> None:
        self._pin()
        self.server.plan = ["other"]

        for open_stream in (self._client().stream, self._client().post_stream):
            with self.assertRaises(CliStructuredError), open_stream("api/v1/files"):
                self.fail("the download must not start")

        self.assertEqual(self.server.requests, [])

    def test_the_key_is_checked_through_a_proxy(self) -> None:
        proxy = _Proxy()
        self.addCleanup(proxy.close)
        with patch.dict("os.environ", {"HTTPS_PROXY": proxy.url}):
            pins = self._pin()
            self.server.plan = ["other"]
            with self.assertRaises(CliStructuredError):
                self._client().get("api/v1/jobs")

        self.assertEqual(list(pins), [f"127.0.0.1:{self.server.port}"])
        self.assertEqual(proxy.targets, [f"127.0.0.1:{self.server.port}"] * 2)
        self.assertEqual(self.server.requests, [])

    def test_the_requests_of_a_command_share_one_connection_and_keep_no_cookie(self) -> None:
        self._pin()
        client = self._client()

        for _ in range(3):
            client.get("api/v1/jobs")

        self.assertEqual(self.server.connections, 1)
        self.assertEqual(len(self.server.requests), 3)
        self.assertFalse([head for _key, head in self.server.requests if "\ncookie:" in head.lower()])

    def test_a_request_after_a_pause_takes_a_new_connection(self) -> None:
        self._pin()
        client = self._client()
        client.get("api/v1/jobs")

        with patch.object(client_module, "_REUSE_CONNECTION_SECONDS", 0.01):
            time.sleep(0.05)
            client.get("api/v1/jobs")

        self.assertEqual(self.server.connections, 2)


if __name__ == "__main__":
    unittest.main()
