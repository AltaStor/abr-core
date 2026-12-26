# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import json
import unittest
from pathlib import Path
from unittest.mock import patch

from python.srv.core import mongo_db_wrapper
from python.srv.core.mongo_db_wrapper import HYPERVISORS, RESOURCES_BY_HV
from python.srv.plugins import build_hypervisor_plugin
from python.srv.plugins.pve import inventory as pve_inventory
from python.srv.plugins.pve.pve import PveError, PveNode
from python.srv.plugins.pve.pve_api import PveApiError, PveAuthError, PveUnreachableError
from python.srv.plugins.pve import setup as pve_setup
from python.srv.plugins.pve.node_helper import AptError, NodeHelperError, version_key
from python.srv.plugins.pve.setup import PveSetupError, install_failure
from python.srv.plugins.pve.ssh import (
    SshAuthError,
    SshError,
    SshHostKeyError,
    SshUnreachableError,
)
from python.srv.services import api_errors, discovery, inventory_management
from python.srv.services.engine import inventory_admin
from python.srv.services.engine import inventory_admin as engine_inventory_admin

PAYLOAD = {
    "name": "PVE-Cluster",
    "type": "proxmox-ve",
    "address": "pve1.example.com",
    "username": "root@pam",
    "password": "root-secret",
}


def _setup(token: str = "token-1", key: str = "PRIVATE KEY") -> dict:
    return {
        "pve": {
            "token_id": "abr@pve!altastor-x",
            "ssh_key": key,
            "ssh_port": 22,
            "nodes": [
                {"name": "node1", "address": "pve1.example.com", "host_keys": ["ssh-ed25519 AAAA1"]},
                {"name": "node2", "address": "pve2.example.com", "host_keys": ["ssh-ed25519 AAAA2"]},
            ],
            "certificates": ["CA"],
            "storage": "abr",
        },
        "token": token,
        "cluster_name": "cluster1",
        "nodes": ["node1", "node2"],
        "warnings": [],
    }


class FakeSetUp:
    """Stands in for set_up_cluster: checks the cluster is new as the real one does, before anything else."""

    def __init__(self, cluster: str = "cluster1", failure: Exception | None = None) -> None:
        self.cluster = cluster
        self.failure = failure
        self.calls: list[dict] = []

    def __call__(self, **options):
        self.calls.append(options)
        options["check_new"](self.cluster, ["node1", "node2"])
        if self.failure is not None:
            raise self.failure
        return _setup(token=f"token-{len(self.calls)}")


class RegistrationTests(unittest.TestCase):
    def setUp(self):
        HYPERVISORS.clear()
        RESOURCES_BY_HV.clear()
        self.addCleanup(HYPERVISORS.clear)
        self.addCleanup(RESOURCES_BY_HV.clear)
        self.set_up = FakeSetUp()
        self.enterContext(patch.object(pve_inventory, "set_up_cluster", self.set_up))
        self.enterContext(patch.object(pve_inventory, "package_path", return_value=None))
        self.enterContext(patch.object(inventory_admin, "AUTO_DISCOVER_ON_INVENTORY_ADD", False))

    def add(self, **changes) -> dict:
        return engine_inventory_admin.create_inventory_record({**PAYLOAD, **changes})

    def test_adding_sets_the_cluster_up_and_keeps_its_token_and_key_not_the_password(self):
        created = self.add()
        stored = HYPERVISORS[created["id"]]["metadata"]
        self.assertEqual(created["status"], "available")
        self.assertEqual(stored["credentials"], {"username": "root@pam", "password": None})
        self.assertEqual(
            (stored["token"], stored["pve"]["ssh_key"], stored["cluster_name"]),
            ("token-1", "PRIVATE KEY", "cluster1"),
        )
        self.assertEqual(
            (created["metadata"]["token"], created["metadata"]["pve"]["ssh_key"]), ("********", "********")
        )
        self.assertTrue(created["connection"]["token_present"])
        call = self.set_up.calls[0]
        self.assertEqual(
            (call["address"], call["root_password"], call["inventory_id"], call["previous"]),
            ("pve1.example.com", "root-secret", created["id"], None),
        )

    def test_only_root_with_a_password_and_no_token_can_add(self):
        for changes, message in (
            ({"username": "admin@pve"}, "added with root's password"),
            ({"password": ""}, "requires root's password"),
            ({"token": "abc"}, "takes no token"),
        ):
            with self.subTest(changes=changes), self.assertRaises(api_errors.ApiError) as raised:
                self.add(**changes)
            self.assertEqual(raised.exception.status_code, 422)
            self.assertIn(message, raised.exception.message)
        self.assertEqual(self.set_up.calls, [])

    def test_a_failed_setup_says_why_and_registers_nothing(self):
        self.set_up.failure = SshAuthError("root@pve1.example.com:22 refused this password: Authentication failed")
        with self.assertRaises(api_errors.ApiError) as raised:
            self.add()
        self.assertEqual((raised.exception.status_code, raised.exception.details["reason"]), (422, "auth"))
        self.assertIn("Give the root password of the node at pve1.example.com", raised.exception.message)
        self.set_up.failure = PveSetupError("apt could not install abr-pve-backup")
        with self.assertRaises(api_errors.ApiError) as raised:
            self.add()
        self.assertEqual(raised.exception.details["reason"], "setup")
        self.assertEqual(HYPERVISORS, {})

    def test_a_refused_add_names_the_service_and_the_port_that_failed(self):
        node_lost = PveSetupError("Node node2 at 192.0.2.18: SSH to 192.0.2.18:2222 cannot be reached: timed out")
        node_lost.__cause__ = SshUnreachableError("SSH to 192.0.2.18:2222 cannot be reached: timed out", port=2222)
        cases = (
            (SshUnreachableError("SSH to pve1.example.com:22 cannot be reached: [Errno 111] Connection refused", port=22), "ssh", 22),
            (PveUnreachableError("No node of the PVE cluster answers on port 8006 (pve1.example.com: timed out)"), "api", 8006),
            (node_lost, "ssh", 2222),
        )
        for failure, service, port in cases:
            with self.subTest(service=service, port=port):
                self.set_up.failure = failure
                with self.assertRaises(api_errors.ApiError) as raised:
                    self.add()

                self.assertEqual(raised.exception.message, str(failure))
                self.assertEqual(
                    (raised.exception.details["service"], raised.exception.details["port"]), (service, port)
                )
                self.assertEqual(HYPERVISORS, {})

    def test_a_setup_that_fails_on_a_reached_node_says_so_not_that_ssh_is_unreachable(self):
        locked = AptError("lock", "E: Unable to acquire the dpkg frontend lock (/var/lib/dpkg/lock-frontend)")
        installing = PveSetupError(
            install_failure("node2", "1.0.20", locked), node="node2", failure="package_install", apt="lock"
        )
        installing.__cause__ = locked
        # A first setup that fails takes back what it made and adds what it could not take back.
        taken_back = PveSetupError(f"{installing}. Remove abr-pve-backup from node node1 with apt-get purge")
        taken_back.__cause__ = installing
        missing = PveSetupError("Node node2 does not have the abr-pve-backup package", node="node2", failure="package_missing")
        cases = (
            (installing, {"node": "node2", "failure": "package_install", "apt": "lock"}),
            (taken_back, {"node": "node2", "failure": "package_install", "apt": "lock"}),
            (missing, {"node": "node2", "failure": "package_missing"}),
            (PveSetupError("pve1.example.com has no cluster root CA in /etc/pve/pve-root-ca.pem"), {}),
        )
        for failure, named in cases:
            with self.subTest(failure=str(failure)[:40]):
                self.set_up.failure = failure
                with self.assertRaises(api_errors.ApiError) as raised:
                    self.add()

                self.assertEqual((raised.exception.status_code, raised.exception.code), (422, "inventory_setup_failed"))
                self.assertEqual(raised.exception.message, str(failure))
                self.assertEqual(
                    raised.exception.details, {"address": "pve1.example.com", "reason": "setup", **named}
                )
                self.assertEqual(HYPERVISORS, {})

    def test_a_setup_again_that_fails_on_a_reached_node_says_so_and_changes_nothing(self):
        created = self.add()
        before = json.loads(json.dumps(HYPERVISORS[created["id"]]))
        locked = AptError("lock", "E: Unable to acquire the dpkg frontend lock (/var/lib/dpkg/lock-frontend)")
        self.set_up.failure = PveSetupError(
            install_failure("node2", "1.0.20", locked), node="node2", failure="package_install", apt="lock"
        )
        self.set_up.failure.__cause__ = locked
        with self.assertRaises(api_errors.ApiError) as raised:
            engine_inventory_admin.edit_inventory_record(created["id"], {"password": "root-secret"})

        self.assertEqual(raised.exception.code, "inventory_setup_failed")
        self.assertEqual(
            (raised.exception.details["node"], raised.exception.details["apt"]), ("node2", "lock")
        )
        self.assertNotIn("service", raised.exception.details)
        self.assertEqual(HYPERVISORS[created["id"]], before)

    def test_a_refused_add_names_both_ports_when_neither_answers(self):
        from python.srv.plugins.pve.setup import PortsUnreachableError

        self.set_up.failure = PortsUnreachableError(
            "SSH to pve1.example.com:22 cannot be reached: timed out. The API port 8006 on pve1.example.com does not "
            "answer either: timed out",
            port=22,
            ports=[("ssh", 22), ("api", 8006)],
        )
        with self.assertRaises(api_errors.ApiError) as raised:
            self.add()

        self.assertEqual(raised.exception.message, str(self.set_up.failure))
        details = raised.exception.details
        self.assertEqual((details["reason"], details["service"], details["port"]), ("unreachable", "ssh", 22))
        self.assertEqual(details["unreachable"], [{"service": "ssh", "port": 22}, {"service": "api", "port": 8006}])

    def test_a_refusal_of_one_port_lists_that_one_alone(self):
        for failure, listed in (
            (SshUnreachableError("SSH to pve1.example.com:22 cannot be reached: timed out", port=22), {"service": "ssh", "port": 22}),
            (PveUnreachableError("No node of the PVE cluster answers on port 8006 (pve1.example.com: timed out)"), {"service": "api", "port": 8006}),
        ):
            with self.subTest(service=listed["service"]):
                self.set_up.failure = failure
                with self.assertRaises(api_errors.ApiError) as raised:
                    self.add()

                self.assertEqual(raised.exception.details["unreachable"], [listed])

    def test_a_refusal_that_is_not_about_a_port_carries_no_list(self):
        self.set_up.failure = SshAuthError("root@pve1.example.com:22 refused this password: Authentication failed")
        with self.assertRaises(api_errors.ApiError) as raised:
            self.add()

        self.assertNotIn("unreachable", raised.exception.details)

    def test_an_ssh_failure_that_does_not_know_its_port_names_the_inventorys_ssh_port(self):
        created = self.add()
        HYPERVISORS[created["id"]]["metadata"]["pve"]["ssh_port"] = 2222
        for failure in (
            SshHostKeyError("The SSH host key of pve1.example.com (SHA256:x) is not the one AltaStor pinned for this node"),
            PveSetupError("Node node2 at pve2.example.com: SSH to pve2.example.com failed: Connection reset by peer"),
        ):
            if isinstance(failure, PveSetupError):
                failure.__cause__ = SshError("SSH to pve2.example.com failed: Connection reset by peer")
            with self.subTest(failure=type(failure).__name__):
                self.set_up.failure = failure
                with self.assertRaises(api_errors.ApiError) as raised:
                    engine_inventory_admin.edit_inventory_record(created["id"], {"password": "root-secret"})

                self.assertEqual((raised.exception.details["service"], raised.exception.details["port"]), ("ssh", 2222))

    def test_a_refused_edit_names_the_service_and_the_port_that_failed(self):
        created = self.add()
        self.set_up.failure = SshUnreachableError("SSH to pve1.example.com:22 cannot be reached: timed out", port=22)
        with self.assertRaises(api_errors.ApiError) as raised:
            engine_inventory_admin.edit_inventory_record(created["id"], {"password": "root-secret"})

        self.assertEqual((raised.exception.details["service"], raised.exception.details["port"]), ("ssh", 22))

    def test_a_cluster_registered_already_is_refused(self):
        first = self.add()
        with self.assertRaises(api_errors.ApiError) as raised:
            self.add(name="PVE-Again", address="pve2.example.com")
        self.assertEqual((raised.exception.status_code, raised.exception.code), (409, "inventory_already_registered"))
        self.assertIn(
            "Proxmox VE cluster 'cluster1' is already registered as inventory 'PVE-Cluster'",
            raised.exception.message,
        )
        self.assertEqual(raised.exception.details["existing_id"], first["id"])

    def test_a_single_node_registered_already_is_refused_by_its_name(self):
        self.set_up.cluster = None
        first = self.add()
        HYPERVISORS[first["id"]]["metadata"]["cluster_name"] = None
        with self.assertRaises(api_errors.ApiError) as raised:
            self.add(name="PVE-Again", address="pve2.example.com")
        self.assertIn("Proxmox VE node 'node1' is already registered", raised.exception.message)

    def test_a_hyperv_cluster_of_the_same_name_is_another_cluster(self):
        HYPERVISORS["hv"] = {
            "id": "hv",
            "name": "HV",
            "type": "hyper-v",
            "kind": "hyper-v",
            "metadata": {"cluster_name": "cluster1"},
        }
        self.assertEqual(self.add()["status"], "available")

    def test_editing_with_the_password_sets_the_cluster_up_again_with_the_same_key(self):
        created = self.add()
        edited = engine_inventory_admin.edit_inventory_record(created["id"], {"password": "root-secret"})
        stored = HYPERVISORS[created["id"]]["metadata"]
        self.assertEqual(
            (edited["status"], stored["token"], stored["credentials"]["password"]), ("available", "token-2", None)
        )
        self.assertEqual(self.set_up.calls[1]["previous"]["ssh_key"], "PRIVATE KEY")

    def test_editing_with_the_password_fails_when_the_setup_cannot_reach_the_node_and_changes_nothing(self):
        created = self.add()
        before = json.loads(json.dumps(HYPERVISORS[created["id"]]))
        node_lost = PveSetupError("Node node2 at 192.0.2.18: SSH to 192.0.2.18:22 failed: Error reading SSH protocol banner")
        node_lost.__cause__ = SshUnreachableError("SSH to 192.0.2.18:22 failed: Error reading SSH protocol banner", port=22)
        for failure, reason in (
            (SshUnreachableError("SSH to 192.0.2.17:22 failed: Error reading SSH protocol banner"), "unreachable"),
            (node_lost, "setup"),
        ):
            with self.subTest(reason=reason):
                self.set_up.failure = failure
                with self.assertRaises(api_errors.ApiError) as raised:
                    engine_inventory_admin.edit_inventory_record(created["id"], {"password": "root-secret", "description": "edited"})

                self.assertEqual(
                    (raised.exception.status_code, raised.exception.code, raised.exception.details["reason"]),
                    (422, "inventory_unreachable", reason),
                )
                self.assertEqual(raised.exception.message, f"{failure}. Inventory PVE-Cluster is left as it was")
                self.assertEqual(HYPERVISORS[created["id"]], before)

    def test_an_edit_whose_new_token_fails_its_check_says_so_and_keeps_the_new_token(self):
        created = self.add()
        revision = HYPERVISORS[created["id"]].get("connection_revision")
        cause = PveApiError("GET /nodes/node1/storage/abr-1/status: Connection refused", status=595)
        self.set_up.failure = PveSetupError(f"The check of the new API token failed: {cause}", setup=_setup("token-new"))
        self.set_up.failure.__cause__ = cause

        with self.assertRaises(api_errors.ApiError) as raised:
            engine_inventory_admin.edit_inventory_record(
                created["id"], {"password": "root-secret", "description": "edited"}
            )

        error = raised.exception
        self.assertEqual((error.status_code, error.code), (422, "inventory_unreachable"))
        self.assertEqual(error.details["service"], "api")
        self.assertEqual(
            error.message,
            f"{self.set_up.failure}. The cluster is set up again, and inventory PVE-Cluster is saved with the new API "
            "token and shown as unavailable. Once the cause is fixed, abr inventory test shows it as available again",
        )
        saved = HYPERVISORS[created["id"]]
        self.assertEqual((saved["status"], saved["status_error"]), ("unavailable", str(self.set_up.failure)))
        self.assertEqual((saved["metadata"]["token"], saved["description"]), ("token-new", "edited"))
        self.assertIsNone(saved["metadata"]["credentials"]["password"])
        self.assertNotEqual(saved.get("connection_revision"), revision)

        with patch.object(pve_inventory, "test_connection", return_value={"cluster": "cluster1", "computer": "node1"}):
            engine_inventory_admin.test_inventory(created["id"])
        self.assertEqual(HYPERVISORS[created["id"]]["status"], "available")

    def test_editing_with_the_password_does_not_swallow_an_unexpected_setup_failure(self):
        created = self.add()
        self.set_up.failure = RuntimeError("unexpected")
        with self.assertRaisesRegex(RuntimeError, "unexpected"):
            engine_inventory_admin.edit_inventory_record(created["id"], {"password": "root-secret"})
        self.assertEqual(HYPERVISORS[created["id"]]["metadata"]["token"], "token-1")

    def test_editing_without_the_password_records_a_failed_check_as_the_status(self):
        created = self.add()
        refused = pve_inventory.PveRegistrationError("root@pve1.example.com:22 refused AltaStor's SSH key", reason="auth")
        with patch.object(pve_inventory, "test_connection", side_effect=refused):
            edited = engine_inventory_admin.edit_inventory_record(created["id"], {"port": 8007})

        self.assertEqual((edited["status"], edited["status_error"]), ("unavailable", str(refused)))
        self.assertEqual(HYPERVISORS[created["id"]]["metadata"]["port"], 8007)

    def test_editing_without_the_password_checks_the_token_and_key(self):
        created = self.add()
        with patch.object(
            pve_inventory, "test_connection", return_value={"cluster": "cluster1", "computer": "node1"}
        ) as checked:
            edited = engine_inventory_admin.edit_inventory_record(created["id"], {"port": 8007})
        self.assertEqual((edited["status"], len(self.set_up.calls), checked.call_count), ("available", 1, 1))
        self.assertEqual(HYPERVISORS[created["id"]]["metadata"]["port"], 8007)

    def test_removing_takes_the_token_and_key_back_from_the_first_node_that_answers(self):
        created = self.add()
        reached: list[str] = []

        class Shell:
            def __init__(self, address, **options):
                self.address = address

            def __enter__(self):
                reached.append(self.address)
                if self.address == "pve1.example.com":
                    raise SshError("SSH to pve1.example.com:22 cannot be reached")
                return self

            def __exit__(self, *exc_info):
                pass

        with patch.object(pve_inventory, "NodeShell", Shell), patch.object(
            pve_inventory, "tear_down", return_value=["API token"]
        ) as torn:
            removed = engine_inventory_admin.remove_inventory_record(created["id"])
        self.assertEqual(removed, {"id": created["id"], "removed": True})
        self.assertEqual(reached, ["pve1.example.com", "pve2.example.com"])
        self.assertEqual(torn.call_args.args[1], created["id"])

    def test_removing_while_no_node_answers_says_what_to_remove_by_hand(self):
        created = self.add()
        with patch.object(pve_inventory, "NodeShell", side_effect=SshError("unreachable")):
            with self.assertLogs("python.srv.plugins.pve.inventory", "WARNING"):
                removed = engine_inventory_admin.remove_inventory_record(created["id"])
        self.assertTrue(removed["removed"])
        self.assertRegex(
            removed["warnings"][0], r"Remove the token abr@pve!altastor-\w+ and the root SSH key marked .* by hand"
        )
        self.assertEqual(HYPERVISORS, {})

    def test_the_plugin_of_a_pve_inventory_is_a_pve_node(self):
        created = self.add()
        node = build_hypervisor_plugin(HYPERVISORS[created["id"]])
        self.assertIsInstance(node, PveNode)
        self.assertEqual(node.access.api_addresses, ["pve1.example.com", "pve2.example.com"])


MEMBERS = {
    "nodename": "node1",
    "cluster": {"name": "cluster1", "nodes": 3, "quorate": 1},
    "nodelist": {
        "node1": {"id": 1, "online": 1, "ip": "pve1.example.com"},
        "node2": {"id": 2, "online": 1, "ip": "pve2.example.com"},
        "node3": {"id": 3, "online": 1, "ip": "pve3.example.com"},
    },
}


# What pmxcfs writes on a node that is not in a cluster.
SINGLE_NODE = json.dumps({"nodename": "node1", "version": 0})


class ClusterShell:
    """A node's /etc/pve as seen over SSH; refuses connections to the addresses given."""

    files: dict[str, str] = {}
    unreachable: set[str] = set()
    reached: list[str] = []

    def __init__(self, address, **options):
        self.address = address
        self.options = options

    def __enter__(self):
        ClusterShell.reached.append(self.address)
        if self.address in self.unreachable:
            raise SshError(f"SSH to {self.address}:22 cannot be reached")
        return self

    def __exit__(self, *exc_info):
        pass

    def read_file(self, path):
        text = self.files.get(path)
        return None if text is None else text.encode()

    @property
    def helper(self) -> "ClusterHelper":
        return ClusterHelper(self.files)


class ClusterHelper:
    """abr-node-helper on a node whose key runs it already, answering from the cluster's files. A node that is not in
    a cluster has no list of members, and a helper before 1.0.29 names no node then."""

    installed = "1.0.29"
    update_failure: Exception | None = None

    def __init__(self, files: dict[str, str]) -> None:
        self.files = files

    def version(self) -> dict:
        return {"helper": ClusterHelper.installed, "package": ClusterHelper.installed, "restricted": True}

    def update(self, text: bytes) -> str:
        if ClusterHelper.update_failure is not None:
            raise ClusterHelper.update_failure
        ClusterHelper.installed = pve_setup.helper_version(text)
        return ClusterHelper.installed

    def cluster_info(self) -> dict:
        members = json.loads(self.files.get("/etc/pve/.members") or "{}")
        names = sorted(members.get("nodelist") or {})
        if not names and version_key(ClusterHelper.installed) >= version_key("1.0.29"):
            names = [members["nodename"]]
        return {
            "members": self.files.get("/etc/pve/.members"),
            "root_ca": self.files.get("/etc/pve/pve-root-ca.pem"),
            "nodes": {
                name: {
                    "ssh_known_hosts": self.files.get(f"/etc/pve/nodes/{name}/ssh_known_hosts"),
                    "pveproxy_ssl_pem": self.files.get(f"/etc/pve/nodes/{name}/pveproxy-ssl.pem"),
                }
                for name in names
            },
            "host_keys": "",
        }


def _cluster_files(**changes) -> dict[str, str]:
    files = {
        "/etc/pve/.members": json.dumps(MEMBERS),
        "/etc/pve/pve-root-ca.pem": "CA",
        "/etc/pve/nodes/node1/ssh_known_hosts": "node1 ssh-ed25519 AAAA1\n",
        "/etc/pve/nodes/node2/ssh_known_hosts": "node2 ssh-ed25519 AAAA2\n",
        "/etc/pve/nodes/node3/ssh_known_hosts": "node3 ssh-rsa BBBB3\n",
    }
    files.update(changes)
    return files


class AccessRefreshTests(unittest.TestCase):
    def record(self) -> dict:
        setup = _setup()
        return {
            "id": "inv-1",
            "name": "PVE-Cluster",
            "kind": "proxmox-ve",
            "metadata": {"host": "pve1.example.com", "token": setup["token"], "pve": setup["pve"]},
        }

    def setUp(self) -> None:
        ClusterHelper.installed, ClusterHelper.update_failure = "1.0.29", None

    def refresh(self, record: dict, files: dict[str, str], unreachable=(), package: str | None = None) -> list[str]:
        """A rescan's refresh; package is the version of the node helper this appliance's package carries."""
        ClusterShell.files, ClusterShell.unreachable, ClusterShell.reached = files, set(unreachable), []
        path = Path(f"abr-pve-backup_{package}_amd64.deb") if package else None
        carried = f"our $VERSION = '{package}';\n".encode()
        with patch.object(pve_inventory, "NodeShell", ClusterShell), patch.object(
            pve_inventory, "package_path", return_value=path
        ), patch.object(pve_setup, "helper_from_package", return_value=carried):
            return pve_inventory.refresh_access(record)

    def single_node(self, certificates: list[str]) -> dict:
        """The inventory of node1 alone, which is not in a cluster."""
        record = self.record()
        record["metadata"]["pve"]["nodes"] = record["metadata"]["pve"]["nodes"][:1]
        record["metadata"]["pve"]["certificates"] = certificates
        return record

    def test_a_node_that_joined_is_added_with_the_keys_the_cluster_lists_for_it(self):
        record = self.record()
        changes = self.refresh(record, _cluster_files())
        self.assertEqual(changes, ["node node3 at pve3.example.com joined"])
        nodes = record["metadata"]["pve"]["nodes"]
        self.assertEqual(nodes[2], {"name": "node3", "address": "pve3.example.com", "host_keys": ["ssh-rsa BBBB3"]})
        self.assertEqual(nodes[0]["host_keys"], ["ssh-ed25519 AAAA1"])
        self.assertEqual(record["metadata"]["pve"]["token_id"], "abr@pve!altastor-x")

    def test_a_cluster_that_did_not_change_leaves_the_record_as_it_is(self):
        record = self.record()
        before = json.loads(json.dumps(record))
        two = {**MEMBERS, "nodelist": dict(list(MEMBERS["nodelist"].items())[:2])}
        changes = self.refresh(record, _cluster_files(**{"/etc/pve/.members": json.dumps(two)}))
        self.assertEqual((changes, record), ([], before))

    def test_renewed_certificates_and_a_node_that_left_are_taken_in(self):
        record = self.record()
        one = {**MEMBERS, "nodelist": {"node1": MEMBERS["nodelist"]["node1"]}}
        files = _cluster_files(
            **{"/etc/pve/.members": json.dumps(one), "/etc/pve/nodes/node1/pveproxy-ssl.pem": "OWN"}
        )
        changes = self.refresh(record, files)
        self.assertEqual(changes, ["node node2 left", "the API certificates changed"])
        self.assertEqual(record["metadata"]["pve"]["certificates"], ["CA", "OWN"])
        self.assertEqual([node["name"] for node in record["metadata"]["pve"]["nodes"]], ["node1"])

    def test_a_node_outside_a_cluster_keeps_the_certificate_of_its_own(self):
        record = self.single_node(["CA", "OWN"])
        before = json.loads(json.dumps(record))
        files = _cluster_files(**{"/etc/pve/.members": SINGLE_NODE, "/etc/pve/nodes/node1/pveproxy-ssl.pem": "OWN"})
        self.assertEqual((self.refresh(record, files), record), ([], before))

    def test_a_node_outside_a_cluster_has_its_new_certificate_taken_in(self):
        record = self.single_node(["CA"])
        files = _cluster_files(**{"/etc/pve/.members": SINGLE_NODE, "/etc/pve/nodes/node1/pveproxy-ssl.pem": "OWN"})
        self.assertEqual(self.refresh(record, files), ["the API certificates changed"])
        self.assertEqual(record["metadata"]["pve"]["certificates"], ["CA", "OWN"])
        self.assertEqual(
            record["metadata"]["pve"]["nodes"],
            [{"name": "node1", "address": "pve1.example.com", "host_keys": ["ssh-ed25519 AAAA1"]}],
        )

    def test_an_older_helper_is_replaced_before_it_is_asked(self):
        # A helper before 1.0.29 names no certificate of a node outside a cluster, so the rescan would drop it.
        ClusterHelper.installed = "1.0.28"
        record = self.single_node(["CA", "OWN"])
        before = json.loads(json.dumps(record))
        files = _cluster_files(**{"/etc/pve/.members": SINGLE_NODE, "/etc/pve/nodes/node1/pveproxy-ssl.pem": "OWN"})
        with self.assertLogs(pve_setup.logger, "INFO") as logged:
            changes = self.refresh(record, files, package="1.0.29+70.gabcdef0")
        self.assertEqual((changes, record), ([], before))
        self.assertEqual(ClusterHelper.installed, "1.0.29+70.gabcdef0")
        self.assertIn(
            "Replaced the node helper 1.0.28 in /etc/pve/priv/abr-node-helper by 1.0.29+70.gabcdef0 through "
            "pve1.example.com",
            logged.output[0],
        )

    def test_a_newer_helper_stays(self):
        ClusterHelper.installed = "1.0.30"
        self.refresh(self.record(), _cluster_files(), package="1.0.29+70.gabcdef0")
        self.assertEqual(ClusterHelper.installed, "1.0.30")

    def test_a_helper_that_cannot_be_replaced_answers_as_it_is(self):
        ClusterHelper.installed = "1.0.28"
        ClusterHelper.update_failure = NodeHelperError(
            "The node helper on pve1.example.com could not carry out update-helper: Permission denied"
        )
        record = self.record()
        with self.assertLogs(pve_inventory.logger, "WARNING") as logged:
            changes = self.refresh(record, _cluster_files(), package="1.0.29+70.gabcdef0")
        self.assertEqual(changes, ["node node3 at pve3.example.com joined"])
        self.assertIn(
            "Proxmox VE inventory PVE-Cluster: the node helper on pve1.example.com stays as it is: The node helper on "
            "pve1.example.com could not carry out update-helper: Permission denied",
            logged.output[0],
        )

    def test_the_next_pinned_node_answers_when_the_first_does_not(self):
        record = self.record()
        self.refresh(record, _cluster_files(), unreachable={"pve1.example.com"})
        self.assertEqual(ClusterShell.reached, ["pve1.example.com", "pve2.example.com"])

    def test_no_node_answering_says_so(self):
        ClusterShell.files, ClusterShell.unreachable = _cluster_files(), {"pve1.example.com", "pve2.example.com"}
        with patch.object(pve_inventory, "NodeShell", ClusterShell):
            with self.assertRaisesRegex(Exception, "No node of the cluster could tell its nodes and certificates"):
                pve_inventory.refresh_access(self.record())


class FakeHelper:
    def __init__(self, failure: BaseException | None) -> None:
        self.failure = failure

    def version(self):
        if self.failure is not None:
            raise self.failure
        return {"helper": "1.0"}


class FakeShell:
    def __init__(self, failure: BaseException | None) -> None:
        self.helper = FakeHelper(failure)


TOKEN_REFUSED = (
    "GET /cluster/resources: Authentication failed!. The PVE API refused AltaStor's API token: it was removed, "
    "expired or replaced"
)
SET_UP_AGAIN = ". Set the cluster up again with abr inventory edit --password and root's password"


class FakeNode:
    cluster_name = "cluster1"

    def __init__(
        self,
        config_read: bool = True,
        online: dict | None = None,
        failures: dict | None = None,
        api_failure: BaseException | None = None,
    ) -> None:
        self.config_read = config_read
        self.online = online if online is not None else {"node1": True}
        self.failures = failures or {}
        self.api_failure = api_failure
        self.asked: list[str] = []

    def identity(self):
        if self.api_failure is not None:
            raise self.api_failure
        return {"cluster": "cluster1", "computer": "node1"}

    def cluster_status(self):
        return [{"type": "cluster", "name": "cluster1"}] + [
            {"type": "node", "name": name, "online": int(up)} for name, up in self.online.items()
        ]

    def shell(self, name):
        self.asked.append(name)
        return FakeShell(self.failures.get(name))

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        pass

    def list_hosts(self):
        if self.api_failure is not None:
            raise self.api_failure
        return [
            {
                "name": "node1",
                "address": "pve1.example.com",
                "version": "9.2.26",
                "datastores": ["local-lvm"],
                "datastore_capacity": {},
                "networks": ["vmbr0"],
                "status": "connected",
            }
        ]

    def get_inventory(self):
        vm = {
            "vm_id": "9002",
            "name": "web",
            "power_state": "running",
            "num_cpu": 2,
            "memory_mb": 2048,
            "guest_os": "Linux",
            "host": "node1",
            "config_read": self.config_read,
        }
        disks = (
            [
                {
                    "external_id": "9002:scsi0",
                    "name": "scsi0",
                    "vm_id": "9002",
                    "capacity_gb": 32.0,
                    "datastore_path": "local-lvm:vm-9002-disk-0",
                }
            ]
            if self.config_read
            else []
        )
        return {"virtual_machines": [vm], "disks": disks, "network_adapters": []}


class DiscoveryTests(unittest.TestCase):
    RECORD = {
        "id": "inv-1",
        "name": "PVE-Cluster",
        "kind": "proxmox-ve",
        "endpoint": "pve1.example.com",
        "metadata": {"host": "pve1.example.com"},
    }

    def setUp(self):
        RESOURCES_BY_HV.clear()
        self.addCleanup(RESOURCES_BY_HV.clear)

    def resources(self, node: FakeNode) -> dict:
        with patch.object(PveNode, "from_record", return_value=node):
            items = discovery.build_pve_resources(self.RECORD)
        return {(item["resource_type"], item["external_id"]): item for item in items}

    def test_discovery_lists_the_cluster_its_nodes_and_vms_with_their_disks(self):
        found = self.resources(FakeNode())
        self.assertEqual(
            sorted(found),
            [
                ("cluster", "cluster1"),
                ("disk", "9002:scsi0"),
                ("host", "node1"),
                ("hypervisor", "inv-1"),
                ("virtual_machine", "9002"),
            ],
        )
        vm = found[("virtual_machine", "9002")]["payload"]
        self.assertEqual((vm["host_name"], vm["cluster_name"], vm["memory_mb"]), ("node1", "cluster1", 2048))
        self.assertEqual(found[("hypervisor", "inv-1")]["payload"]["inventory"], "proxmox-ve")

    def test_a_vm_whose_configuration_cannot_be_read_keeps_the_disks_found_last_time(self):
        RESOURCES_BY_HV["inv-1"] = {
            ("disk", "9002:scsi0"): {
                "resource_type": "disk",
                "external_id": "9002:scsi0",
                "name": "scsi0",
                "payload": {"vm_id": "9002"},
            },
            ("disk", "9100:scsi0"): {
                "resource_type": "disk",
                "external_id": "9100:scsi0",
                "name": "scsi0",
                "payload": {"vm_id": "9100"},
            },
        }
        found = self.resources(FakeNode(config_read=False))
        self.assertIn(("disk", "9002:scsi0"), found)
        self.assertNotIn(("disk", "9100:scsi0"), found)

    def test_discovery_saves_nodes_and_certificates_the_cluster_changed_first(self):
        def refresh(record):
            record["metadata"] = {**record["metadata"], "pve": {"nodes": ["three"]}}
            return ["node node3 at pve3.example.com joined"]

        record = dict(self.RECORD)
        mongo_db_wrapper.HYPERVISORS["inv-1"] = dict(self.RECORD)
        self.addCleanup(mongo_db_wrapper.HYPERVISORS.pop, "inv-1", None)
        with patch.object(pve_inventory, "refresh_access", refresh), patch.object(
            mongo_db_wrapper, "update_hypervisor_fields"
        ) as saved, patch.object(PveNode, "from_record", return_value=FakeNode()):
            discovery.build_pve_resources(record)
        saved.assert_called_once_with("inv-1", {"metadata": {"host": "pve1.example.com", "pve": {"nodes": ["three"]}}})

    def test_discovery_does_not_write_back_what_it_read_before_the_cluster_was_set_up_again(self):
        def refresh(record):
            mongo_db_wrapper.HYPERVISORS["inv-1"] = {**mongo_db_wrapper.HYPERVISORS["inv-1"], "connection_revision": "new"}
            record["metadata"] = {**record["metadata"], "pve": {"nodes": ["three"]}}
            return ["node node3 at pve3.example.com joined"]

        record = dict(self.RECORD)
        mongo_db_wrapper.HYPERVISORS["inv-1"] = dict(self.RECORD)
        self.addCleanup(mongo_db_wrapper.HYPERVISORS.pop, "inv-1", None)
        with patch.object(pve_inventory, "refresh_access", refresh), patch.object(
            mongo_db_wrapper, "update_hypervisor_fields"
        ) as saved, patch.object(PveNode, "from_record", return_value=FakeNode()):
            discovery.build_pve_resources(record)
        saved.assert_not_called()

    def test_discovery_goes_on_when_the_nodes_cannot_be_read_over_ssh(self):
        with patch.object(pve_inventory, "refresh_access", side_effect=SshError("unreachable")):
            with self.assertLogs("python.srv.services.discovery", "WARNING") as logged:
                found = self.resources(FakeNode())
        self.assertIn(("virtual_machine", "9002"), found)
        self.assertIn("could not read its nodes and certificates over SSH: unreachable", logged.output[0])

    def test_a_node_that_refuses_the_key_fails_the_discovery_naming_it_and_the_fix(self):
        node = FakeNode(
            online={"node1": True, "node2": True},
            failures={"node2": SshAuthError("root@pve2.example.com:22 refused AltaStor's SSH key: Authentication failed")},
        )
        with self.assertRaises(PveError) as raised, self.assertLogs("python.srv.services.discovery", "WARNING"):
            self.resources(node)

        self.assertEqual(
            str(raised.exception),
            "SSH to the cluster's nodes fails, so no backup or restore can run on them: node2: root@pve2.example.com:22 "
            "refused AltaStor's SSH key: Authentication failed. Set the cluster up again with abr inventory edit "
            "--password and root's password",
        )
        self.assertEqual(node.asked, ["node1", "node2"])

    def test_a_token_the_api_refuses_fails_the_discovery_naming_it_and_the_fix(self):
        node = FakeNode(api_failure=PveAuthError(TOKEN_REFUSED, status=401, path="/cluster/resources"))
        with self.assertRaises(PveError) as raised, self.assertLogs("python.srv.services.discovery", "WARNING"):
            self.resources(node)

        self.assertEqual(str(raised.exception), TOKEN_REFUSED + SET_UP_AGAIN)

    def test_a_token_the_api_refuses_fails_the_connection_test_naming_it_and_the_fix(self):
        node = FakeNode(api_failure=PveAuthError(TOKEN_REFUSED, status=401, path="/cluster/status"))
        with patch.object(PveNode, "from_record", return_value=node), self.assertRaises(pve_inventory.PveRegistrationError) as raised:
            pve_inventory.test_connection(self.RECORD)

        self.assertEqual((str(raised.exception), raised.exception.reason), (TOKEN_REFUSED + SET_UP_AGAIN, "auth"))

    def test_a_node_that_refuses_the_key_fails_the_connection_test_naming_it_and_the_fix(self):
        refused = "root@pve1.example.com:22 refused AltaStor's SSH key: Authentication failed"
        node = FakeNode(failures={"node1": SshAuthError(refused)})
        with patch.object(PveNode, "from_record", return_value=node), self.assertRaises(pve_inventory.PveRegistrationError) as raised:
            pve_inventory.test_connection(self.RECORD)

        self.assertEqual((str(raised.exception), raised.exception.reason), (refused + SET_UP_AGAIN, "auth"))

    def test_a_node_ssh_cannot_reach_fails_the_discovery_without_asking_for_the_password(self):
        node = FakeNode(failures={"node1": SshUnreachableError("SSH to pve1.example.com:22 cannot be reached: timed out")})
        with self.assertRaises(PveError) as raised, self.assertLogs("python.srv.services.discovery", "WARNING"):
            self.resources(node)

        self.assertTrue(str(raised.exception).endswith("node1: SSH to pve1.example.com:22 cannot be reached: timed out"))

    def test_a_node_the_cluster_reports_offline_is_not_asked(self):
        node = FakeNode(online={"node1": True, "node2": False}, failures={"node2": SshAuthError("refused")})

        found = self.resources(node)

        self.assertIn(("virtual_machine", "9002"), found)
        self.assertEqual(node.asked, ["node1"])

    def test_the_inventory_provider_rescans_through_this_discovery(self):
        provider = inventory_management.InventoryProviderRegistry.resolve({"type": "proxmox-ve"})
        with patch.object(inventory_management, "build_pve_resources", return_value=["resources"]) as built:
            self.assertEqual(provider.rescan(self.RECORD), ["resources"])
        built.assert_called_once_with(self.RECORD)


if __name__ == "__main__":
    unittest.main()
