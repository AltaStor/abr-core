# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import datetime
import errno
import http.server
import re
import socket
import ssl
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from python.srv.plugins.vcenter import vcenter, vcenter_backup

VERSIONS = (
    '<namespaces version="1.0"><namespace><name>urn:vim25</name><version>8.0.2.0</version></namespace></namespaces>'
)
ANSWERS = {
    "RetrieveServiceContent": """<returnval>
        <rootFolder type="Folder">group-d1</rootFolder>
        <propertyCollector type="PropertyCollector">propertyCollector</propertyCollector>
        <about><name>VMware vCenter Server</name><apiType>VirtualCenter</apiType></about>
        <sessionManager type="SessionManager">SessionManager</sessionManager>
    </returnval>""",
    "Login": "<returnval><key>session-1</key><userName>administrator</userName></returnval>",
    "CurrentTime": "<returnval>2026-12-28T14:48:42Z</returnval>",
    "Logout": "",
}


def _certificate(folder: Path) -> Path:
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "vcenter.test")])
    now = datetime.datetime.now(datetime.timezone.utc)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=1))
        .sign(key, hashes.SHA256())
    )
    path = folder / "vcenter.pem"
    path.write_bytes(
        certificate.public_bytes(serialization.Encoding.PEM)
        + key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
        )
    )
    return path


class _FakeVCenter:
    """Answers the requests of a session over TLS, but for those named in silent, which it reads and leaves open."""

    def __init__(self, certificate: Path) -> None:
        self.silent: set[str] = set()
        self.delay = 0.0
        self.requests: list[str] = []
        self.closing = threading.Event()
        fake = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self) -> None:
                self._answer("versions", VERSIONS)

            def do_POST(self) -> None:
                body = self.rfile.read(int(self.headers["Content-Length"])).decode()
                method = re.search(r"Body[^>]*><(\w+) ", body)[1]
                self._answer(
                    method,
                    '<soapenv:Envelope xmlns:soapenv="http://schemas.xmlsoap.org/soap/envelope/"><soapenv:Body>'
                    f'<{method}Response xmlns="urn:vim25">{ANSWERS[method]}</{method}Response>'
                    "</soapenv:Body></soapenv:Envelope>",
                )

            def _answer(self, request: str, text: str) -> None:
                fake.requests.append(request)
                if request in fake.silent:
                    fake.closing.wait(30)
                    self.close_connection = True
                    return
                time.sleep(fake.delay)
                self.send_response(200)
                self.send_header("Content-Length", str(len(text)))
                self.end_headers()
                self.wfile.write(text.encode())

            def log_message(self, *args: object) -> None:
                pass

        class Server(http.server.ThreadingHTTPServer):
            daemon_threads = True

            def handle_error(self, request: object, client_address: object) -> None:
                """A client that gave up closes its connection."""

        self.server = Server(("127.0.0.1", 0), Handler)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(certificate)
        self.server.socket = context.wrap_socket(self.server.socket, server_side=True)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()

    def close(self) -> None:
        self.closing.set()
        self.server.shutdown()
        self.server.server_close()


class _StopRequested(RuntimeError):
    pass


class ConnectionBoundsTests(unittest.TestCase):
    ANSWER, UNANSWERED = 0.6, 0.2

    @classmethod
    def setUpClass(cls) -> None:
        folder = tempfile.TemporaryDirectory()
        cls.addClassCleanup(folder.cleanup)
        cls.certificate = _certificate(Path(folder.name))

    def setUp(self) -> None:
        self.settings = {
            "BACKUPSERVER_VSPHERE_CONNECT_SECONDS": 5,
            "BACKUPSERVER_VSPHERE_UNANSWERED_SECONDS": self.UNANSWERED,
            "BACKUPSERVER_VSPHERE_ANSWER_SECONDS": self.ANSWER,
        }
        for patcher in (
            patch.object(vcenter, "env_int", side_effect=self.settings.__getitem__),
            patch.object(vcenter, "ANSWER_POLL_SECONDS", 0.05),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.vcenter = _FakeVCenter(self.certificate)
        self.addCleanup(self.vcenter.close)
        self.stopped = threading.Event()

    def _node(self, **options: object) -> vcenter.VCenterNode:
        return vcenter.VCenterNode("127.0.0.1", "administrator", "secret", port=self.vcenter.port, **options)

    def _stop_check(self) -> None:
        if self.stopped.is_set():
            raise _StopRequested("Session stop requested")

    def _unanswered_after(self, seconds: float) -> str:
        return f"^127.0.0.1:{self.vcenter.port} did not answer within {seconds:g}s$"

    def test_a_host_that_does_not_accept_the_connection_in_time_fails_at_once_naming_it(self) -> None:
        node = vcenter.VCenterNode("esx.local", "root", "secret")

        with (
            patch.object(vcenter.socket, "create_connection", side_effect=TimeoutError("timed out")) as probe,
            patch.object(vcenter, "SmartConnect") as smart_connect,
            self.assertRaisesRegex(TimeoutError, "^esx.local:443 did not answer within 5s$"),
        ):
            node.connect()

        self.assertEqual(probe.call_args.kwargs["timeout"], 5)
        smart_connect.assert_not_called()

    def test_a_host_that_accepts_the_connection_and_nothing_more_fails_the_sign_in(self) -> None:
        self.settings["BACKUPSERVER_VSPHERE_CONNECT_SECONDS"] = 0.3
        listener = socket.create_server(("127.0.0.1", 0))
        self.addCleanup(listener.close)
        node = self._node()
        node.port = listener.getsockname()[1]

        with self.assertRaisesRegex(TimeoutError, "did not answer within 0.3s$"):
            node.connect()

    def test_an_answered_session_signs_in_works_and_signs_out(self) -> None:
        with self._node() as node:
            self.assertEqual(node.get_service_type(), "VirtualCenter")
            self.assertTrue(node.get_thumbprint())
            self.assertEqual(node.server_time().year, 2026)
            (connection, _used), = node.si._stub.pool
            self.assertIsNone(connection.sock.gettimeout())
            if hasattr(socket, "TCP_USER_TIMEOUT"):
                self.assertEqual(connection.sock.getsockopt(socket.IPPROTO_TCP, socket.TCP_USER_TIMEOUT), 200)

        self.assertEqual(self.vcenter.requests[-1], "Logout")

    def test_every_request_of_the_sign_in_fails_when_its_answer_does_not_come(self) -> None:
        for request in ("versions", "RetrieveServiceContent", "Login"):
            with self.subTest(request=request):
                self.vcenter.silent = {request}
                node = self._node()

                with self.assertRaisesRegex(TimeoutError, self._unanswered_after(self.ANSWER)):
                    node.connect()

                self.assertEqual(self.vcenter.requests[-1], request)
                self.assertIsNone(node.si)

    def test_an_answer_that_takes_long_but_comes_in_time_is_waited_for(self) -> None:
        self.settings["BACKUPSERVER_VSPHERE_ANSWER_SECONDS"] = 10
        with self._node() as node:
            self.vcenter.delay = 2 * self.UNANSWERED
            self.assertEqual(node.server_time().year, 2026)

    def test_after_a_lost_answer_the_requests_of_the_session_wait_only_for_the_short_limit(self) -> None:
        silence = vcenter.HostSilence()
        with self._node(silence=silence) as node:
            self.vcenter.silent = {"CurrentTime", "versions"}
            with self.assertRaisesRegex(TimeoutError, self._unanswered_after(self.ANSWER)):
                node.server_time()
            with self.assertRaisesRegex(TimeoutError, self._unanswered_after(self.UNANSWERED)):
                node.server_time()

            # The cleanup of the session signs in anew
            with self.assertRaisesRegex(TimeoutError, self._unanswered_after(self.UNANSWERED)):
                self._node(silence=silence).connect()

    def test_a_host_that_answers_again_gets_the_long_limit_back(self) -> None:
        silence = vcenter.HostSilence()
        with self._node(silence=silence) as node:
            silence.noted = True
            node.touch_session()
            self.assertFalse(silence.noted)

            silence.noted = True
            with self._node(silence=silence):
                self.assertFalse(silence.noted)

    def test_a_stop_ends_a_request_that_is_not_answered(self) -> None:
        self.settings["BACKUPSERVER_VSPHERE_ANSWER_SECONDS"] = 60
        started = time.monotonic()
        with self._node(stop_check=self._stop_check) as node:
            self.vcenter.silent = {"CurrentTime"}
            threading.Timer(0.3, self.stopped.set).start()

            with self.assertRaises(_StopRequested):
                node.server_time()

        self.assertLess(time.monotonic() - started, 10)

    def test_a_stop_ends_a_sign_in_that_is_not_answered(self) -> None:
        self.settings["BACKUPSERVER_VSPHERE_ANSWER_SECONDS"] = 60
        self.stopped.set()
        for request in ("versions", "RetrieveServiceContent", "Login"):
            with self.subTest(request=request):
                self.vcenter.silent = {request}

                with self.assertRaises(_StopRequested):
                    self._node(stop_check=self._stop_check).connect()

    def test_a_connection_the_kernel_gave_up_names_the_host(self) -> None:
        with self._node() as node:
            lost = TimeoutError(errno.ETIMEDOUT, "Connection timed out")
            with patch.object(ssl.SSLSocket, "recv_into", side_effect=lost), self.assertRaisesRegex(
                TimeoutError, self._unanswered_after(self.UNANSWERED)
            ):
                node.server_time()


class EndpointNameTests(unittest.TestCase):
    def test_a_direct_esxi_host_is_named_as_one(self) -> None:
        self.assertEqual(vcenter_backup._endpoint_name("HostAgent"), "ESXi host")
        self.assertEqual(vcenter_backup._endpoint_name("VirtualCenter"), "vCenter")
        self.assertEqual(vcenter_backup._endpoint_name(""), "vCenter")

    def test_a_relocation_block_left_on_an_esxi_host_names_the_host(self) -> None:
        events: list[dict] = []
        task = {"id": "task-1", "hypervisor_id": "hv-esx"}
        record = {"metadata": {"host": "198.51.100.52"}}

        with patch.dict(vcenter_backup.HYPERVISORS, {"hv-esx": record}):
            vcenter_backup._access_lock_not_released(
                task, events.append, "web01", "vm-42", OSError(110, "Connection timed out"), "ESXi host"
            )

        warning = next(event["warning"]["message"] for event in events if "warning" in event)
        self.assertIn("ESXi host 198.51.100.52 cannot be reached ([Errno 110] Connection timed out)", warning)
        lock = next(event["access_lock"] for event in events if event.get("access_lock"))
        self.assertEqual(lock["endpoint"], "ESXi host")


if __name__ == "__main__":
    unittest.main()
