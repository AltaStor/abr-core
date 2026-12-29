# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import json
import os
import shlex
import socket
import tempfile
import unittest

import httpx
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from python.srv.plugins.pve import inventory as pve_inventory
from python.srv.plugins.pve import setup
from python.srv.plugins.pve.setup import (
    PveSetupError,
    authorized_key_line,
    ensure_package,
    helper_mismatch,
    install_failure,
    known_host_keys,
    package_architecture,
    package_path,
    package_version,
    pve_major_version,
    restrict_key,
    set_up_cluster,
    tear_down,
    token_name,
    with_authorized_key,
    without_authorized_key,
)
from python.srv.plugins.pve.node_helper import (
    FORCED_COMMAND,
    HELPER_COMMAND,
    AptError,
    NodeHelperError,
    apt_failure,
    helper_from_package,
    helper_version,
    version_key,
)
from python.srv.plugins.pve.pve_api import PveApiError, PveAuthError, PveUnreachableError
from python.srv.plugins.pve.ssh import NodeShell, SshHandshakeError, SshUnreachableError, generate_key_pair
from python.tests.srv.pve.fake_helper import helper_text, make_package
from python.tests.srv.pve.fake_ssh import FakeSshNode, key_line

ROOT_KEYS = "ssh-rsa AAAAnode1 root@node1\nssh-rsa AAAAnode2 root@node2\n"


class FakeCluster:
    """The PVE commands the setup runs, answered from a small state: two nodes, both served by one fake SSH node."""

    def __init__(self, node: FakeSshNode) -> None:
        self.node = node
        self.version = "pve-manager/9.2.26/41a0e2e09b9e6f9d (running kernel: 7.0.14-28-pve)"
        self.roles: dict[str, str] = {"PVEAdmin": "..."}
        self.users = {"root@pam"}
        self.acl: list[tuple[str, str, str]] = []
        self.tokens: dict[str, str] = {}
        self.storages: dict[str, dict] = {}
        self.installed: str | None = None
        self.architecture = "amd64"
        self.apt_fails = False
        # What the helper answers about PVE's daemons after an install.
        self.reloaded: dict[str, list[str]] = {}
        self.remove_fails: bytes | None = None
        self.created_tokens = 0
        self.helper_calls: list[list[str]] = []
        root = node.root
        for folder in ("etc/pve/priv", "etc/pve/nodes/node1", "etc/pve/nodes/node2", "root/.ssh", "var/tmp"):
            (root / folder).mkdir(parents=True, exist_ok=True)
        (root / "etc/pve/priv/authorized_keys").write_text(ROOT_KEYS)
        (root / "etc/pve/pve-root-ca.pem").write_text("-----BEGIN CERTIFICATE-----\nCA\n-----END CERTIFICATE-----\n")
        host_key = key_line(node.host_keys[0])
        for name in ("node1", "node2"):
            (root / f"etc/pve/nodes/{name}/ssh_known_hosts").write_text(f"{name} {host_key}")
        node.handler = self.answer

    def answer(self, command: str, stdin: bytes):
        words = shlex.split(command)
        text = None
        if words[:3] == HELPER_COMMAND:
            return self.helper(words[3:], stdin)
        if words == ["pveversion"]:
            text = self.version
        elif words[:3] == ["pvesh", "get", "/cluster/status"]:
            text = json.dumps(
                [
                    {"type": "cluster", "name": "cluster1"},
                    {"type": "node", "name": "node1", "ip": "127.0.0.1", "online": 1, "local": 1},
                    {"type": "node", "name": "node2", "ip": "127.0.0.1", "online": 1, "local": 0},
                ]
            )
        elif words[:2] == ["printf", "%s"]:
            text = "127.0.0.1 51192 22"
        elif words[:2] == ["readlink", "-f"]:
            text = "/etc/pve/priv/authorized_keys"
        elif command.startswith("cat /etc/ssh/ssh_host_"):
            text = key_line(self.node.host_keys[0]) + " root@node1\n"
        elif words[:3] == ["pveum", "role", "list"]:
            text = json.dumps([{"roleid": role, "privs": privs} for role, privs in self.roles.items()])
        elif words[:3] in (["pveum", "role", "add"], ["pveum", "role", "modify"]):
            self.roles[words[3]] = words[5]
            text = ""
        elif words[:3] == ["pveum", "user", "list"]:
            text = json.dumps([{"userid": user} for user in sorted(self.users)])
        elif words[:3] == ["pveum", "user", "add"]:
            self.users.add(words[3])
            text = ""
        elif words[:3] == ["pveum", "user", "delete"]:
            # PVE drops the user's tokens and ACL entries with it.
            self.users.remove(words[3])
            self.tokens.clear()
            self.acl = [entry for entry in self.acl if entry[1] != words[3]]
            text = ""
        elif words[:3] == ["pveum", "role", "delete"]:
            self.roles.pop(words[3])
            text = ""
        elif words[:3] == ["pveum", "acl", "modify"]:
            self.acl.append((words[3], words[5], words[7]))
            text = ""
        elif words[:4] == ["pveum", "user", "token", "list"]:
            if words[4] not in self.users:
                return 2, b"", b"no such user ('abr@pve')\n"
            text = json.dumps([{"tokenid": name} for name in self.tokens])
        elif words[:4] == ["pveum", "user", "token", "remove"]:
            self.tokens.pop(words[5])
            text = ""
        elif words[:4] == ["pveum", "user", "token", "add"]:
            self.created_tokens += 1
            self.tokens[words[5]] = f"secret-{self.created_tokens}"
            text = json.dumps({"full-tokenid": f"{words[4]}!{words[5]}", "value": self.tokens[words[5]]})
        elif words[:1] == ["dpkg-query"]:
            if self.installed is None:
                return 1, b"", b"dpkg-query: no packages found matching abr-pve-backup\n"
            text = f"install ok installed {self.installed}"
        elif command.startswith("DEBIAN_FRONTEND=noninteractive apt-get install"):
            if self.apt_fails:
                return 100, b"", b"W: some warning\nE: Unable to locate package nbdkit\n"
            self.installed = package_version(Path(words[-1]))
            text = ""
        elif words[:3] == ["pvesh", "get", "/storage"]:
            text = json.dumps([{"storage": name, **options} for name, options in self.storages.items()])
        elif words[:2] == ["pvesm", "remove"]:
            self.storages.pop(words[2])
            text = ""
        elif words[:2] == ["pvesm", "add"]:
            self.storages[words[3]] = {"type": words[2], "content": words[5], "prune-backups": words[7]}
            text = ""
        elif words[:2] == ["pvesm", "set"]:
            options = self.storages[words[2]]
            for flag, value in zip(words[3::2], words[4::2]):
                if flag == "--content":
                    options["content"] = value
                elif flag == "--delete":
                    for option in value.split(","):
                        options.pop(option, None)
            text = ""
        if text is None:
            return None
        return 0, (text + ("\n" if text and not text.endswith("\n") else "")).encode(), b""

    def authorized_keys(self) -> str:
        return (self.node.root / "etc/pve/priv/authorized_keys").read_text()

    def helper(self, words: list[str], stdin: bytes):
        """abr-node-helper as the fake node runs it, over the fake cluster's state."""
        path = self.node.root / "etc/pve/priv/abr-node-helper"
        if not path.exists():
            return 2, b"", b'Can\'t open perl script "/etc/pve/priv/abr-node-helper": No such file or directory\n'
        self.helper_calls.append(words)
        command, arguments = words[0], words[1:]

        def read(name: str) -> str | None:
            file = self.node.root / name
            return file.read_text() if file.exists() else None

        if command == "version":
            answer = {
                "helper": helper_version(path.read_bytes()),
                "package": self.installed,
                "architecture": self.architecture,
                "restricted": 'command="' in self.authorized_keys(),
            }
        elif command == "update-helper":
            path.write_bytes(stdin)
            answer = {"helper": helper_version(stdin)}
        elif command == "package-status":
            current = self.installed is not None and version_key(self.installed) >= version_key(arguments[0])
            answer = {"installed": self.installed, "current": current}
        elif command == "install-package":
            if self.apt_fails:
                # The helper passes apt's output on to standard error and adds its own line last; apt_fails may be
                # that output.
                said = self.apt_fails if isinstance(self.apt_fails, bytes) else (
                    b"W: some warning\nE: Unable to locate package nbdkit\n"
                )
                said += b"abr-node-helper: apt-get could not install abr-pve-backup 0.2.0 (exit code 100)\n"
                return 1, b"", said
            package = self.node.root / "var/tmp/received.deb"
            package.write_bytes(stdin)
            self.installed = helper_version(helper_from_package(package))
            package.unlink()
            answer = {"installed": self.installed, **self.reloaded}
        elif command == "remove-package":
            if any(options.get("type") == "abr" for options in self.storages.values()):
                return 2, b"", b"abr-node-helper: the cluster has a storage of type abr in /etc/pve/storage.cfg\n"
            if self.remove_fails:
                return 1, b"", self.remove_fails + b"abr-node-helper: apt-get could not remove abr-pve-backup\n"
            removed = self.installed is not None
            self.installed = None
            answer = {"removed": removed, "dependencies": ["nbdkit", "nbd-client"] if removed else []}
        elif command == "cluster-info":
            answer = {
                "members": read("etc/pve/.members")
                or json.dumps({"nodelist": {"node1": {"ip": "127.0.0.1"}, "node2": {"ip": "127.0.0.1"}}}),
                "root_ca": read("etc/pve/pve-root-ca.pem"),
                "nodes": {
                    name: {
                        "ssh_known_hosts": read(f"etc/pve/nodes/{name}/ssh_known_hosts"),
                        "pveproxy_ssl_pem": read(f"etc/pve/nodes/{name}/pveproxy-ssl.pem"),
                    }
                    for name in ("node1", "node2")
                },
                "host_keys": key_line(self.node.host_keys[0]) + " root@node1\n",
            }
        elif command == "ensure-storage":
            added = arguments[0] not in self.storages
            self.storages.setdefault(arguments[0], {"type": "abr", "content": "backup", "prune-backups": "keep-all=1"})
            answer = {"storage": arguments[0], "added": added}
        elif command == "remove-storage":
            answer = {"removed": self.storages.pop(arguments[0], None) is not None}
        elif command == "remove-token":
            name = token_name(arguments[0])
            answer = {"removed": self.tokens.pop(name, None) is not None}
        elif command == "remove-key":
            current = self.authorized_keys()
            updated = without_authorized_key(current, arguments[0])
            (self.node.root / "etc/pve/priv/authorized_keys").write_text(updated)
            answer = {"removed": updated != current}
        else:
            return 2, b"", f"abr-node-helper: unknown command {command}\n".encode()
        return 0, (json.dumps(answer) + "\n").encode(), b""


class FakeApi:
    calls: list[tuple] = []

    def __init__(self, addresses, **options):
        self.addresses = addresses
        self.options = options

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        pass

    def get(self, path):
        FakeApi.calls.append((path, self.options["token_id"], self.options["token_secret"]))
        return {"active": 1}


class SetupTests(unittest.TestCase):
    def setUp(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.root = folder / "node"
        self.root.mkdir()
        self.node = FakeSshNode(self.root)
        self.addCleanup(self.node.close)
        self.cluster = FakeCluster(self.node)
        self.package = folder / "abr-pve-backup_0.2.0_amd64.deb"
        make_package(self.package, "0.2.0")
        FakeApi.calls = []
        self.enterContext(patch.object(setup, "PveApi", FakeApi))
        self.api_port = self.enterContext(patch.object(setup, "_api_problem", return_value=None))

    def set_up(self, previous=None, **options):
        messages: list[str] = []
        result = set_up_cluster(
            inventory_id="inv-1234-5678",
            inventory_name="PVE-Cluster",
            address="127.0.0.1",
            root_password="root-password",
            ssh_port=self.node.port,
            previous=previous,
            package=options.pop("package", self.package),
            progress=messages.append,
            **options,
        )
        return result, messages

    def test_a_first_setup_leaves_a_key_a_token_the_package_and_the_storage(self):
        result, messages = self.set_up()
        pve = result["pve"]
        self.assertEqual(
            (result["cluster_name"], result["nodes"], result["warnings"]),
            ("cluster1", ["node1", "node2"], []),
        )
        self.assertEqual((pve["token_id"], result["token"]), ("abr@pve!altastor-inv12345678", "secret-1"))
        lines = self.cluster.authorized_keys().splitlines()
        self.assertEqual(lines[:2], ROOT_KEYS.splitlines())
        self.assertEqual(
            lines[2].split(" ssh-ed25519 ")[0], f'from="127.0.0.1",restrict,command="{FORCED_COMMAND}"'
        )
        self.assertTrue(lines[2].endswith(" altastor-inventory:inv-1234-5678"))
        self.assertEqual((self.root / "etc/pve/priv/abr-node-helper").read_bytes(), helper_text("0.2.0"))
        self.assertIn("Wrote AltaStor's node helper 0.2.0 to /etc/pve/priv/abr-node-helper", messages)
        self.assertEqual(self.cluster.roles["AltaStorBackup"], ",".join(setup.PRIVILEGES))
        self.assertEqual(self.cluster.acl, [("/", "abr@pve", "AltaStorBackup")])
        self.assertEqual(self.cluster.installed, "0.2.0")
        self.assertEqual(
            self.cluster.storages, {"abr-inv12345678": {"type": "abr", "content": "backup", "prune-backups": "keep-all=1"}}
        )
        self.assertEqual(pve["storage"], "abr-inv12345678")
        self.assertEqual(pve["package_versions"], {"node1": "0.2.0", "node2": "0.2.0"})
        self.assertEqual([node["host_keys"] for node in pve["nodes"]], [[key_line(self.node.host_keys[0])]] * 2)
        self.assertEqual(len(pve["certificates"]), 1)
        self.assertEqual(
            FakeApi.calls,
            [
                ("/version", "abr@pve!altastor-inv12345678", "-"),
                ("/nodes/node1/storage/abr-inv12345678/status", "abr@pve!altastor-inv12345678", "secret-1"),
            ],
        )
        self.assertEqual(list((self.root / "var/tmp").iterdir()), [])
        self.assertIn("Installing abr-pve-backup 0.2.0 on node node1", messages)
        # The key from the setup opens the node, which must present the pinned host key, and reaches the helper.
        with NodeShell(
            "127.0.0.1", port=self.node.port, private_key=pve["ssh_key"], host_keys=pve["nodes"][0]["host_keys"]
        ) as shell:
            self.assertEqual(shell.helper.version()["helper"], "0.2.0")

    def test_setting_up_again_keeps_the_key_and_pins_and_replaces_the_token(self):
        first, _ = self.set_up()
        self.cluster.storages["abr-inv12345678"]["nodes"] = "node1"
        again, messages = self.set_up(previous=first["pve"])
        self.assertEqual(again["pve"]["ssh_key"], first["pve"]["ssh_key"])
        self.assertEqual(again["token"], "secret-2")
        self.assertEqual(list(self.cluster.tokens), ["altastor-inv12345678"])
        self.assertEqual(self.cluster.authorized_keys().count("altastor-inventory:inv-1234-5678"), 1)
        self.assertEqual(self.cluster.acl, [("/", "abr@pve", "AltaStorBackup")] * 2)
        self.assertNotIn("nodes", self.cluster.storages["abr-inv12345678"])
        self.assertIn("Changed: the abr-inv12345678 storage is available on every node", messages)
        self.assertFalse([message for message in messages if message.startswith("Installing")])

    def test_an_older_pve_is_refused_before_anything_changes(self):
        self.cluster.version = "pve-manager/8.4.1/2a5fa54a8503f96d (running kernel: 6.8.12-9-pve)"
        with self.assertRaisesRegex(PveSetupError, "runs Proxmox VE 8; AltaStor supports Proxmox VE 9"):
            self.set_up()
        self.assertEqual(self.cluster.authorized_keys(), ROOT_KEYS)
        self.assertFalse([command for command in self.node.commands if command.startswith("pveum")])

    def test_a_cluster_registered_already_is_refused_before_anything_changes(self):
        seen = []

        def refuse(cluster, nodes):
            seen.append((cluster, nodes))
            raise RuntimeError("registered already")

        with self.assertRaisesRegex(RuntimeError, "registered already"):
            self.set_up(check_new=refuse)
        self.assertEqual(seen, [("cluster1", ["node1", "node2"])])
        self.assertEqual(self.cluster.authorized_keys(), ROOT_KEYS)
        self.assertEqual(self.cluster.tokens, {})

    def test_a_failed_first_setup_takes_back_its_key_and_token(self):
        self.cluster.apt_fails = True
        with self.assertRaisesRegex(
            PveSetupError,
            "apt could not install abr-pve-backup 0.2.0 on node node1, since the node's package repositories do not "
            "offer what it depends on: E: Unable to locate package nbdkit",
        ):
            self.set_up()
        self.assertEqual(self.cluster.authorized_keys(), ROOT_KEYS)
        self.assertEqual(self.cluster.tokens, {})
        self.assertNotIn("abr", self.cluster.storages)

    def failing_on_node2(self, message: str):
        """Installs the package on the first node as the setup does, and fails on the second."""
        install = setup.ensure_package

        def ensuring(shell, node, package, progress=None, warn=None):
            if node == "node2":
                raise PveSetupError(message)
            return install(shell, node, package, progress, warn)

        self.enterContext(patch.object(setup, "ensure_package", ensuring))

    LOCK = (
        "apt could not install abr-pve-backup 0.2.0 on node node2, since another process held dpkg's lock for 5 "
        "minutes: E: Could not get lock /var/lib/dpkg/lock-frontend"
    )

    def test_a_first_setup_that_fails_on_the_second_node_removes_the_package_from_the_first(self):
        self.failing_on_node2(self.LOCK)

        with self.assertRaises(PveSetupError) as raised:
            self.set_up()

        self.assertEqual(str(raised.exception), self.LOCK)
        self.assertIsNone(self.cluster.installed)
        self.assertEqual(self.cluster.authorized_keys(), ROOT_KEYS)
        self.assertEqual(self.cluster.tokens, {})
        self.assertFalse((self.root / "etc/pve/priv/abr-node-helper").exists())
        calls = [words[0] for words in self.cluster.helper_calls]
        self.assertLess(calls.index("remove-package"), calls.index("remove-key"))

    def test_a_first_setup_that_fails_at_the_end_takes_back_everything_it_made(self):
        def refused(api, path):
            if path.startswith("/nodes/"):
                raise PveAuthError(f"GET {path}: invalid token value!", status=401, path=path)
            return {"active": 1}

        with patch.object(FakeApi, "get", refused):
            with self.assertRaisesRegex(PveSetupError, "The check of the new API token failed") as raised:
                self.set_up()

        self.assertIsNone(raised.exception.setup)
        self.assertIsNone(self.cluster.installed)
        self.assertEqual((self.cluster.storages, self.cluster.tokens), ({}, {}))
        self.assertEqual((self.cluster.users, self.cluster.acl), ({"root@pam"}, []))
        self.assertEqual(set(self.cluster.roles), {"PVEAdmin"})
        self.assertEqual(self.cluster.authorized_keys(), ROOT_KEYS)
        self.assertFalse((self.root / "etc/pve/priv/abr-node-helper").exists())

    def test_a_first_setup_that_fails_leaves_what_the_cluster_had_before(self):
        self.cluster.users.add("abr@pve")
        self.cluster.roles["AltaStorBackup"] = "old"
        self.cluster.installed = "0.1.0"
        (self.root / "etc/pve/priv/abr-node-helper").write_bytes(helper_text("0.3.0"))

        def refused(api, path):
            if path.startswith("/nodes/"):
                raise PveAuthError(f"GET {path}: invalid token value!", status=401, path=path)
            return {"active": 1}

        with patch.object(FakeApi, "get", refused), self.assertRaises(PveSetupError):
            self.set_up()

        self.assertEqual(self.cluster.installed, "0.2.0")
        self.assertEqual(self.cluster.users, {"root@pam", "abr@pve"})
        self.assertIn("AltaStorBackup", self.cluster.roles)
        self.assertEqual((self.root / "etc/pve/priv/abr-node-helper").read_bytes(), helper_text("0.3.0"))
        self.assertFalse([words for words in self.cluster.helper_calls if words[0] == "remove-package"])

    def test_a_package_the_cluster_needs_for_its_storage_stays_after_a_failed_first_setup(self):
        self.cluster.storages["abr"] = {"type": "abr", "content": "backup"}
        self.failing_on_node2(self.LOCK)

        with self.assertRaises(PveSetupError) as raised:
            self.set_up()

        self.assertEqual(str(raised.exception), self.LOCK)
        self.assertEqual(self.cluster.installed, "0.2.0")
        self.assertIn("abr", self.cluster.storages)
        self.assertFalse([words for words in self.cluster.helper_calls if words[0] == "remove-package"])

    def test_what_a_failed_first_setup_could_not_take_back_is_named_in_its_error(self):
        self.failing_on_node2(self.LOCK)
        self.cluster.remove_fails = b"E: Could not get lock /var/lib/dpkg/lock-frontend. It is held by process 4242\n"

        with self.assertRaises(PveSetupError) as raised:
            self.set_up()

        self.assertEqual(
            str(raised.exception),
            f"{self.LOCK}. The setup could not take back all it made: abr-pve-backup on node node1 stays "
            "(E: Could not get lock /var/lib/dpkg/lock-frontend. It is held by process 4242); remove it there with: "
            "apt-get purge abr-pve-backup",
        )
        self.assertEqual(self.cluster.installed, "0.2.0")
        # The key, which the removal went through, and the rest are taken back all the same.
        self.assertEqual(self.cluster.authorized_keys(), ROOT_KEYS)

    def test_a_node_that_cannot_reach_its_repositories_says_so_with_apts_cause(self):
        self.cluster.apt_fails = APT_UNREACHABLE.encode()
        with self.assertRaises(PveSetupError) as raised:
            self.set_up()
        self.assertIn(
            "on node node1, since the node could not reach its package repositories: E: Failed to fetch "
            "http://deb.debian.org/debian/pool/main/n/nbd/nbd-client_3.26.1-6.1_amd64.deb  Unable to connect to "
            "127.0.0.1:9. Its dependencies",
            str(raised.exception),
        )
        self.assertNotIn("Unable to fetch some archives", str(raised.exception))

    def test_a_failed_setup_again_keeps_what_worked_before(self):
        first, _ = self.set_up()
        tokens = dict(self.cluster.tokens)
        self.cluster.installed = "0.1.0"
        self.cluster.apt_fails = True
        with self.assertRaises(PveSetupError):
            self.set_up(previous=first["pve"])
        self.assertIn("altastor-inventory:inv-1234-5678", self.cluster.authorized_keys())
        self.assertEqual(self.cluster.tokens, tokens)
        self.assertEqual(self.cluster.installed, "0.1.0")
        self.assertFalse([words for words in self.cluster.helper_calls if words[0] == "remove-package"])

    def dropping(self, drops: int, failure: type[SshUnreachableError] = SshHandshakeError, message: str = "Error reading SSH protocol banner"):
        clock = [0.0]
        waits: list[float] = []
        connect = NodeShell.connect
        left = [drops]

        def connecting(shell):
            if left[0] > 0:
                left[0] -= 1
                text = f"SSH to {shell.address}:{shell.port} failed: {message}"
                raise failure(text, dropped=True) if failure is SshHandshakeError else failure(text)
            connect(shell)

        def sleeping(seconds):
            waits.append(seconds)
            clock[0] += seconds

        self.enterContext(patch.object(NodeShell, "connect", connecting))
        self.enterContext(patch.object(setup, "time", SimpleNamespace(sleep=sleeping, monotonic=lambda: clock[0])))
        return waits

    def test_a_node_that_drops_the_handshake_for_a_while_is_set_up_once_it_lets_the_server_in(self):
        waits = self.dropping(3)

        result, messages = self.set_up()

        self.assertEqual((result["nodes"], waits), (["node1", "node2"], [5.0, 5.0, 5.0]))
        self.assertIn(
            f"SSH to 127.0.0.1:{self.node.port} failed: Error reading SSH protocol banner; trying again in 5 s, since "
            "sshd holds back an address that failed to log in a few times for a while",
            messages,
        )

    def test_a_node_that_keeps_dropping_the_handshake_fails_the_setup_after_the_retries_without_changes(self):
        waits = self.dropping(100)

        with self.assertRaisesRegex(SshHandshakeError, "Error reading SSH protocol banner"):
            self.set_up()

        self.assertEqual(waits, [5.0] * 9)
        self.assertEqual((self.cluster.authorized_keys(), self.cluster.tokens), (ROOT_KEYS, {}))

    def test_a_node_that_cannot_be_reached_is_not_tried_again(self):
        waits = self.dropping(1, SshUnreachableError)

        with self.assertRaises(SshUnreachableError):
            self.set_up()

        self.assertEqual(waits, [])

    def test_a_handshake_that_fails_for_good_is_not_tried_again(self):
        clock = [0.0]
        waits: list[float] = []

        def refusing(shell):
            raise SshHandshakeError(f"SSH to {shell.address}:{shell.port} failed: Incompatible ssh peer (no acceptable host key)")

        self.enterContext(patch.object(NodeShell, "connect", refusing))
        self.enterContext(patch.object(setup, "time", SimpleNamespace(sleep=waits.append, monotonic=lambda: clock[0])))
        with self.assertRaisesRegex(SshHandshakeError, "Incompatible ssh peer"):
            self.set_up()

        self.assertEqual(waits, [])

    def test_an_api_port_the_node_does_not_answer_on_is_refused_before_signing_in(self):
        self.api_port.return_value = "connection refused"

        with self.assertRaises(PveUnreachableError) as caught:
            self.set_up()

        self.assertEqual(
            str(caught.exception),
            "The Proxmox VE API on port 8006 of 127.0.0.1 does not answer: connection refused; AltaStor did not sign "
            "in over SSH and nothing on the node was changed",
        )
        self.api_port.assert_called_once_with("127.0.0.1", setup.DEFAULT_PORT)
        self.assertEqual(self.node.commands, [])
        self.assertEqual(self.cluster.authorized_keys(), ROOT_KEYS)
        self.assertFalse((self.root / "etc/pve/priv/abr-node-helper").exists())
        self.assertIsNone(self.cluster.installed)

    def test_the_api_port_of_the_inventory_is_asked_at_the_given_address(self):
        self.set_up(api_port=8443)

        self.api_port.assert_called_once_with("127.0.0.1", 8443)

    def test_an_api_that_cannot_be_reached_while_setting_up_again_keeps_the_token(self):
        first, _ = self.set_up()
        tokens = dict(self.cluster.tokens)

        def unreachable(api, path):
            raise PveUnreachableError(f"The PVE API cannot be reached for GET {path}: 127.0.0.1: connection refused", path=path)

        with patch.object(FakeApi, "get", unreachable), self.assertRaisesRegex(
            PveSetupError,
            "^No new API token was created, since the node at 127.0.0.1 does not answer .*connection refused$",
        ):
            self.set_up(previous=first["pve"])

        self.assertEqual(self.cluster.tokens, tokens)

    def test_another_node_that_answers_does_not_vouch_for_the_one_the_token_is_tried_on(self):
        first, _ = self.set_up()
        tokens = dict(self.cluster.tokens)
        # The address of the setup and the nodes' own addresses, of which only node2's answers.
        first["pve"]["nodes"][1]["address"] = "192.0.2.12"

        class OneNodeDown(FakeApi):
            def get(self, path):
                addresses = self.addresses if isinstance(self.addresses, list) else [self.addresses]
                if all(address == "127.0.0.1" for address in addresses):
                    raise PveUnreachableError("127.0.0.1: [Errno 111] Connection refused", path=path)
                return super().get(path)

        def cluster(shell, address):
            return "cluster1", [
                {"name": "node1", "address": "127.0.0.1", "online": True, "local": True},
                {"name": "node2", "address": "192.0.2.12", "online": False, "local": False},
            ]

        with (
            patch.object(setup, "PveApi", OneNodeDown),
            patch.object(setup, "_cluster", cluster),
            self.assertRaisesRegex(
                PveSetupError,
                "^No new API token was created, since the node at 127.0.0.1 does not answer .*Connection refused$",
            ) as raised,
        ):
            self.set_up(previous=first["pve"])

        self.assertEqual(self.cluster.tokens, tokens)
        self.assertIsNone(raised.exception.setup)

    def test_an_api_that_answers_with_a_server_error_keeps_the_token(self):
        first, _ = self.set_up()
        tokens = dict(self.cluster.tokens)
        busy = PveApiError("GET /version: proxy timeout", status=504, path="/version")

        with patch.object(FakeApi, "get", side_effect=busy), self.assertRaisesRegex(
            PveSetupError, "^No new API token was created, .*proxy timeout$"
        ):
            self.set_up(previous=first["pve"])

        self.assertEqual(self.cluster.tokens, tokens)

    def test_a_setup_again_whose_new_token_fails_its_check_hands_the_new_token_over(self):
        first, _ = self.set_up()

        def stopped(api, path):
            if path.startswith("/nodes/"):
                raise PveApiError(f"GET {path}: Connection refused", status=595, path=path)
            return {"active": 1}

        with patch.object(FakeApi, "get", stopped), self.assertRaisesRegex(
            PveSetupError, "The check of the new API token failed: GET /nodes/node1/storage/.*: Connection refused"
        ) as raised:
            self.set_up(previous=first["pve"])

        kept = raised.exception.setup
        self.assertEqual((kept["token"], self.cluster.tokens), ("secret-2", {"altastor-inv12345678": "secret-2"}))
        self.assertEqual(kept["pve"]["ssh_key"], first["pve"]["ssh_key"])
        self.assertEqual((kept["cluster_name"], kept["nodes"]), ("cluster1", ["node1", "node2"]))

    def test_an_install_says_which_of_the_nodes_daemons_it_started_again(self):
        self.cluster.reloaded = {"started_services": ["pvestatd", "pveproxy"]}

        _result, messages = self.set_up()

        self.assertIn(
            "Started pvestatd and pveproxy again on node node1, stopped by the reload of Proxmox VE's services that "
            "follows the install",
            messages,
        )

    def test_a_node_whose_api_does_not_start_again_after_the_install_fails_the_setup_with_the_token_kept(self):
        first, _ = self.set_up()
        tokens = dict(self.cluster.tokens)
        self.cluster.installed = "0.1.0"
        self.cluster.reloaded = {"stopped_services": ["pveproxy"]}

        with self.assertRaises(PveSetupError) as raised:
            self.set_up(previous=first["pve"])

        self.assertEqual((raised.exception.node, raised.exception.failure), ("node1", "api_stopped"))
        self.assertEqual(
            str(raised.exception),
            "pveproxy on node node1 stopped in the reload of Proxmox VE's services that follows the install of "
            "abr-pve-backup, and does not start again. See journalctl -u pveproxy on the node, and start it with: "
            "systemctl start pveproxy",
        )
        self.assertEqual(self.cluster.tokens, tokens)

    def test_a_stopped_daemon_the_api_does_not_need_is_named_and_fails_nothing(self):
        self.cluster.reloaded = {"stopped_services": ["pvestatd"]}

        result, messages = self.set_up()

        self.assertEqual(result["token"], "secret-1")
        self.assertTrue([text for text in messages if text.startswith("pvestatd on node node1 stopped in the reload")])

    def test_an_api_that_refuses_the_probe_is_an_api_that_answers(self):
        def refused(api, path):
            if path == "/version":
                raise PveAuthError(f"GET {path}: invalid token value!", status=401, path=path)
            FakeApi.calls.append((path, api.options["token_id"], api.options["token_secret"]))
            return {"active": 1}

        with patch.object(FakeApi, "get", refused):
            result, _messages = self.set_up()

        self.assertEqual(result["token"], "secret-1")

    def test_a_node_that_cannot_be_reached_while_setting_up_again_keeps_the_token(self):
        first, _ = self.set_up()
        tokens = dict(self.cluster.tokens)
        connect = NodeShell.connect

        def connecting(shell):
            if shell._private_key:
                raise SshUnreachableError(f"SSH to {shell.address}:{shell.port} cannot be reached: timed out")
            connect(shell)

        with patch.object(NodeShell, "connect", connecting), self.assertRaisesRegex(PveSetupError, "Node node1 at 127.0.0.1"):
            self.set_up(previous=first["pve"])

        self.assertEqual(self.cluster.tokens, tokens)

    def test_a_storage_of_another_type_with_the_servers_name_is_refused(self):
        self.cluster.storages["abr-inv12345678"] = {"type": "dir", "content": "backup"}
        with self.assertRaisesRegex(PveSetupError, "has a storage named abr-inv12345678 of type dir"):
            self.set_up()

    def test_a_setup_leaves_the_shared_storage_of_earlier_servers_as_it_is(self):
        self.cluster.storages["abr"] = {"type": "abr", "content": "backup", "nodes": "node1"}
        result, _ = self.set_up()
        self.assertEqual(self.cluster.storages["abr"], {"type": "abr", "content": "backup", "nodes": "node1"})
        self.assertEqual(result["pve"]["storage"], "abr-inv12345678")

    def test_each_server_has_a_storage_named_after_its_inventory(self):
        self.assertEqual(setup.storage_name("inv-1234-5678"), "abr-inv12345678")
        self.assertEqual(setup.storage_name("6C108B86-6283-408d"), "abr-6c108b866283")

    def test_a_node_with_the_package_and_no_package_here_is_enough(self):
        self.cluster.installed = "0.3.0"
        (self.root / "usr/lib/abr").mkdir(parents=True)
        (self.root / "usr/lib/abr/abr-node-helper").write_bytes(helper_text("0.3.0"))
        result, messages = self.set_up(package=None)
        self.assertEqual(result["pve"]["package_versions"], {"node1": "0.3.0", "node2": "0.3.0"})
        self.assertIn("Wrote AltaStor's node helper 0.3.0 to /etc/pve/priv/abr-node-helper", messages)

    def test_a_node_without_the_package_and_no_package_here_fails(self):
        with self.assertRaisesRegex(
            PveSetupError, "127.0.0.1 has no abr-pve-backup package, and this backup server has none either"
        ):
            self.set_up(package=None)
        self.assertEqual(self.cluster.authorized_keys(), ROOT_KEYS)

    def test_tearing_down_removes_the_inventorys_token_and_key_only(self):
        result, _ = self.set_up()
        self.cluster.tokens["altastor-other"] = "x"
        with NodeShell(
            "127.0.0.1",
            port=self.node.port,
            private_key=result["pve"]["ssh_key"],
            host_keys=result["pve"]["nodes"][0]["host_keys"],
        ) as shell:
            removed = tear_down(shell, "inv-1234-5678", result["pve"]["storage"])
        self.assertEqual(
            removed,
            ["storage abr-inv12345678", "API token abr@pve!altastor-inv12345678", "SSH key in /etc/pve/priv/authorized_keys"],
        )
        self.assertEqual(self.cluster.storages, {})
        self.assertEqual(list(self.cluster.tokens), ["altastor-other"])
        self.assertEqual(self.cluster.authorized_keys(), ROOT_KEYS)

    def test_a_newer_package_on_a_node_stays(self):
        self.cluster.installed = "0.3.0"
        (self.root / "etc/pve/priv/abr-node-helper").write_bytes(helper_text("0.3.0"))
        with NodeShell("127.0.0.1", port=self.node.port, password="root-password") as shell:
            self.assertEqual(ensure_package(shell, "node1", self.package), "0.3.0")
        self.assertFalse([words for words in self.cluster.helper_calls if words[0] in ("install-package", "update-helper")])
        self.assertEqual((self.root / "etc/pve/priv/abr-node-helper").read_bytes(), helper_text("0.3.0"))

    def test_a_newer_helper_of_another_build_stays_and_is_warned_of(self):
        # Another appliance with a newer build put its helper in /etc/pve; the node still has this one's package.
        self.cluster.installed = "0.2.0"
        (self.root / "etc/pve/priv/abr-node-helper").write_bytes(helper_text("0.3.0"))
        warnings: list[str] = []
        with NodeShell("127.0.0.1", port=self.node.port, password="root-password") as shell:
            self.assertEqual(ensure_package(shell, "node1", self.package, warn=warnings.append), "0.2.0")
        self.assertEqual((self.root / "etc/pve/priv/abr-node-helper").read_bytes(), helper_text("0.3.0"))
        self.assertEqual(warnings, [helper_mismatch("node1", "0.3.0", "0.2.0")])

    def test_a_helper_and_a_package_of_one_build_give_no_warning(self):
        self.cluster.installed = "0.1.0"
        (self.root / "etc/pve/priv/abr-node-helper").write_bytes(helper_text("0.1.0"))
        warnings: list[str] = []
        with NodeShell("127.0.0.1", port=self.node.port, password="root-password") as shell:
            self.assertEqual(ensure_package(shell, "node1", self.package, warn=warnings.append), "0.2.0")
        self.assertEqual(warnings, [])

    def test_a_setup_names_a_newer_helper_it_keeps_on_each_node(self):
        (self.root / "etc/pve/priv/abr-node-helper").write_bytes(helper_text("0.3.0"))
        result, _messages = self.set_up()
        self.assertEqual(
            result["warnings"], [helper_mismatch("node1", "0.3.0", "0.2.0"), helper_mismatch("node2", "0.3.0", "0.2.0")]
        )

    def test_a_newer_package_brings_its_helper_to_the_cluster(self):
        self.cluster.installed = "0.1.0"
        (self.root / "etc/pve/priv/abr-node-helper").write_bytes(helper_text("0.1.0"))
        with NodeShell("127.0.0.1", port=self.node.port, password="root-password") as shell:
            self.assertEqual(ensure_package(shell, "node1", self.package), "0.2.0")
        self.assertEqual([words[0] for words in self.cluster.helper_calls if words[0] != "version"],
                         ["update-helper", "package-status", "install-package"])
        self.assertEqual((self.root / "etc/pve/priv/abr-node-helper").read_bytes(), helper_text("0.2.0"))

    def appliance(self, *packages: tuple[str, str]):
        """Patches the appliance's tools/abr-pve-backup/ to hold the given packages, as (file name, version)."""
        root = self.package.parent / "appliance"
        folder = root / "tools/abr-pve-backup"
        folder.mkdir(parents=True)
        for name, version in packages:
            make_package(folder / name, version)
        self.enterContext(patch.object(setup, "APP_ROOT", root))
        self.enterContext(patch.object(setup, "REPO_ROOT", root))
        self.enterContext(patch.dict("os.environ", {"ALTASTOR_PVE_PACKAGE_PATH": ""}))
        return folder

    def test_a_node_gets_the_package_of_its_architecture(self):
        # The packages of every architecture lie side by side; the one handed in serves for the helper.
        folder = self.appliance(("abr-pve-backup_0.2.0_amd64.deb", "0.2.0"), ("abr-pve-backup_0.2.1_arm64.deb", "0.2.1"))
        (self.root / "etc/pve/priv/abr-node-helper").write_bytes(helper_text("0.1.0"))
        self.cluster.architecture = "arm64"
        with NodeShell("127.0.0.1", port=self.node.port, password="root-password") as shell:
            self.assertEqual(ensure_package(shell, "node1", folder / "abr-pve-backup_0.2.0_amd64.deb"), "0.2.1")
        self.assertEqual(self.cluster.installed, "0.2.1")

    def test_a_node_of_an_architecture_without_a_package_is_refused(self):
        self.appliance(("abr-pve-backup_0.2.0_amd64.deb", "0.2.0"))
        (self.root / "etc/pve/priv/abr-node-helper").write_bytes(helper_text("0.1.0"))
        self.cluster.architecture = "arm64"
        with NodeShell("127.0.0.1", port=self.node.port, password="root-password") as shell:
            with self.assertRaisesRegex(PveSetupError, "Node node1 is arm64, .* not support Proxmox VE on arm64"):
                ensure_package(shell, "node1", self.package)
        self.assertNotIn("install-package", [words[0] for words in self.cluster.helper_calls])

    def test_a_node_of_another_architecture_keeps_the_package_it_has(self):
        self.appliance(("abr-pve-backup_0.2.0_amd64.deb", "0.2.0"))
        (self.root / "etc/pve/priv/abr-node-helper").write_bytes(helper_text("0.1.0"))
        self.cluster.installed = "0.1.5"
        self.cluster.architecture = "arm64"
        with NodeShell("127.0.0.1", port=self.node.port, password="root-password") as shell:
            self.assertEqual(ensure_package(shell, "node1", self.package), "0.1.5")
        self.assertNotIn("install-package", [words[0] for words in self.cluster.helper_calls])

    def test_a_key_from_before_the_helper_is_moved_onto_it(self):
        private, public = generate_key_pair("")
        old = f'from="127.0.0.1",restrict {public} altastor-inventory:inv-1234-5678\n'
        (self.root / "etc/pve/priv/authorized_keys").write_text(ROOT_KEYS + old)
        with NodeShell("127.0.0.1", port=self.node.port, private_key=private) as shell:
            moved = restrict_key(
                shell, ssh_key=private, source="127.0.0.1", inventory_id="inv-1234-5678", package=self.package
            )
            again = restrict_key(
                shell, ssh_key=private, source="127.0.0.1", inventory_id="inv-1234-5678", package=self.package
            )
        self.assertEqual((moved, again), (True, False))
        lines = self.cluster.authorized_keys().splitlines()
        self.assertEqual(lines[:2], ROOT_KEYS.splitlines())
        self.assertEqual(lines[2], authorized_key_line(private, "127.0.0.1", "inv-1234-5678"))
        self.assertEqual((self.root / "etc/pve/priv/abr-node-helper").read_bytes(), helper_text("0.2.0"))


def _unreachable(message: str, cause: BaseException | None) -> SshUnreachableError:
    error = SshUnreachableError(message, port=22)
    error.__cause__ = cause
    return error


class FirstConnectionTests(unittest.TestCase):
    def open_first(self, *, api, ssh=None, shell=None):
        connect = patch.object(setup.socket, "create_connection", side_effect=ssh) if ssh else patch.object(setup.socket, "create_connection")
        with (
            patch.object(setup, "_api_problem", return_value=api) as probe,
            connect as tcp,
            patch.object(setup, "open_shell", side_effect=shell, return_value="shell") as sign_in,
        ):
            try:
                return setup._open_first("192.0.2.10", progress=None, ssh_port=22, api_port=8006, password="x"), sign_in, tcp
            finally:
                probe.assert_called_once_with("192.0.2.10", 8006)

    def test_a_node_whose_ssh_and_api_both_stay_silent_is_named_with_both_ports_without_signing_in(self):
        with patch.object(setup, "open_shell") as sign_in, self.assertRaises(setup.PortsUnreachableError) as caught:
            self.open_first(api="timed out", ssh=TimeoutError("timed out"))

        self.assertEqual(
            str(caught.exception),
            "SSH to 192.0.2.10:22 cannot be reached: timed out. The Proxmox VE API on port 8006 of 192.0.2.10 does not "
            "answer either: timed out",
        )
        self.assertEqual((caught.exception.port, caught.exception.ports), (22, [("ssh", 22), ("api", 8006)]))
        sign_in.assert_not_called()

    def test_an_api_port_that_does_not_answer_beside_an_open_ssh_is_named_alone_without_signing_in(self):
        with self.assertRaises(PveUnreachableError) as caught:
            self.open_first(api="connection refused")

        self.assertEqual(
            str(caught.exception),
            "The Proxmox VE API on port 8006 of 192.0.2.10 does not answer: connection refused; AltaStor did not sign "
            "in over SSH and nothing on the node was changed",
        )
        refusal = pve_inventory._registration_error(caught.exception, "192.0.2.10")
        self.assertEqual((refusal.reason, refusal.service), ("unreachable", "api"))

    def test_a_node_whose_api_answers_signs_in_and_keeps_an_ssh_failure_alone(self):
        silent = _unreachable("SSH to 192.0.2.10:22 cannot be reached: timed out", TimeoutError("timed out"))

        with self.assertRaises(SshUnreachableError) as caught:
            self.open_first(api=None, shell=silent)

        self.assertIs(caught.exception, silent)

    def test_a_node_whose_api_answers_is_signed_in_to_without_a_separate_ssh_probe(self):
        shell, sign_in, tcp = self.open_first(api=None)

        self.assertEqual(shell, "shell")
        sign_in.assert_called_once_with("192.0.2.10", progress=None, port=22, password="x")
        tcp.assert_not_called()

    def test_a_name_that_does_not_resolve_is_left_to_the_ssh_answer(self):
        failure = _unreachable(
            "SSH to pve.invalid:22 cannot be reached: [Errno -2] Name or service not known",
            socket.gaierror(-2, "Name or service not known"),
        )

        with self.assertRaises(SshUnreachableError) as caught:
            self.open_first(api="Name or service not known", ssh=socket.gaierror(-2, "Name or service not known"), shell=failure)

        self.assertIs(caught.exception, failure)

    def test_an_ssh_that_fails_its_handshake_after_the_api_answered_is_raised_as_it_is(self):
        broken = SshHandshakeError("SSH to 192.0.2.10:22 did not finish its handshake in 15 s", port=22)

        with self.assertRaises(SshHandshakeError):
            self.open_first(api=None, shell=broken)


class ApiPortTests(unittest.TestCase):
    @staticmethod
    def answer(status, server=""):
        request = httpx.Request("GET", "https://192.0.2.10:8006/api2/json/version")
        return httpx.Response(status, headers={"server": server} if server else {}, request=request)

    def problem(self, outcome):
        with patch.object(setup.httpx, "get", side_effect=[outcome] if isinstance(outcome, Exception) else None, return_value=outcome) as get:
            problem = setup._api_problem("192.0.2.10", 8006)
        self.assertEqual(get.call_args.args[0], "https://192.0.2.10:8006/api2/json/version")
        self.assertFalse(get.call_args.kwargs["verify"])
        return problem

    def test_the_pve_api_answers_with_its_own_server_name_or_asks_for_a_ticket(self):
        self.assertIsNone(self.problem(self.answer(401, "pve-api-daemon/3.0")))
        self.assertIsNone(self.problem(self.answer(401)))
        self.assertIsNone(self.problem(self.answer(200, "pve-api-daemon/3.0")))

    def test_another_https_service_on_the_port_is_named_as_not_the_api(self):
        self.assertEqual(
            self.problem(self.answer(200, "nginx/1.26.0")),
            "something answers there over HTTPS, but not as the Proxmox VE API (HTTP 200 from nginx/1.26.0)",
        )

    def test_a_service_that_does_not_speak_https_is_named_as_not_the_api(self):
        refused = httpx.ConnectError("[SSL: WRONG_VERSION_NUMBER] wrong version number (_ssl.c:1029)")

        self.assertEqual(
            self.problem(refused),
            "something answers there, but not over HTTPS ([SSL: WRONG_VERSION_NUMBER] wrong version number "
            "(_ssl.c:1029)), so it is not the Proxmox VE API",
        )

    def test_a_port_that_takes_the_connection_but_never_answers_is_named(self):
        for silent in (httpx.ConnectTimeout("_ssl.c:1012: The handshake operation timed out"), httpx.ReadTimeout("timed out")):
            with self.subTest(silent=type(silent).__name__):
                self.assertEqual(self.problem(silent), "something takes the connection, but gives no HTTPS answer in 10 s")

    def test_a_port_nothing_listens_on_says_why(self):
        probe = socket.socket()
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
        probe.close()

        self.assertIn("refused", setup._api_problem("127.0.0.1", port).lower())

    def test_an_ipv6_address_is_put_in_brackets(self):
        with patch.object(setup.httpx, "get", return_value=self.answer(401)) as get:
            setup._api_problem("fd00::5", 8006)

        self.assertEqual(get.call_args.args[0], "https://[fd00::5]:8006/api2/json/version")


class HelperFromPackageTests(unittest.TestCase):
    def test_the_helper_is_taken_out_of_a_package_file_once_until_the_file_changes(self):
        from python.srv.plugins.pve import node_helper

        package = Path(self.enterContext(tempfile.TemporaryDirectory())) / "abr-pve-backup_0.2.0_amd64.deb"
        make_package(package, "0.2.0")
        with patch.object(node_helper, "_helper_in", wraps=node_helper._helper_in) as reads:
            first = helper_from_package(package)
            self.assertEqual(helper_from_package(package), first)
            self.assertEqual(reads.call_count, 1)
            make_package(package, "0.2.1")
            later = package.stat().st_mtime_ns + 1_000_000_000
            os.utime(package, ns=(later, later))
            self.assertEqual(helper_version(helper_from_package(package)), "0.2.1")
            self.assertEqual(reads.call_count, 2)


class HelperMismatchTests(unittest.TestCase):
    def test_a_newer_helper_is_named_beside_the_package_with_where_it_may_come_from(self):
        self.assertEqual(
            helper_mismatch("pve1", "1.0.24+60.gabcdef0", "1.0.20+50.g8c4eddd"),
            "Node pve1 has abr-pve-backup 1.0.20+50.g8c4eddd, but the node helper in /etc/pve/priv/abr-node-helper, "
            "which serves the whole cluster, is 1.0.24+60.gabcdef0, of another build. AltaStor keeps a newer helper "
            "there, as another backup server with a newer build may have put it, and runs with it as it is. A backup server "
            "with that build installs its package on the node",
        )

    def test_an_older_helper_is_named_beside_the_package_with_what_replaces_it(self):
        self.assertEqual(
            helper_mismatch("pve1", "1.0.20+50.g8c4eddd", "1.0.24+60.gabcdef0"),
            "Node pve1 has abr-pve-backup 1.0.24+60.gabcdef0, but the node helper in /etc/pve/priv/abr-node-helper, "
            "which serves the whole cluster, is 1.0.20+50.g8c4eddd, of another build. This backup server has no newer "
            "helper to put in its place and runs with it as it is. A backup server with the package's build replaces it",
        )

    def test_one_build_or_an_unknown_version_gives_no_warning(self):
        self.assertIsNone(helper_mismatch("pve1", "1.0.20+50.g8c4eddd", "1.0.20+50.g8c4eddd"))
        self.assertIsNone(helper_mismatch("pve1", "1.0.20+50.g8c4eddd", ""))
        self.assertIsNone(helper_mismatch("pve1", "", "1.0.20+50.g8c4eddd"))


class LineTests(unittest.TestCase):
    def test_the_key_line_limits_the_key_to_abr_cores_address(self):
        private, public = generate_key_pair("")
        line = authorized_key_line(private, "backup.example.com", "inv-1")
        command = 'command="/usr/bin/perl -T /etc/pve/priv/abr-node-helper"'
        self.assertEqual(line, f'from="backup.example.com",restrict,{command} {public} altastor-inventory:inv-1')
        self.assertTrue(authorized_key_line(private, "", "inv-1").startswith(f"restrict,{command} ssh-ed25519 "))

    def test_an_inventorys_line_replaces_its_earlier_one_and_leaves_the_rest(self):
        text = (
            ROOT_KEYS
            + "restrict ssh-ed25519 OLD altastor-inventory:inv-1\nrestrict ssh-ed25519 KEEP altastor-inventory:inv-12\n"
        )
        updated = with_authorized_key(text, "restrict ssh-ed25519 NEW altastor-inventory:inv-1", "inv-1")
        self.assertEqual(
            updated.splitlines(),
            ROOT_KEYS.splitlines()
            + [
                "restrict ssh-ed25519 KEEP altastor-inventory:inv-12",
                "restrict ssh-ed25519 NEW altastor-inventory:inv-1",
            ],
        )
        self.assertEqual(
            without_authorized_key(updated, "inv-1").splitlines()[-1],
            "restrict ssh-ed25519 KEEP altastor-inventory:inv-12",
        )
        self.assertEqual(
            with_authorized_key("ssh-rsa AAAA root", "L altastor-inventory:i", "i"),
            "ssh-rsa AAAA root\nL altastor-inventory:i\n",
        )

    def test_host_keys_come_from_known_hosts_and_pub_files(self):
        text = (
            "node2 ssh-rsa AAAAB3 \n"
            "|1|hash= ecdsa-sha2-nistp256 AAAAE2\n"
            "ssh-ed25519 AAAAC3 root@node2\n"
            "\n"
            "not a key\n"
        )
        self.assertEqual(known_host_keys(text), ["ssh-rsa AAAAB3", "ecdsa-sha2-nistp256 AAAAE2", "ssh-ed25519 AAAAC3"])

    def test_names_and_versions(self):
        self.assertEqual(pve_major_version("pve-manager/9.2.26/41a0e2e09b9e6f9d (running kernel: 7.0.14-28-pve)"), 9)
        self.assertIsNone(pve_major_version("bash: pveversion: command not found"))
        self.assertEqual(token_name("abb9c27b-7655-47bf-9869-e38d2734a9f0"), "altastor-abb9c27b7655")
        self.assertEqual(package_version(Path("abr-pve-backup_0.1.0+g1a2b_amd64.deb")), "0.1.0+g1a2b")
        with self.assertRaisesRegex(PveSetupError, "is not named as the abr-pve-backup package is"):
            package_version(Path("abr-pve-backup.deb"))
        self.assertEqual(package_architecture(Path("abr-pve-backup_0.1.0_arm64.deb")), "arm64")

    def test_a_configured_package_counts_only_for_its_architecture(self):
        with tempfile.TemporaryDirectory() as folder:
            package = Path(folder) / "abr-pve-backup_0.2.0_amd64.deb"
            make_package(package, "0.2.0")
            with patch.dict("os.environ", {"ALTASTOR_PVE_PACKAGE_PATH": str(package)}):
                self.assertEqual(package_path(), package.resolve())
                self.assertEqual(package_path("amd64"), package.resolve())
                self.assertIsNone(package_path("arm64"))


if __name__ == "__main__":
    unittest.main()


# What apt prints when an install fails, as the node helper passes it on, with apt's progress lines left out.
APT_UNREACHABLE = """Need to get 69.5 kB/3,412 kB of archives.
Err:1 http://deb.debian.org/debian trixie/main amd64 nbd-client amd64 1:3.26.1-6.1
  Unable to connect to 127.0.0.1:9:
E: Failed to fetch http://deb.debian.org/debian/pool/main/n/nbd/nbd-client_3.26.1-6.1_amd64.deb  Unable to connect to 127.0.0.1:9:
E: Unable to fetch some archives, maybe run apt-get update or try with --fix-missing?
"""
APT_OUTDATED = """Err:1 http://deb.debian.org/debian trixie/main amd64 nbd-client amd64 1:3.26.1-6
  404  Not Found [IP: 151.101.2.132 80]
E: Failed to fetch http://deb.debian.org/debian/pool/main/n/nbd/nbd-client_3.26.1-6_amd64.deb  404  Not Found [IP: 151.101.2.132 80]
E: Unable to fetch some archives, maybe run apt-get update or try with --fix-missing?
"""
APT_LOCKED = """E: Could not get lock /var/lib/dpkg/lock-frontend. It is held by process 4321 (apt-get)
N: Be aware that removing the lock file is not a solution and may break your system.
E: Unable to acquire the dpkg frontend lock (/var/lib/dpkg/lock-frontend), is another process using it?
"""
APT_UNMET = """Some packages could not be installed. This may mean that you have
requested an impossible situation or if you are using the unstable
distribution that some required packages have not yet been created
or been moved out of Incoming.
The following information may help to resolve the situation:

The following packages have unmet dependencies:
 abr-pve-backup : Depends: nbdkit but it is not installable
                  Depends: nbd-client but it is not installable
E: Unable to correct problems, you have held broken packages.
"""
APT_DPKG = """dpkg: error processing archive /var/tmp/abr-pve-backup-x.deb (--unpack):
 cannot copy extracted data for './usr/lib/abr/abr-nbd-tool' to '/usr/lib/abr/abr-nbd-tool.dpkg-new': failed to write
E: Sub-process /usr/bin/dpkg returned an error code (1)
"""


class AptFailureTests(unittest.TestCase):
    def kind_and_cause(self, text: str) -> tuple[str, str]:
        failure = apt_failure("W: some warning\n" + text)
        assert failure is not None
        return failure.kind, str(failure)

    def test_a_download_that_fails_keeps_its_address_and_reason(self):
        self.assertEqual(
            self.kind_and_cause(APT_UNREACHABLE),
            (
                "repositories",
                "E: Failed to fetch http://deb.debian.org/debian/pool/main/n/nbd/nbd-client_3.26.1-6.1_amd64.deb  "
                "Unable to connect to 127.0.0.1:9",
            ),
        )

    def test_many_failed_downloads_keep_three(self):
        failed = "E: Failed to fetch http://deb.example/p{}.deb  Could not resolve 'deb.example'\n"
        many = "".join(failed.format(n) for n in range(5))
        advice = "E: Unable to fetch some archives, maybe run apt-get update or try with --fix-missing?\n"
        kind, cause = self.kind_and_cause(many + advice)
        self.assertEqual(kind, "repositories")
        self.assertEqual(cause.count("Failed to fetch"), 3)
        self.assertTrue(cause.endswith("; and 2 more like these"))

    def test_a_repository_without_the_file_means_outdated_package_lists(self):
        kind, cause = self.kind_and_cause(APT_OUTDATED)
        self.assertEqual(kind, "outdated")
        self.assertIn("404  Not Found", cause)

    def test_dpkgs_lock_names_the_process_that_holds_it(self):
        self.assertEqual(
            self.kind_and_cause(APT_LOCKED),
            ("lock", "E: Could not get lock /var/lib/dpkg/lock-frontend. It is held by process 4321 (apt-get)"),
        )

    def test_packages_the_repositories_lack_are_named(self):
        self.assertEqual(
            self.kind_and_cause(APT_UNMET),
            (
                "missing",
                "abr-pve-backup : Depends: nbdkit but it is not installable; Depends: nbd-client but it is not "
                "installable",
            ),
        )
        self.assertEqual(
            self.kind_and_cause("E: Unable to locate package nbdkit\n"),
            ("missing", "E: Unable to locate package nbdkit"),
        )

    def test_anything_else_keeps_dpkgs_errors_and_apts(self):
        self.assertEqual(
            self.kind_and_cause(APT_DPKG),
            (
                "other",
                "dpkg: error processing archive /var/tmp/abr-pve-backup-x.deb (--unpack):; "
                "E: Sub-process /usr/bin/dpkg returned an error code (1)",
            ),
        )

    def test_no_error_from_apt_is_none(self):
        self.assertIsNone(
            apt_failure("W: some warning\nabr-node-helper: apt-get could not install x (exit code 100)\n")
        )

    def test_the_message_says_what_went_wrong_and_names_the_repositories_only_when_they_are_the_cause(self):
        messages = {
            kind: install_failure("node1", "0.2.0", apt_failure(text))
            for kind, text in (
                ("repositories", APT_UNREACHABLE),
                ("outdated", APT_OUTDATED),
                ("lock", APT_LOCKED),
                ("missing", APT_UNMET),
                ("other", APT_DPKG),
            )
        }
        self.assertEqual(
            messages["repositories"],
            "apt could not install abr-pve-backup 0.2.0 on node node1, since the node could not reach its package "
            "repositories: E: Failed to fetch http://deb.debian.org/debian/pool/main/n/nbd/"
            "nbd-client_3.26.1-6.1_amd64.deb  Unable to connect to 127.0.0.1:9. Its dependencies (nbdkit, nbd-client, "
            "cifs-utils) come from the node's Debian repositories, which the node must reach, directly or through the "
            "proxy apt is set to use",
        )
        self.assertIn("since the node's package lists are older than its repositories", messages["outdated"])
        self.assertIn("Run apt-get update on the node", messages["outdated"])
        self.assertIn("since another process held dpkg's lock for 5 minutes: E: Could not get lock", messages["lock"])
        self.assertIn("do not offer what it depends on: abr-pve-backup : Depends: nbdkit", messages["missing"])
        for kind in ("lock", "other"):
            self.assertNotIn("repositories", messages[kind])
        self.assertEqual(
            install_failure("node1", "0.2.0", NodeHelperError("The node helper on pve1 refused install-package: x")),
            "apt could not install abr-pve-backup 0.2.0 on node node1: "
            "The node helper on pve1 refused install-package: x",
        )
        self.assertIsInstance(apt_failure(APT_LOCKED), AptError)

