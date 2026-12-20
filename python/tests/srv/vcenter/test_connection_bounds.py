# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import http.client
import socket
import threading
import types
import unittest
from unittest.mock import MagicMock, patch

from python.srv.plugins.vcenter import vcenter, vcenter_backup


class _Listener:
    def __init__(self) -> None:
        self.server = socket.create_server(("127.0.0.1", 0))
        self.port = self.server.getsockname()[1]
        self.accepted: list[socket.socket] = []
        self.thread = threading.Thread(target=self._accept, daemon=True)
        self.thread.start()

    def _accept(self) -> None:
        try:
            connection, _address = self.server.accept()
            self.accepted.append(connection)
        except OSError:
            pass

    def close(self) -> None:
        for connection in self.accepted:
            connection.close()
        self.server.close()


def _settings(name: str) -> int:
    return {"BACKUPSERVER_VSPHERE_CONNECT_SECONDS": 20, "BACKUPSERVER_VSPHERE_UNANSWERED_SECONDS": 30}[name]


class ConnectionBoundsTests(unittest.TestCase):
    def setUp(self) -> None:
        patcher = patch.object(vcenter, "env_int", side_effect=_settings)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_a_host_that_does_not_accept_the_connection_in_time_fails_at_once_naming_it(self) -> None:
        node = vcenter.VCenterNode("esx.local", "root", "secret")

        with (
            patch.object(vcenter.socket, "create_connection", side_effect=TimeoutError("timed out")) as probe,
            patch.object(vcenter, "SmartConnect") as smart_connect,
            self.assertRaises(TimeoutError) as raised,
        ):
            node.connect()

        self.assertEqual(probe.call_args.kwargs["timeout"], 20)
        smart_connect.assert_not_called()
        self.assertEqual(str(raised.exception), "esx.local:443 did not answer within 20s")

    def test_the_login_keeps_its_own_pace_and_the_connections_after_it_wait_on_acknowledgements_only(self) -> None:
        pooled = MagicMock()
        pooled.sock.getpeercert.return_value = b"certificate"
        stub = types.SimpleNamespace(scheme=http.client.HTTPSConnection, schemeArgs={"timeout": 20, "context": "ctx"}, pool=[(pooled, 0.0)])
        node = vcenter.VCenterNode("esx.local", "root", "secret")

        with patch.object(vcenter.socket, "create_connection"), patch.object(
            vcenter, "SmartConnect", return_value=types.SimpleNamespace(_stub=stub)
        ) as smart_connect:
            node.connect()

        self.assertNotIn("httpConnectionTimeout", smart_connect.call_args.kwargs)
        self.assertIs(node.si, smart_connect.return_value)
        self.assertEqual(stub.schemeArgs, {"context": "ctx"})
        self.assertTrue(issubclass(stub.scheme, http.client.HTTPSConnection))
        pooled.sock.settimeout.assert_called_once_with(None)
        pooled.sock.setsockopt.assert_called_once_with(socket.IPPROTO_TCP, socket.TCP_USER_TIMEOUT, 30000)

    def test_a_session_that_cannot_be_bounded_is_logged_out_and_not_kept(self) -> None:
        node = vcenter.VCenterNode("esx.local", "root", "secret")
        si = types.SimpleNamespace(_stub=object())

        with (
            patch.object(vcenter.socket, "create_connection"),
            patch.object(vcenter, "SmartConnect", return_value=si),
            patch.object(vcenter, "_bound_waits", side_effect=OSError("bad socket")),
            patch.object(vcenter, "Disconnect") as disconnect,
            self.assertRaises(OSError),
        ):
            node.connect()

        disconnect.assert_called_once_with(si)
        self.assertIsNone(node.si)

    def test_a_new_api_connection_connects_within_the_limit_and_then_has_no_read_timeout(self) -> None:
        listener = _Listener()
        self.addCleanup(listener.close)
        bounded = vcenter._bounded_scheme(http.client.HTTPConnection, 20, 30)

        connection = bounded(host="127.0.0.1", port=listener.port)
        self.addCleanup(connection.close)
        self.assertEqual(connection.timeout, 20)
        connection.connect()

        self.assertIsNone(connection.sock.gettimeout())
        self.assertEqual(connection.sock.getsockopt(socket.IPPROTO_TCP, socket.TCP_USER_TIMEOUT), 30000)

    def test_a_stub_without_a_connection_class_is_left_as_it_is(self) -> None:
        stub = MagicMock()
        scheme = stub.scheme

        vcenter._bound_waits(stub, 20, 30)

        self.assertIs(stub.scheme, scheme)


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
