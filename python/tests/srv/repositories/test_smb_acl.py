# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import stat
import subprocess
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from python.srv.services import smb_acl
from python.srv.services.smb_acl import (
    READ_EXECUTE,
    SecurityDescriptor,
    ShareAccess,
    SmbAclError,
    Smbcacls,
    lock_problems,
    lock_session,
    locked,
    open_session,
    opened,
    rights_mask,
)

# Recorded from Samba 4.22 with acl_xattr in the lab container on 2026-12-03: the host and core accounts, a session
# folder the core made over SMB, and a file the host wrote after the session was opened.
HOST = "S-1-5-21-1494480291-554194083-3871325005-1000"
CORE = "S-1-5-21-1494480291-554194083-3871325005-1001"
GROUP = "S-1-5-21-1494480291-554194083-3871325005-513"
SAMBA_SESSION = f"O:{CORE}G:{GROUP}D:AI(A;OICIID;0x1200a9;;;{HOST})(A;OICIID;FA;;;{CORE})"
SAMBA_OPENED = f"O:{CORE}G:{GROUP}D:AI(A;OICI;0x1301bf;;;{HOST})(A;OICIID;0x1200a9;;;{HOST})(A;OICIID;FA;;;{CORE})"
SAMBA_HOST_FILE = f"O:{HOST}G:{GROUP}D:AI(A;ID;0x1301bf;;;{HOST})(A;ID;0x1200a9;;;{HOST})(A;ID;FA;;;{CORE})"
SAMBA_LOOKUP = f"SAMBATEST\\abr-t-host {HOST} (User: 1)\n"
# Recorded from Windows Server 2025 (hv1): the root of C$, and lookups of a domain user and a local group.
WINDOWS_ROOT = (
    "O:S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464"
    "G:S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464"
    "D:(A;;0x1000a1;;;S-1-15-3-65536-1888954469-739942743-1668119174-2468466756-4239452838-1296943325-355587736-"
    "700089176)"
    "(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)(A;OICI;0x1200a9;;;BU)(A;CI;LC;;;BU)(A;CIIO;DC;;;BU)(A;OICIIO;GA;;;CO)"
)
# smbclient's answers to the write probe, recorded from Samba 4.22: a wrong password, a share without permission for
# the account, and a folder it may not write into.
PROBE_LOGON = "session setup failed: NT_STATUS_LOGON_FAILURE\n"
PROBE_SHARE = "tree connect failed: NT_STATUS_ACCESS_DENIED\n"
PROBE_WRITE = "NT_STATUS_ACCESS_DENIED opening remote file \\s\\p1\nNT_STATUS_ACCESS_DENIED listing \\s\\p1\n"
WINDOWS_LOOKUP = "ALTA\\david.livesey S-1-5-21-1884937018-3731584818-1047026234-1604 (User: 1)\n"
WINDOWS_GROUP_LOOKUP = "Administrators S-1-5-32-544 (Local Group: 4)\n"
NOISE = "failed to lookup domain sid: NT_STATUS_RPC_PROCNUM_OUT_OF_RANGE\n"


class SddlTests(unittest.TestCase):
    def test_samba_output_gives_owner_group_flags_and_entries(self) -> None:
        descriptor = SecurityDescriptor.parse(SAMBA_HOST_FILE)

        self.assertEqual((descriptor.owner, descriptor.group, descriptor.dacl_flags), (HOST, GROUP, ["AI"]))
        self.assertEqual([ace.sid for ace in descriptor.aces], [HOST, HOST, CORE])
        self.assertTrue(all(ace.inherited for ace in descriptor.aces))
        self.assertEqual(descriptor.dacl_sddl(), SAMBA_HOST_FILE.split(GROUP, 1)[1])

    def test_windows_output_with_aliases_generic_rights_and_an_app_container_is_read_whole(self) -> None:
        descriptor = SecurityDescriptor.parse(WINDOWS_ROOT)

        self.assertEqual([ace.sid for ace in descriptor.aces][1:], ["SY", "BA", "BU", "BU", "BU", "CO"])
        self.assertEqual(descriptor.dacl_sddl(), "D:" + WINDOWS_ROOT.split("D:", 1)[1])
        self.assertEqual(descriptor.aces[-1].mask, rights_mask("FA"))

    def test_owner_and_group_aliases_ending_in_d_do_not_cut_the_dacl_short(self) -> None:
        descriptor = SecurityDescriptor.parse("O:BAG:DUD:PAI(A;OICI;FA;;;BA)")

        self.assertEqual((descriptor.owner, descriptor.group, descriptor.dacl_flags), ("BA", "DU", ["P", "AI"]))

    def test_rights_are_read_as_codes_hexadecimal_and_generic_bits(self) -> None:
        self.assertEqual(rights_mask("0x1200a9"), READ_EXECUTE)
        self.assertEqual(rights_mask("FA"), 0x1F01FF)
        self.assertEqual(rights_mask("GA"), 0x1F01FF)
        self.assertEqual(rights_mask("0x10000000"), 0x1F01FF)
        self.assertEqual(rights_mask("LCDC"), 0x6)
        with self.assertRaises(SmbAclError):
            rights_mask("ZZ")

    def test_nothing_printed_is_refused_with_what_was_seen(self) -> None:
        with self.assertRaisesRegex(SmbAclError, "nothing was printed"):
            SecurityDescriptor.parse(NOISE)


DENY = f"(D;;0xd0156;;;{HOST})"


class OpenAndLockTests(unittest.TestCase):
    def test_opening_puts_the_host_modify_entry_first_and_asks_for_inheritance(self) -> None:
        result = opened(SecurityDescriptor.parse(SAMBA_SESSION), HOST)

        self.assertEqual(result.dacl_sddl(), "D:ARAI" + SAMBA_OPENED.split("D:AI", 1)[1])
        self.assertEqual(opened(result, HOST).aces, result.aces)

    def test_locking_the_session_folder_denies_write_drops_the_opening_entry_and_keeps_read(self) -> None:
        result = locked(SecurityDescriptor.parse(SAMBA_OPENED), HOST, session_folder=True)

        self.assertEqual(result.dacl_sddl(), "D:AI" + DENY + SAMBA_SESSION.split("D:AI", 1)[1])

    def test_locking_a_file_denies_the_host_write_limits_it_to_read_and_drops_the_copy(self) -> None:
        result = locked(SecurityDescriptor.parse(SAMBA_HOST_FILE), HOST, session_folder=False)

        self.assertEqual(result.dacl_sddl(), f"D:AI{DENY}(A;ID;0x1200a9;;;{HOST})(A;ID;FA;;;{CORE})")

    def test_generic_rights_of_the_host_are_limited_and_its_own_deny_entries_kept(self) -> None:
        result = locked(SecurityDescriptor.parse(f"D:(A;ID;GA;;;{HOST})(D;;FA;;;{HOST})"), HOST, session_folder=False)

        self.assertEqual(result.dacl_sddl(), f"D:{DENY}(A;ID;0x1200a9;;;{HOST})(D;;FA;;;{HOST})")

    def test_a_locked_item_needs_no_second_write(self) -> None:
        for text in (SAMBA_SESSION, SAMBA_HOST_FILE, WINDOWS_ROOT):
            with self.subTest(text=text[:40]):
                once = locked(SecurityDescriptor.parse(text), HOST, session_folder=False)
                self.assertIsNone(locked(once, HOST, session_folder=False))

    def test_the_deny_entry_as_the_file_server_prints_it_needs_no_second_write(self) -> None:
        printed = (
            f"O:{CORE}D:AI(D;;DCLCRPDTCRSDWDWO;;;{HOST})(A;ID;0x1301bf;;;WD)(A;ID;0x1200a9;;;{HOST})(A;ID;FA;;;{CORE})"
        )

        self.assertIsNone(locked(SecurityDescriptor.parse(printed), HOST, session_folder=False))
        self.assertEqual(lock_problems(SecurityDescriptor.parse(printed), HOST, CORE), [])

    def test_an_inherit_only_deny_does_not_count_as_the_lock(self) -> None:
        text = f"O:{CORE}D:(D;OICIIO;0xd0156;;;{HOST})(A;;0x1301bf;;;WD)"

        self.assertIn(
            "no entry ahead of the others denies the host account write, as a group entry may give it",
            lock_problems(SecurityDescriptor.parse(text), HOST, CORE),
        )
        self.assertEqual(locked(SecurityDescriptor.parse(text), HOST, session_folder=False).aces[0].text(), DENY)

    def test_entries_of_groups_and_of_other_accounts_are_left_as_they_are(self) -> None:
        text = f"D:AI(A;ID;0x1301bf;;;WD)(A;ID;FA;;;{GROUP})(A;ID;FA;;;BA)(A;ID;FA;;;{CORE})(XA;ID;FA;;;AU)"

        result = locked(SecurityDescriptor.parse(text), HOST, session_folder=False)

        self.assertEqual(result.dacl_sddl(), "D:AI" + DENY + text.split("D:AI", 1)[1])

    def test_lock_problems_name_what_still_lets_the_host_change_an_item(self) -> None:
        problems = lock_problems(SecurityDescriptor.parse(SAMBA_HOST_FILE), HOST, CORE)

        self.assertEqual(
            problems,
            [
                f"the host account still has (A;ID;0x1301bf;;;{HOST})",
                "no entry ahead of the others denies the host account write, as a group entry may give it",
                f"it is owned by {HOST}, not by the repository's account",
            ],
        )
        locked_session = locked(SecurityDescriptor.parse(SAMBA_SESSION), HOST, session_folder=True)
        locked_text = f"O:{CORE}" + locked_session.dacl_sddl()
        self.assertEqual(lock_problems(SecurityDescriptor.parse(locked_text), HOST, CORE), [])

    def test_a_deny_behind_an_entry_that_gives_write_is_a_problem(self) -> None:
        for first in ("(A;;0x1301bf;;;WD)", "(XA;;FA;;;AU)", f"(A;;FA;;;{GROUP})"):
            with self.subTest(first=first):
                text = f"O:{CORE}D:{first}{DENY}(A;;0x1200a9;;;{HOST})"
                self.assertEqual(
                    lock_problems(SecurityDescriptor.parse(text), HOST, CORE),
                    ["no entry ahead of the others denies the host account write, as a group entry may give it"],
                )
        reading = f"O:{CORE}D:(A;;0x1200a9;;;WD){DENY}(A;;0x1200a9;;;{HOST})"
        self.assertEqual(lock_problems(SecurityDescriptor.parse(reading), HOST, CORE), [])


class _FileServer:
    """smbcacls and rpcclient answering from a table of security descriptors by path in the share."""

    def __init__(self, descriptors: dict[str, str], *, lookup: str = SAMBA_LOOKUP) -> None:
        self.descriptors = dict(descriptors)
        self.lookup = lookup
        self.calls: list[list[str]] = []
        self.auth_seen: list[tuple[str, int]] = []
        self.ignore_owner = False
        self.refuse: dict[str, str] = {}
        self.owner_entries_follow_owner = False
        self.refuse_owner: set[str] = set()
        self.owner_entries: dict[str, list[int]] = {}

    def run(self, argv, **_kwargs) -> subprocess.CompletedProcess:
        self.calls.append(list(argv))
        auth = Path(argv[argv.index("-A") + 1])
        self.auth_seen.append((auth.read_text(), stat.S_IMODE(auth.stat().st_mode)))
        if Path(argv[0]).name == "rpcclient":
            return subprocess.CompletedProcess(argv, 0, self.lookup, NOISE)
        path = argv[2]
        if path in self.refuse:
            return subprocess.CompletedProcess(argv, 0, "", f"Failed to open \\{path}: {self.refuse[path]}\n")
        if "-C" in argv and path in self.refuse_owner:
            return subprocess.CompletedProcess(argv, 0, "", "NT_STATUS_ACCESS_DENIED\n")
        current = SecurityDescriptor.parse(self.descriptors[path])
        if "-S" in argv:
            written = SecurityDescriptor.parse(argv[argv.index("-S") + 1])
            flags = [flag for flag in written.dacl_flags if flag != "AR"]
            current = SecurityDescriptor(current.owner, current.group, flags, written.aces)
            self.owner_entries[path] = [
                index for index, ace in enumerate(written.aces) if ace.sid == current.owner and not ace.inherited
            ]
        elif "-C" in argv and not self.ignore_owner:
            current.owner = argv[argv.index("-C") + 1]
            if self.owner_entries_follow_owner:
                for index in self.owner_entries.get(path, []):
                    current.aces[index] = replace(current.aces[index], sid=current.owner)
        else:
            printed = f"O:{current.owner}G:{current.group}{current.dacl_sddl()}\n"
            return subprocess.CompletedProcess(argv, 0, printed, NOISE)
        self.descriptors[path] = f"O:{current.owner}G:{current.group}{current.dacl_sddl()}"
        return subprocess.CompletedProcess(argv, 0, "", NOISE)


class SmbcaclsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="abr-smb-acl-test-"))
        self.addCleanup(lambda: __import__("shutil").rmtree(self.root, ignore_errors=True))
        self.session = self.root / "web" / "task-1"
        (self.session / "sub").mkdir(parents=True)
        for name in ("disk0.abrd", "disk0.abri", "sub/part.bin"):
            (self.session / name).write_bytes(b"x")
        repository = {
            "name": "NAS",
            "type": "smb",
            "path": str(self.root),
            "metadata": {"server": "nas.example.test", "share": "AbrBackups/altastor"},
        }
        self.access = ShareAccess.of(repository, account="CORP\\abr-core", password="core-secret")

    def server(self, **overrides: str) -> _FileServer:
        base = "altastor\\web\\task-1"
        descriptors = {
            base: SAMBA_OPENED,
            f"{base}\\sub": SAMBA_HOST_FILE.replace("(A;ID;", "(A;OICIID;"),
            f"{base}\\disk0.abrd": SAMBA_HOST_FILE,
            f"{base}\\disk0.abri": SAMBA_HOST_FILE,
            f"{base}\\sub\\part.bin": SAMBA_HOST_FILE,
        }
        descriptors.update(overrides)
        fake = _FileServer(descriptors)
        handle = patch.object(smb_acl.subprocess, "run", side_effect=fake.run)
        handle.start()
        self.addCleanup(handle.stop)
        return fake

    def test_items_are_named_by_their_path_in_the_share_below_its_folder(self) -> None:
        self.assertEqual(self.access.service, "//nas.example.test/AbrBackups")
        self.assertEqual(self.access.remote_path(self.session / "disk0.abrd"), "altastor\\web\\task-1\\disk0.abrd")
        self.assertEqual(self.access.remote_path(self.root), "altastor")
        with self.assertRaisesRegex(SmbAclError, "outside the repository's folder"):
            self.access.remote_path(Path("/etc"))

    def test_the_password_waits_in_a_private_file_only_while_the_session_is_open(self) -> None:
        fake = self.server()

        with Smbcacls(self.access, timeout=5) as acl:
            acl.read(self.session)
            auth = Path(fake.calls[0][fake.calls[0].index("-A") + 1])

        self.assertEqual(fake.auth_seen[0], ("username=abr-core\npassword=core-secret\ndomain=CORP\n", 0o600))
        self.assertFalse(auth.exists())
        self.assertNotIn("core-secret", " ".join(fake.calls[0]))
        self.assertIn("--client-protection=encrypt", fake.calls[0])

    def test_opening_writes_the_dacl_alone(self) -> None:
        fake = self.server(**{"altastor\\web\\task-1": SAMBA_SESSION})

        with Smbcacls(self.access, timeout=5) as acl:
            open_session(acl, self.session, HOST)

        write = fake.calls[-1]
        self.assertIn("--set-security-info=4", write)
        self.assertEqual(write[write.index("-S") + 1], "D:ARAI" + SAMBA_OPENED.split("D:AI", 1)[1])

    def test_a_lock_limits_every_item_takes_ownership_and_reads_everything_back(self) -> None:
        fake = self.server()

        with Smbcacls(self.access, timeout=5) as acl:
            report = lock_session(acl, self.session, HOST, CORE)

        self.assertEqual((report.items, report.changed, report.owned), (5, 5, 4))
        for path, text in fake.descriptors.items():
            with self.subTest(path=path):
                self.assertEqual(lock_problems(SecurityDescriptor.parse(text), HOST, CORE), [])
        self.assertEqual(report.calls, 5 + 5 + 4 + 5)

    def test_a_server_whose_owner_entries_follow_the_owner_keeps_the_deny_entry_for_the_host(self) -> None:
        fake = self.server()
        fake.owner_entries_follow_owner = True

        with Smbcacls(self.access, timeout=5) as acl:
            report = lock_session(acl, self.session, HOST, CORE)

        self.assertEqual((report.items, report.changed, report.owned), (5, 5, 4))
        for path, text in fake.descriptors.items():
            with self.subTest(path=path):
                descriptor = SecurityDescriptor.parse(text)
                self.assertEqual(lock_problems(descriptor, HOST, CORE), [])
                self.assertFalse([ace for ace in descriptor.aces if ace.kind == "D" and ace.sid == CORE])

    def test_the_owner_changes_before_the_dacl_is_written(self) -> None:
        fake = self.server()

        with Smbcacls(self.access, timeout=5) as acl:
            lock_session(acl, self.session, HOST, CORE)

        item = "altastor\\web\\task-1\\disk0.abrd"
        steps = ["owner" if "-C" in call else "dacl" for call in fake.calls if call[2] == item and ("-C" in call or "-S" in call)]
        self.assertEqual(steps, ["owner", "dacl"])

    def test_an_item_locked_but_still_owned_by_the_host_gets_its_dacl_written_again_after_the_owner_change(self) -> None:
        locked_by_host = f"O:{HOST}G:{GROUP}D:AI(D;;0xd0156;;;{HOST})(A;ID;0x1200a9;;;{HOST})(A;ID;FA;;;{CORE})"
        fake = self.server(**{"altastor\\web\\task-1\\disk0.abrd": locked_by_host})
        fake.owner_entries_follow_owner = True
        fake.owner_entries["altastor\\web\\task-1\\disk0.abrd"] = [0]

        with Smbcacls(self.access, timeout=5) as acl:
            lock_session(acl, self.session, HOST, CORE)

        descriptor = SecurityDescriptor.parse(fake.descriptors["altastor\\web\\task-1\\disk0.abrd"])
        self.assertEqual((descriptor.owner, descriptor.aces[0].kind, descriptor.aces[0].sid), (CORE, "D", HOST))

    def test_an_item_whose_owner_cannot_change_still_has_the_host_limited(self) -> None:
        item = "altastor\\web\\task-1\\disk0.abrd"
        fake = self.server()
        fake.refuse_owner.add(item)

        with Smbcacls(self.access, timeout=5) as acl, self.assertRaisesRegex(SmbAclError, "Cannot take ownership"):
            lock_session(acl, self.session, HOST, CORE)

        descriptor = SecurityDescriptor.parse(fake.descriptors[item])
        self.assertEqual((descriptor.owner, descriptor.aces[0].kind, descriptor.aces[0].sid), (HOST, "D", HOST))
        self.assertEqual(lock_problems(descriptor, HOST, None), [])

    def test_a_second_lock_only_reads(self) -> None:
        self.server()
        with Smbcacls(self.access, timeout=5) as acl:
            lock_session(acl, self.session, HOST, CORE)
            report = lock_session(acl, self.session, HOST, CORE)

        self.assertEqual((report.changed, report.owned, report.calls), (0, 0, 10))

    def test_a_server_that_keeps_the_host_as_owner_fails_the_lock_by_name(self) -> None:
        fake = self.server()
        fake.ignore_owner = True

        with Smbcacls(self.access, timeout=5) as acl, self.assertRaises(SmbAclError) as raised:
            lock_session(acl, self.session, HOST, CORE)

        message = str(raised.exception)
        first = "The session is not locked: \\\\nas.example.test\\AbrBackups\\altastor\\web\\task-1\\sub: "
        self.assertTrue(message.startswith(first))
        self.assertIn(f"task-1\\disk0.abrd: it is owned by {HOST}, not by the repository's account", message)
        self.assertTrue(message.endswith("; and 1 more"))

    def test_a_refused_write_names_the_item_and_the_status(self) -> None:
        fake = self.server()
        fake.refuse["altastor\\web\\task-1\\disk0.abri"] = "NT_STATUS_ACCESS_DENIED"

        with Smbcacls(self.access, timeout=5) as acl, self.assertRaises(SmbAclError) as raised:
            lock_session(acl, self.session, HOST, CORE)

        self.assertEqual(
            str(raised.exception),
            "Cannot read the permissions of \\\\nas.example.test\\AbrBackups\\altastor\\web\\task-1\\disk0.abri: "
            "NT_STATUS_ACCESS_DENIED",
        )

    def test_a_missing_smbcacls_or_a_silent_server_is_said_plainly(self) -> None:
        for error, message in (
            (FileNotFoundError(2, "No such file"), "smbcacls is not installed on this server (package smbclient)"),
            (subprocess.TimeoutExpired("smbcacls", 5), "nas.example.test did not answer within 5 s"),
        ):
            with self.subTest(message=message), patch.object(smb_acl.subprocess, "run", side_effect=error):
                with Smbcacls(self.access, timeout=5) as acl, self.assertRaises(SmbAclError) as raised:
                    acl.read(self.session)
                self.assertIn(message, str(raised.exception))

    def test_accounts_are_looked_up_as_users_on_samba_and_windows(self) -> None:
        fake = self.server()
        with Smbcacls(self.access, timeout=5) as acl:
            self.assertEqual(acl.lookup_sid("SAMBATEST\\abr-t-host"), HOST)
            fake.lookup = WINDOWS_LOOKUP
            self.assertEqual(acl.lookup_sid("ALTA\\david.livesey"), "S-1-5-21-1884937018-3731584818-1047026234-1604")
            self.assertEqual(fake.calls[0][-1], 'lookupnames "SAMBATEST\\abr-t-host"')
            for answer, message in (
                (WINDOWS_GROUP_LOOKUP, "Administrators is a local group on nas.example.test, not a user account"),
                ("nobody S-1-22-1-65534 (User: 1)\n", "has no SMB account nobody, only a Unix user"),
                ("", "does not know the account"),
            ):
                with self.subTest(answer=answer):
                    fake.lookup = answer
                    with self.assertRaisesRegex(SmbAclError, message):
                        acl.lookup_sid(answer.split(" ", 1)[0] or "x")

    def test_the_write_probe_says_where_the_account_was_stopped(self) -> None:
        for output, code, expected in (
            ("", 0, None),
            (PROBE_LOGON, 1, smb_acl.ProbeRefusal("logon", "NT_STATUS_LOGON_FAILURE")),
            (PROBE_SHARE, 1, smb_acl.ProbeRefusal("share", "NT_STATUS_ACCESS_DENIED")),
            (PROBE_WRITE, 1, smb_acl.ProbeRefusal("write", "NT_STATUS_ACCESS_DENIED")),
        ):
            with self.subTest(expected=expected), patch.object(
                smb_acl.subprocess, "run", return_value=subprocess.CompletedProcess([], code, "", output)
            ) as run, Smbcacls(self.access, timeout=5) as acl:
                self.assertEqual(smb_acl.write_probe(acl, self.session), expected)
            command = run.call_args.args[0][-1]
            self.assertRegex(command, r'^put "[^"]+/probe" "altastor\\web\\task-1\\abr-write-probe-[0-9a-f]{8}"; del ')

    def test_the_read_probe_lists_the_folder_and_says_where_the_account_was_stopped(self) -> None:
        for output, code, expected in (
            ("", 0, None),
            (PROBE_LOGON, 1, smb_acl.ProbeRefusal("logon", "NT_STATUS_LOGON_FAILURE")),
            (PROBE_SHARE, 1, smb_acl.ProbeRefusal("share", "NT_STATUS_ACCESS_DENIED")),
        ):
            with self.subTest(expected=expected), patch.object(
                smb_acl.subprocess, "run", return_value=subprocess.CompletedProcess([], code, "", output)
            ) as run, Smbcacls(self.access, timeout=5) as acl:
                self.assertEqual(smb_acl.read_probe(acl, self.session), expected)
            self.assertEqual(run.call_args.args[0][-1], 'ls "altastor\\web\\task-1\\*"')

    def test_an_unmapped_name_is_refused_with_the_servers_status(self) -> None:
        with patch.object(
            smb_acl.subprocess,
            "run",
            return_value=subprocess.CompletedProcess([], 0, "result was NT_STATUS_NONE_MAPPED\n", ""),
        ), Smbcacls(self.access, timeout=5) as acl, self.assertRaisesRegex(SmbAclError, "NT_STATUS_NONE_MAPPED"):
            acl.lookup_sid("CORP\\nobody")


class HostWriteTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="abr-host-write-"))
        self.addCleanup(lambda: subprocess.run(["rm", "-rf", str(self.root)], check=False))
        self.session = self.root / "job" / "vm" / "session"
        self.session.mkdir(parents=True)
        self.core = ShareAccess("nas", "Backups", ("repo",), self.root, "abr-core", "CORP", "c")
        self.host = ShareAccess("nas", "Backups", ("repo",), self.root, "abr-hosts", "CORP", "h")
        self.commands: list[tuple[str, str]] = []

    def check(self, answers, *, delete=None, checked=None) -> list[str]:
        def smbclient(acl, commands, what):
            self.commands.append((acl.access.username, commands))
            if acl.access.username == "abr-core":
                return delete
            folder = commands.split('"')[3].rsplit("\\", 1)[0]
            return answers.get(folder)

        with (
            Smbcacls(self.core) as core,
            Smbcacls(self.host) as host,
            patch.object(smb_acl, "smbclient", side_effect=smbclient),
        ):
            return smb_acl.host_write_problems(core, host, self.session, "CORP\\abr-hosts", checked)

    def test_every_folder_up_to_the_repository_is_tried_and_a_refusal_everywhere_is_no_problem(self) -> None:
        denied = smb_acl.ProbeRefusal("write", "NT_STATUS_ACCESS_DENIED")

        problems = self.check({"repo\\job\\vm": denied, "repo\\job": denied, "repo": denied})

        self.assertEqual(problems, [])
        tried = [commands.split('"')[3].rsplit("\\", 1)[0] for _user, commands in self.commands]
        self.assertEqual(tried, ["repo\\job\\vm", "repo\\job", "repo"])

    def test_a_folder_the_host_writes_into_is_named_and_the_core_deletes_the_file(self) -> None:
        denied = smb_acl.ProbeRefusal("write", "NT_STATUS_ACCESS_DENIED")

        problems = self.check({"repo\\job\\vm": denied, "repo\\job": denied, "repo": None})

        self.assertEqual(problems, ["it can write into \\\\nas\\Backups\\repo"])
        written = self.commands[2][1].split('"')[3]
        self.assertEqual(self.commands[3], ("abr-core", f'del "{written}"'))

    def test_a_server_that_cannot_be_reached_is_no_pass(self) -> None:
        with self.assertRaisesRegex(SmbAclError, "could not be checked on .*NT_STATUS_IO_TIMEOUT"):
            self.check({"repo\\job\\vm": smb_acl.ProbeRefusal("write", "NT_STATUS_IO_TIMEOUT")})

    def test_a_refused_logon_or_share_is_no_pass_and_is_not_tried_again_in_the_pass(self) -> None:
        for refusal in (
            smb_acl.ProbeRefusal("logon", "NT_STATUS_LOGON_FAILURE"),
            smb_acl.ProbeRefusal("share", "NT_STATUS_ACCESS_DENIED"),
        ):
            with self.subTest(stage=refusal.stage):
                self.commands.clear()
                checked: dict[str, str] = {}
                with self.assertRaisesRegex(SmbAclError, f"could not be checked .*{refusal.status}"):
                    self.check({"repo\\job\\vm": refusal}, checked=checked)
                with self.assertRaisesRegex(SmbAclError, refusal.status):
                    self.check({}, checked=checked)
                self.assertEqual(len(self.commands), 1)

    def test_another_failure_of_one_folder_does_not_stop_the_rest_of_the_pass(self) -> None:
        checked: dict[str, str] = {}
        with self.assertRaisesRegex(SmbAclError, "NT_STATUS_IO_TIMEOUT"):
            self.check({"repo\\job\\vm": smb_acl.ProbeRefusal("write", "NT_STATUS_IO_TIMEOUT")}, checked=checked)
        denied = smb_acl.ProbeRefusal("write", "NT_STATUS_ACCESS_DENIED")

        answers = {"repo\\job\\vm": denied, "repo\\job": denied, "repo": denied}
        self.assertEqual(self.check(answers, checked=checked), [])

    def test_a_pass_tries_each_folder_once_for_its_sessions(self) -> None:
        denied = smb_acl.ProbeRefusal("write", "NT_STATUS_ACCESS_DENIED")
        answers = {"repo\\job\\vm": denied, "repo\\job": denied, "repo": None}
        checked: dict[str, str] = {}

        first = self.check(answers, checked=checked)
        second = self.check(answers, checked=checked)

        self.assertEqual(first, second)
        self.assertEqual(len([user for user, _ in self.commands if user == "abr-hosts"]), 3)

    def test_a_check_file_the_core_cannot_delete_is_named(self) -> None:
        denied = smb_acl.ProbeRefusal("write", "NT_STATUS_ACCESS_DENIED")

        problems = self.check({"repo\\job\\vm": denied, "repo\\job": denied, "repo": None}, delete=denied)

        self.assertIn("can write into \\\\nas\\Backups\\repo (its check file abr-write-probe-", problems[0])


if __name__ == "__main__":
    unittest.main()
