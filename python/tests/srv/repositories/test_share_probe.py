# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import re
import shutil
import subprocess
import tempfile
import unittest
from dataclasses import dataclass, replace
from pathlib import Path
from unittest.mock import patch

from python.srv.services import smb_acl
from python.srv.services.smb_acl import Ace, ProbeFailed, SecurityDescriptor, ShareAccess, Smbcacls, probe_share

CORE = "S-1-5-21-5-5-5-1001"
HOST = "S-1-5-21-5-5-5-1009"
GROUP = "S-1-5-21-5-5-5-513"
ACCOUNTS = {"abr-core": CORE, "abr-hosts": HOST}

READ_DATA, WRITE_DATA, ADD_SUBDIRECTORY, DELETE_CHILD = 0x1, 0x2, 0x4, 0x40
DELETE, READ_CONTROL, WRITE_DAC, WRITE_OWNER = 0x10000, 0x20000, 0x40000, 0x80000

# The root folder as the documentation asks for it: the core account with Full Control, the host account with Read
# & execute, both inherited by everything below.
ROOT_AS_DOCUMENTED = f"(A;OICI;FA;;;{CORE})(A;OICI;0x1200a9;;;{HOST})"
UNC = "\\\\nas.example.test\\AbrBackups"


def _flags(ace: Ace) -> list[str]:
    return [ace.flags[index : index + 2] for index in range(0, len(ace.flags), 2)]


def _parent(path: str) -> str:
    return path.rpartition("\\")[0]


@dataclass
class _Item:
    folder: bool
    descriptor: SecurityDescriptor


class _Share:
    """A file server with NT ACLs as smbclient, smbcacls and rpcclient see it.

    Items are kept by their path in the share; an account gets what the allow entries for its SID grant, the owner
    also gets READ_CONTROL and WRITE_DAC, and share permission Change takes WRITE_DAC and WRITE_OWNER from the host
    account. The fields after the root's entries set up the faults an administrator can make."""

    def __init__(self, root: str = ROOT_AS_DOCUMENTED) -> None:
        self.items = {"": _Item(True, SecurityDescriptor.parse(f"O:{CORE}G:{GROUP}D:PAI{root}"))}
        self.host_share: str | None = "CHANGE"
        self.host_logon = True
        self.keeps_owner = False
        self.privileged_host = False
        self.refuses_deltree = False
        self.calls = 0
        self.refused_to_host: list[str] = []

    def run(self, argv, **_kwargs) -> subprocess.CompletedProcess:
        self.calls += 1
        tool = Path(argv[0]).name
        auth = Path(argv[argv.index("-A") + 1]).read_text()
        sid = ACCOUNTS[re.search(r"^username=(.*)$", auth, re.MULTILINE).group(1)]
        if tool == "rpcclient":
            name = re.search(r'lookupnames "(.*)"', argv[-1]).group(1)
            return self._done(argv, f"{name} {ACCOUNTS[name.split(chr(92))[-1]]} (User: 1)\n")
        if sid == HOST and not self.host_logon:
            return self._done(argv, "", "session setup failed: NT_STATUS_LOGON_FAILURE")
        if sid == HOST and self.host_share is None:
            return self._done(argv, "", "tree connect failed: NT_STATUS_ACCESS_DENIED")
        if tool == "smbcacls":
            return self._smbcacls(argv, sid)
        return self._smbclient(argv, sid)

    @staticmethod
    def _done(argv, output: str, refusal: str = "") -> subprocess.CompletedProcess:
        return subprocess.CompletedProcess(argv, 1 if refusal else 0, output, refusal + "\n" if refusal else "")

    def granted(self, sid: str, path: str) -> int:
        item = self.items[path]
        mask = 0
        for ace in item.descriptor.aces:
            if ace.allows(sid) and "IO" not in _flags(ace):
                mask |= ace.mask
        if item.descriptor.owner == sid:
            mask |= READ_CONTROL | WRITE_DAC
        if sid == HOST and self.host_share == "CHANGE":
            mask &= ~(WRITE_DAC | WRITE_OWNER)
        return mask

    def may(self, sid: str, path: str, bits: int) -> bool:
        return path in self.items and self.granted(sid, path) & bits == bits

    def create(self, sid: str, path: str, *, folder: bool) -> None:
        aces = []
        for ace in self.items[_parent(path)].descriptor.aces:
            flags = _flags(ace)
            if ("CI" if folder else "OI") in flags:
                aces.append(replace(ace, flags="OICIID" if folder else "ID"))
        self.items[path] = _Item(folder, SecurityDescriptor(sid, GROUP, ["AI"], aces))

    def _smbcacls(self, argv, sid: str) -> subprocess.CompletedProcess:
        path, options = argv[2], argv[6:]
        if path not in self.items:
            return self._done(argv, "", f"Failed to open {path}: NT_STATUS_OBJECT_NAME_NOT_FOUND")
        descriptor = self.items[path].descriptor
        if "-S" in options or "-a" in options:
            if not self.may(sid, path, WRITE_DAC):
                self._refused(sid, "DACL write")
                return self._done(argv, "", "Failed to set security descriptor: NT_STATUS_ACCESS_DENIED")
            if "-S" in options:
                written = SecurityDescriptor.parse(options[options.index("-S") + 1])
                descriptor.dacl_flags = [flag for flag in written.dacl_flags if flag != "AR"]
                descriptor.aces = list(written.aces)
            else:
                descriptor.aces.append(Ace("A", "", "FA", sid=options[options.index("-a") + 1].split(":")[1]))
            return self._done(argv, "")
        if "-C" in options:
            if not self.may(sid, path, WRITE_OWNER):
                return self._done(argv, "", "Failed to set owner: NT_STATUS_ACCESS_DENIED")
            if not self.keeps_owner:
                descriptor.owner = options[options.index("-C") + 1]
            return self._done(argv, "")
        if not self.may(sid, path, READ_CONTROL):
            return self._done(argv, "", f"Failed to open {path}: NT_STATUS_ACCESS_DENIED")
        return self._done(argv, f"REVISION:1\nO:{descriptor.owner}G:{descriptor.group}{descriptor.dacl_sddl()}\n")

    def _smbclient(self, argv, sid: str) -> subprocess.CompletedProcess:
        intent = False
        for command in argv[-1].split(";"):
            verb, *names = [quoted or bare for quoted, bare in re.findall(r'"([^"]*)"|(\S+)', command)]
            if verb == "backup":
                intent = True
                continue
            status = self._operation(sid, verb, names, intent=intent)
            if status:
                if sid == HOST:
                    self._refused(sid, verb)
                return self._done(argv, "", f"{status} {verb} {names[-1]}")
        return self._done(argv, "")

    def _operation(self, sid: str, verb: str, names: list[str], *, intent: bool) -> str | None:
        path = names[-1] if verb != "rename" else names[0]
        bypass = intent and sid == HOST and self.privileged_host
        deletable = bypass or self.may(sid, path, DELETE) or self.may(sid, _parent(path), DELETE_CHILD)
        if verb == "mkdir":
            if not self.may(sid, _parent(path), ADD_SUBDIRECTORY):
                return "NT_STATUS_ACCESS_DENIED"
            self.create(sid, path, folder=True)
        elif verb == "put":
            if path in self.items:
                return None if self.may(sid, path, WRITE_DATA) else "NT_STATUS_ACCESS_DENIED"
            if not self.may(sid, _parent(path), WRITE_DATA):
                return "NT_STATUS_ACCESS_DENIED"
            self.create(sid, path, folder=False)
        elif verb == "get":
            return None if self.may(sid, names[0], READ_DATA) else "NT_STATUS_ACCESS_DENIED"
        elif verb == "del":
            if path not in self.items:
                return "NT_STATUS_OBJECT_NAME_NOT_FOUND"
            if not deletable:
                return "NT_STATUS_ACCESS_DENIED"
            del self.items[path]
        elif verb == "rename":
            if not deletable or not self.may(sid, _parent(names[1]), WRITE_DATA):
                return "NT_STATUS_ACCESS_DENIED"
            self.items[names[1]] = self.items.pop(path)
        elif verb == "deltree":
            if self.refuses_deltree or not deletable:
                return "NT_STATUS_ACCESS_DENIED"
            for name in [name for name in self.items if name == path or name.startswith(path + "\\")]:
                del self.items[name]
        return None

    def _refused(self, sid: str, what: str) -> None:
        if sid == HOST:
            self.refused_to_host.append(what)


class ProbeShareTests(unittest.TestCase):
    def setUp(self) -> None:
        root = tempfile.mkdtemp(prefix="abr-share-probe-")
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        self.repository = {
            "name": "NAS",
            "type": "smb",
            "path": root,
            "metadata": {"server": "nas.example.test", "share": "AbrBackups"},
        }

    def probe(self, share: _Share) -> smb_acl.ProbeReport:
        core = ShareAccess.of(self.repository, account="CORP\\abr-core", password="core-secret")
        host = ShareAccess.of(self.repository, account="CORP\\abr-hosts", password="host-secret")
        with patch.object(smb_acl.subprocess, "run", side_effect=share.run):
            with Smbcacls(core, timeout=5) as core_acl, Smbcacls(host, timeout=5) as host_acl:
                return probe_share(core_acl, host_acl, host_name="CORP\\abr-hosts", core_name="CORP\\abr-core")

    def refusal(self, share: _Share) -> str:
        with self.assertRaises(ProbeFailed) as raised:
            self.probe(share)
        self.assertEqual(list(share.items), [""], "the probe folder is removed after a failed check too")
        return str(raised.exception)

    def test_a_share_prepared_as_documented_passes_and_the_probe_is_removed(self) -> None:
        share = _Share()

        report = self.probe(share)

        self.assertEqual(report.sids, {"host": HOST, "core": CORE})
        self.assertIsNone(report.left)
        self.assertEqual(list(share.items), [""])
        self.assertEqual(report.calls, share.calls)

    def test_the_host_is_refused_every_change_it_tries_before_and_after_the_lock(self) -> None:
        share = _Share()

        self.probe(share)

        self.assertEqual(share.refused_to_host, [
            "DACL write",  # its own file before the lock
            "put",  # the repository's folder
            "put",  # the job folder
            "put",  # the chain folder
            "put",  # overwrite a locked file
            "del",
            "rename",
            "put",  # add a file to the locked session
            "DACL write",
            "del",  # with backup intent
        ])

    def test_a_wrong_host_password_is_named(self) -> None:
        share = _Share()
        share.host_logon = False

        self.assertEqual(
            self.refusal(share),
            "the file server refuses the host account CORP\\abr-hosts (NT_STATUS_LOGON_FAILURE): check its password",
        )

    def test_a_host_without_share_permission_is_told_to_get_change(self) -> None:
        share = _Share()
        share.host_share = None

        message = self.refusal(share)

        self.assertIn(f"may not open {UNC} (NT_STATUS_ACCESS_DENIED): give it share permission Change", message)

    def test_share_permission_full_is_refused_as_it_lets_the_host_unlock_its_files(self) -> None:
        share = _Share()
        share.host_share = "FULL"

        self.assertIn("which only share permission Full allows", self.refusal(share))

    def test_a_root_folder_the_host_can_write_into_is_refused(self) -> None:
        share = _Share(root=f"(A;OICI;FA;;;{CORE})(A;OICI;0x1301bf;;;{HOST})")

        self.assertIn(f"can write into the repository's folder {UNC}: give it only Read & execute", self.refusal(share))

    def test_modify_for_subfolders_only_is_caught_on_the_chain_folder(self) -> None:
        share = _Share(root=f"{ROOT_AS_DOCUMENTED}(A;OICIIO;0x1301bf;;;{HOST})")

        self.assertIn("can write into a folder the repository's account made", self.refusal(share))

    def test_a_server_that_keeps_the_host_as_owner_cannot_lock(self) -> None:
        share = _Share()
        share.keeps_owner = True

        message = self.refusal(share)

        self.assertTrue(message.startswith(f"a session cannot be locked on {UNC}: the file server does not keep NT"))
        self.assertIn(f"it is owned by {HOST}, not by the repository's account", message)

    def test_a_host_with_backup_privileges_is_refused_as_it_passes_over_every_lock(self) -> None:
        share = _Share()
        share.privileged_host = True

        self.assertIn("deleted a locked file with backup intent", self.refusal(share))

    def test_a_repository_account_that_cannot_make_folders_is_named(self) -> None:
        share = _Share(root=f"(A;OICI;0x1200a9;;;{CORE})(A;OICI;0x1200a9;;;{HOST})")

        with self.assertRaises(ProbeFailed) as raised:
            self.probe(share)

        self.assertEqual(
            str(raised.exception),
            f"the repository's account CORP\\abr-core cannot make folders in {UNC} (NT_STATUS_ACCESS_DENIED)",
        )

    def test_a_probe_folder_that_cannot_be_removed_is_reported(self) -> None:
        share = _Share()
        share.refuses_deltree = True

        report = self.probe(share)

        self.assertRegex(report.left, r"^\\\\nas\.example\.test\\AbrBackups\\abr-lock-check-[0-9a-f]{6}$")


if __name__ == "__main__":
    unittest.main()
