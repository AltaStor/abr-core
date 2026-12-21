# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from python.srv.core.mongo_db_wrapper import BACKUPS, REPOSITORIES, TASKS
from python.srv.core.task_executor import TaskStopRequested
from python.srv.plugins.hyperv import hyperv_backup
from python.srv.plugins.pve import pve_backup
from python.srv.plugins.vcenter import vcenter_backup
from python.srv.services import backup_catalog, posix_acl, session_lock, smb_acl
from python.srv.services.api_errors import ApiError
from python.srv.services.smb_acl import LockReport, SmbAclError

HOST_SID = "S-1-5-21-1-2-3-1009"
CORE_SID = "S-1-5-21-1-2-3-1008"


def _repository(root: Path, **metadata: object) -> dict:
    return {
        "id": "repo-1",
        "name": "NAS",
        "type": "smb",
        "path": str(root),
        "metadata": {
            "server": "nas.example.test",
            "share": "AbrBackups",
            "username": "CORP\\abr-core",
            "password": "core-secret",
            "host_username": "CORP\\abr-hosts",
            "host_password": "host-secret",
            **metadata,
        },
    }


class _SessionCase(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="abr-session-lock-"))
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.session = self.root / "web" / "task-1"
        self.session.mkdir(parents=True)
        self.repository = _repository(self.root)
        session_lock._SIDS.clear()
        self.addCleanup(session_lock._SIDS.clear)
        sids = {"CORP\\abr-hosts": HOST_SID, "CORP\\abr-core": CORE_SID}
        lookup = patch.object(smb_acl.Smbcacls, "lookup_sid", side_effect=lambda account: sids[account])
        self.lookup = lookup.start()
        self.addCleanup(lookup.stop)
        above = patch.object(smb_acl, "host_write_problems", return_value=[])
        self.above = above.start()
        self.addCleanup(above.stop)


class OpenTests(_SessionCase):
    def test_a_session_is_opened_for_the_host_account_by_its_sid(self) -> None:
        with patch.object(smb_acl, "open_session") as opened:
            session_lock.open_task_session(self.repository, self.session)

        acl, folder, sid = opened.call_args.args
        self.assertEqual((folder, sid), (self.session, HOST_SID))
        self.assertEqual((acl.access.username, acl.access.domain, acl.access.share), ("abr-core", "CORP", "AbrBackups"))

    def test_a_repository_with_one_account_or_another_type_is_left_alone(self) -> None:
        one_account = _repository(self.root, host_username=None, host_password=None)
        own_share = _repository(self.root, support_hyperv=True)
        with patch.object(smb_acl, "open_session") as opened:
            for repository in (one_account, own_share, {"type": "s3"}, None):
                session_lock.open_task_session(repository, self.session)

        opened.assert_not_called()

    def test_a_session_that_cannot_be_opened_stops_the_backup_with_the_cause(self) -> None:
        refusal = SmbAclError("Cannot change the permissions of \\\\nas\\AbrBackups\\web: NT_STATUS_ACCESS_DENIED")
        with patch.object(smb_acl, "open_session", side_effect=refusal), self.assertRaises(
            hyperv_backup.HyperVBackupError
        ) as raised:
            hyperv_backup._make_task_root(self.repository, self.root / "web" / "task-2")

        self.assertIn("could not be opened for the host account CORP\\abr-hosts", str(raised.exception))
        self.assertIn("NT_STATUS_ACCESS_DENIED", str(raised.exception))

    def test_the_sids_are_looked_up_once_and_again_after_a_while(self) -> None:
        with patch.object(smb_acl, "open_session"):
            session_lock.open_task_session(self.repository, self.session)
            session_lock.open_task_session(self.repository, self.session)
            self.assertEqual(self.lookup.call_count, 1)
            later = session_lock.time.monotonic() + session_lock.SID_KEEP_SECONDS + 1
            with patch.object(session_lock.time, "monotonic", return_value=later):
                session_lock.open_task_session(self.repository, self.session)

        self.assertEqual(self.lookup.call_count, 2)


class StoredSidTests(_SessionCase):
    def opened_for(self, lock_sids: dict) -> str:
        repository = _repository(self.root, lock_sids=lock_sids)
        with patch.object(smb_acl, "open_session") as opened:
            session_lock.open_task_session(repository, self.session)
        return opened.call_args.args[2]

    def test_the_sids_the_repository_check_kept_are_used_without_a_lookup(self) -> None:
        kept = {"host_account": "CORP\\abr-hosts", "host": "S-1-5-21-7-7-7-1009", "core_account": "CORP\\abr-core"}

        self.assertEqual(self.opened_for(kept), "S-1-5-21-7-7-7-1009")
        self.lookup.assert_not_called()

    def test_an_account_renamed_since_the_check_is_looked_up(self) -> None:
        kept = {"host_account": "CORP\\old-hosts", "host": "S-1-5-21-7-7-7-1009"}

        self.assertEqual(self.opened_for(kept), HOST_SID)
        self.lookup.assert_called_once_with("CORP\\abr-hosts")


class CheckShareTests(_SessionCase):
    def check(self, report: smb_acl.ProbeReport | Exception, repository: dict | None = None) -> dict | None:
        effect = {"side_effect": report} if isinstance(report, Exception) else {"return_value": report}
        with patch.object(smb_acl, "probe_share", **effect) as self.probe:
            return session_lock.check_share(repository or self.repository)

    def test_a_share_that_locks_passes_with_the_sids_of_both_accounts(self) -> None:
        sids = {"host": HOST_SID, "core": CORE_SID}

        check = self.check(smb_acl.ProbeReport(sids, None, 21, 1.4))

        self.assertEqual((check["name"], check["status"], check["sids"]), ("session_lock", "ok", sids))
        core, host = self.probe.call_args.args
        self.assertEqual((core.access.username, host.access.username), ("abr-core", "abr-hosts"))
        self.assertEqual(host.access.password, "host-secret")
        self.assertEqual(self.probe.call_args.kwargs, {"host_name": "CORP\\abr-hosts", "core_name": "CORP\\abr-core"})

    def test_a_probe_folder_left_behind_is_a_warning_to_remove_it(self) -> None:
        check = self.check(smb_acl.ProbeReport({"host": HOST_SID, "core": CORE_SID}, "\\\\nas\\p", 21, 1.4))

        self.assertEqual(check["status"], "warning")
        self.assertTrue(check["message"].endswith("probe folder \\\\nas\\p could not be removed: remove it by hand"))

    def test_an_unmet_expectation_fails_the_check_with_its_fix(self) -> None:
        refusal = smb_acl.ProbeFailed("the host account CORP\\abr-hosts can write into the repository's folder")

        check = self.check(refusal)

        self.assertEqual(check["status"], "failed")
        self.assertEqual(
            check["message"],
            "Backup sessions cannot be locked: the host account CORP\\abr-hosts can write into the repository's folder",
        )

    def test_a_host_password_the_server_cannot_read_fails_the_check(self) -> None:
        check = self.check(smb_acl.ProbeReport({}, None, 0, 0), _repository(self.root, host_password="abr-enc:v1:x"))

        self.assertIn("the password of the host account CORP\\abr-hosts cannot be read", check["message"])
        self.probe.assert_not_called()

    def test_outside_lock_mode_there_is_nothing_to_check(self) -> None:
        for repository in (_repository(self.root, host_username=None, host_password=None), {"type": "s3"}):
            with self.subTest(repository=repository):
                self.assertIsNone(self.check(smb_acl.ProbeReport({}, None, 0, 0), repository))


class LockTests(_SessionCase):
    def test_a_locked_session_is_recorded_with_what_it_took(self) -> None:
        with patch.object(smb_acl, "lock_session", return_value=LockReport(4, 4, 3, 16, 0.84)) as locked:
            state = session_lock.lock_task_session(self.repository, self.session)

        self.assertEqual(locked.call_args.args[1:], (self.session, HOST_SID, CORE_SID))
        self.assertEqual((state["state"], state["items"], state["seconds"]), ("locked", 4, 0.84))
        self.assertIsNone(session_lock.lock_warning(state))
        self.assertEqual(session_lock.lock_message(state), "Locked the session against the hosts: 4 items in 0.84 s")

    def test_the_folders_above_are_checked_as_the_host_account_after_the_lock(self) -> None:
        with patch.object(smb_acl, "lock_session", return_value=LockReport(4, 4, 3, 16, 0.84)):
            state = session_lock.lock_task_session(self.repository, self.session)

        core, host, session, host_name, checked = self.above.call_args.args
        self.assertIsNone(checked)
        self.assertEqual((core.access.username, host.access.username), ("abr-core", "abr-hosts"))
        self.assertEqual((session, host_name, state["state"]), (self.session, "CORP\\abr-hosts", "locked"))

    def test_a_host_that_can_write_above_the_session_fails_the_lock_with_the_fix(self) -> None:
        self.above.return_value = ["it can write into \\\\nas.example.test\\AbrBackups\\web"]
        with patch.object(smb_acl, "lock_session", return_value=LockReport(4, 4, 3, 16, 0.84)):
            state = session_lock.lock_task_session(self.repository, self.session)

        self.assertEqual(state["state"], "failed")
        self.assertIn("the host account CORP\\abr-hosts could still rename or delete the folders", state["error"])
        self.assertIn("give them no more than Read & execute on the repository's folder", state["error"])
        self.assertIn("This server tries again every 15 minutes", session_lock.lock_warning(state))

    def test_a_host_password_the_server_cannot_read_still_locks_but_fails_the_check_above(self) -> None:
        repository = _repository(self.root, host_password="abr-enc:v1:unreadable")
        with patch.object(smb_acl, "lock_session", return_value=LockReport(4, 4, 3, 16, 0.84)) as locked:
            state = session_lock.lock_task_session(repository, self.session)

        locked.assert_called_once()
        self.assertEqual(state["state"], "failed")
        self.assertIn(
            "its files are, but the folders above it could not be checked as the host account: the password of the "
            "host account CORP\\abr-hosts cannot be read",
            state["error"],
        )

    def test_the_background_pass_checks_each_folder_above_once_for_a_repository(self) -> None:
        second = self.root / "web" / "task-2"
        second.mkdir()
        points = [{"id": "p1", "session": self.session}, {"id": "p2", "session": second}]
        seen = []
        self.above.side_effect = lambda core, host, session, name, checked: seen.append(id(checked)) or []
        with (
            patch.object(session_lock, "catalog_records", return_value=[self.repository]),
            patch.object(session_lock, "pending_points", return_value=points),
            patch.object(session_lock, "_point_session", side_effect=lambda point: point["session"]),
            patch.object(session_lock, "_record"),
            patch.object(smb_acl, "lock_session", return_value=LockReport(4, 4, 3, 16, 0.84)),
        ):
            counts = session_lock.lock_pending_sessions()

        self.assertEqual(counts["locked"], 2)
        self.assertEqual(len(set(seen)), 1)

    def test_a_lock_that_fails_keeps_the_backup_and_says_it_is_tried_again(self) -> None:
        with patch.object(smb_acl, "lock_session", side_effect=SmbAclError("The session is not locked: x")):
            state = session_lock.lock_task_session(self.repository, self.session)

        self.assertEqual((state["state"], state["error"]), ("failed", "The session is not locked: x"))
        self.assertEqual(
            session_lock.lock_warning(state),
            "The backup is kept, but its session could not be locked against the hosts: The session is not locked: "
            "x. This server tries again every 15 minutes",
        )

    def test_a_password_the_server_cannot_read_fails_the_lock_by_name(self) -> None:
        repository = _repository(self.root, password="abr-enc:v1:unreadable")

        state = session_lock.lock_task_session(repository, self.session)

        self.assertEqual(state["state"], "failed")
        self.assertIn("The password of CORP\\abr-core of repository NAS cannot be read", state["error"])

    def test_both_flows_put_a_failed_lock_among_the_warnings(self) -> None:
        failed = {"state": "failed", "error": "refused", "failed_at": "t"}
        events: list[dict] = []
        with patch.object(session_lock, "lock_task_session", return_value=failed):
            hyperv_warnings: list[str] = []
            state = hyperv_backup._lock_session(
                self.repository, self.session, hyperv_warnings, events.append, "web"
            )
            pve_events: list[tuple] = []
            pve_backup._lock_session(
                self.repository, self.session, lambda *args, **kwargs: pve_events.append((args, kwargs)), "web"
            )

        self.assertIs(state, failed)
        self.assertIn("could not be locked against the hosts: refused", hyperv_warnings[0])
        self.assertEqual(events[0]["warning"]["code"], "session_lock_failed")
        (args, kwargs), = pve_events
        self.assertEqual(args[2], hyperv_warnings[0])
        self.assertEqual(kwargs["log_level"], "warn")
        self.assertEqual(kwargs["warning"], events[0]["warning"])

    def test_a_vsphere_backup_warns_like_the_others_when_its_lock_fails(self) -> None:
        failed = {"state": "failed", "error": "refused", "failed_at": "t"}
        events: list[dict] = []
        with patch.object(session_lock, "lock_task_session", return_value=failed):
            state, stopped = vcenter_backup._lock_session(self.repository, self.session, events.append, "web")

        (event,) = events
        self.assertEqual((state, stopped), (failed, False))
        self.assertEqual(event["log_level"], "warn")
        self.assertEqual(event["warning"]["code"], "session_lock_failed")
        self.assertEqual(event["warning"]["vm_name"], "web")
        self.assertIn("could not be locked against the hosts: refused", event["message"])
        self.assertIn("This server tries again every", event["warning"]["message"])

    def test_a_vsphere_backup_says_its_session_is_locked_without_a_warning(self) -> None:
        locked = {"state": "locked", "items": 5, "seconds": 0.1, "locked_at": "t"}
        events: list[dict] = []
        with patch.object(session_lock, "lock_task_session", return_value=locked):
            state, _ = vcenter_backup._lock_session(self.repository, self.session, events.append, "web")

        self.assertIs(state, locked)
        self.assertEqual([("warning" in event, event["message"]) for event in events],
                         [(False, "Locked the session against the hosts: 5 items in 0.1 s")])

    def test_a_vsphere_backup_outside_lock_mode_locks_and_says_nothing(self) -> None:
        events: list[dict] = []
        with patch.object(smb_acl, "lock_session") as locked:
            result = vcenter_backup._lock_session({"type": "s3"}, self.session, events.append, "web")

        self.assertEqual((result, events), ((None, False), []))
        locked.assert_not_called()

    def test_a_stop_while_a_vsphere_lock_is_reported_keeps_its_state(self) -> None:
        failed = {"state": "failed", "error": "refused", "failed_at": "t"}

        def stop(_event: dict) -> None:
            raise TaskStopRequested("stop")

        with patch.object(session_lock, "lock_task_session", return_value=failed):
            self.assertEqual(vcenter_backup._lock_session(self.repository, self.session, stop, "web"), (failed, True))

    def test_outside_lock_mode_nothing_is_locked_or_said(self) -> None:
        warnings: list[str] = []
        with patch.object(smb_acl, "lock_session") as locked:
            state = pve_backup._lock_session({"type": "s3"}, self.session, lambda *args, **kwargs: warnings.append(args), "web")

        self.assertIsNone(state)
        self.assertEqual(warnings, [])
        locked.assert_not_called()


class HostAccessTests(_SessionCase):
    def problem(self, refusal: smb_acl.ProbeRefusal | None, session_folder: str = "") -> str | None:
        with patch.object(smb_acl, "write_probe", return_value=refusal), patch.object(
            smb_acl.Smbcacls, "read", return_value=smb_acl.SecurityDescriptor.parse(session_folder or "D:")
        ):
            return session_lock.host_access_problem(self.repository, self.session)

    def test_each_refusal_is_named_with_its_fix(self) -> None:
        opened = f"D:AI(A;OICI;0x1301bf;;;{HOST_SID})(A;OICIID;FA;;;{CORE_SID})"
        for refusal, folder, words in (
            (smb_acl.ProbeRefusal("logon", "NT_STATUS_LOGON_FAILURE"), "", "abr repo edit --host-password"),
            (smb_acl.ProbeRefusal("share", "NT_STATUS_ACCESS_DENIED"), "", "may not open the share"),
            (smb_acl.ProbeRefusal("write", "NT_STATUS_ACCESS_DENIED"), "", "is not open for the host account"),
            (smb_acl.ProbeRefusal("write", "NT_STATUS_ACCESS_DENIED"), opened, "give it share permission Change"),
        ):
            with self.subTest(refusal=refusal, folder=folder):
                self.assertIn(words, self.problem(refusal, folder))

    def test_a_host_that_can_write_from_here_names_no_cause(self) -> None:
        self.assertIsNone(self.problem(None))
        self.assertIsNone(session_lock.host_access_problem({"type": "s3"}, self.session))


class HostReadTests(_SessionCase):
    def test_a_run_that_reads_names_only_a_refused_logon_or_share_and_never_writes(self) -> None:
        for refusal, words in (
            (smb_acl.ProbeRefusal("logon", "NT_STATUS_LOGON_FAILURE"), "abr repo edit --host-password"),
            (smb_acl.ProbeRefusal("share", "NT_STATUS_ACCESS_DENIED"), "may not open the share"),
            (smb_acl.ProbeRefusal("write", "NT_STATUS_ACCESS_DENIED"), None),
            (None, None),
        ):
            with self.subTest(refusal=refusal), patch.object(smb_acl, "read_probe", return_value=refusal) as read, patch.object(
                smb_acl, "write_probe"
            ) as written, patch.object(smb_acl.Smbcacls, "read") as acl_read:
                problem = session_lock.host_access_problem(self.repository, self.session, writes=False)
            if words is None:
                self.assertIsNone(problem)
            else:
                self.assertIn(words, problem)
            self.assertEqual(read.call_args.args[1], self.session)
            written.assert_not_called()
            acl_read.assert_not_called()


class HostUnreachableTests(_SessionCase):
    def test_a_file_server_this_server_cannot_reach_either_names_no_cause(self) -> None:
        for writes in (True, False):
            for status in ("NT_STATUS_IO_TIMEOUT", "NT_STATUS_HOST_UNREACHABLE", "NT_STATUS_CONNECTION_REFUSED"):
                with self.subTest(writes=writes, status=status), patch.object(
                    smb_acl, "write_probe", return_value=smb_acl.ProbeRefusal("write", status)
                ), patch.object(smb_acl, "read_probe", return_value=smb_acl.ProbeRefusal("write", status)), patch.object(
                    smb_acl.Smbcacls, "read"
                ) as acl_read:
                    self.assertIsNone(session_lock.host_access_problem(self.repository, self.session, writes=writes))
                acl_read.assert_not_called()

    def test_a_local_failure_while_finding_the_cause_keeps_the_message_as_it_was(self) -> None:
        with patch.object(smb_acl, "write_probe", side_effect=OSError("No space left on device")), self.assertLogs(
            session_lock.LOGGER, "WARNING"
        ):
            self.assertIsNone(session_lock.host_access_problem(self.repository, self.session))


class OwnShareTests(_SessionCase):
    def setUp(self) -> None:
        super().setUp()
        self.own = {
            "id": "repo-own",
            "name": "Local-Repo-1",
            "type": "smb",
            "path": str(self.root),
            "metadata": {
                "support_hyperv": True,
                "share": "abr-k3j9x2qa$",
                "username": "abr-smb-p4m8z1wt",
                "share_protected": True,
            },
        }

    def unprotected(self) -> dict:
        return {**self.own, "metadata": {**self.own["metadata"], "share_protected": False}}

    def test_a_protected_share_of_this_server_is_in_lock_mode_and_an_unprotected_one_is_not(self) -> None:
        self.assertTrue(session_lock.in_lock_mode(self.own))
        self.assertFalse(session_lock.in_lock_mode(self.unprotected()))

    def test_its_sessions_are_opened_and_locked_with_posix_acls_for_the_share_account(self) -> None:
        report = posix_acl.LockReport(3, 3, 0.01)
        with patch.object(posix_acl, "open_session") as opened, patch.object(
            posix_acl, "lock_session", return_value=report
        ) as locked, patch.object(smb_acl, "open_session") as smb_opened:
            session_lock.open_task_session(self.own, self.session)
            state = session_lock.lock_task_session(self.own, self.session)

        opened.assert_called_once_with(self.session, "abr-smb-p4m8z1wt")
        locked.assert_called_once_with(self.session, "abr-smb-p4m8z1wt")
        smb_opened.assert_not_called()
        self.assertEqual((state["state"], state["items"]), ("locked", 3))

    def test_only_a_protected_share_of_this_server_is_closed_before_the_manifest(self) -> None:
        with patch.object(posix_acl, "close_session") as closed:
            session_lock.close_task_session(self.own, self.session)
            session_lock.close_task_session(self.repository, self.session)
            session_lock.close_task_session({"type": "s3"}, self.session)
            session_lock.close_task_session(None, self.session)

        closed.assert_called_once_with(self.session, "abr-smb-p4m8z1wt")

    def test_a_session_that_cannot_be_closed_is_logged_and_the_backup_goes_on(self) -> None:
        refusal = posix_acl.PosixAclError("cannot change the ACL of the session")
        with patch.object(posix_acl, "close_session", side_effect=refusal), self.assertLogs(session_lock.LOGGER, "WARNING") as logged:
            session_lock.close_task_session(self.own, self.session)

        self.assertIn("cannot change the ACL of the session", logged.output[0])

    def test_a_session_that_cannot_be_opened_names_the_share_account(self) -> None:
        refusal = posix_acl.PosixAclError("the file system of /srv does not keep POSIX ACLs")
        with patch.object(posix_acl, "open_session", side_effect=refusal), self.assertRaises(
            session_lock.SessionLockError
        ) as raised:
            session_lock.open_task_session(self.own, self.session)

        self.assertIn("could not be opened for the share account abr-smb-p4m8z1wt", str(raised.exception))

    def test_a_lock_that_fails_is_recorded_for_the_background_pass(self) -> None:
        with patch.object(posix_acl, "lock_session", side_effect=posix_acl.PosixAclError("not locked")):
            state = session_lock.lock_task_session(self.own, self.session)

        self.assertEqual((state["state"], state["error"]), ("failed", "not locked"))

    def test_a_session_not_open_for_the_share_account_is_the_cause_of_a_refused_write(self) -> None:
        with patch.object(posix_acl, "is_open", return_value=False):
            problem = session_lock.host_access_problem(self.own, self.session)
        self.assertIn("is not open for the share account abr-smb-p4m8z1wt", problem)
        with patch.object(posix_acl, "is_open", return_value=True):
            self.assertIsNone(session_lock.host_access_problem(self.own, self.session))

    def test_a_run_that_reads_a_share_of_this_server_asks_nothing(self) -> None:
        with patch.object(posix_acl, "is_open") as asked:
            self.assertIsNone(session_lock.host_access_problem(self.own, self.session, writes=False))
        asked.assert_not_called()

    def test_the_repository_check_leaves_a_share_of_this_server_to_its_share_check(self) -> None:
        with patch.object(smb_acl, "probe_share") as probed:
            self.assertIsNone(session_lock.check_share(self.own))

        probed.assert_not_called()

    def test_the_view_says_whether_the_sessions_are_locked_and_how_to_lock_them(self) -> None:
        protected = session_lock.protection_view(self.own)
        unprotected = session_lock.protection_view(self.unprotected())

        self.assertEqual((protected["enabled"], protected["hosts_account"]), (True, "abr-smb-p4m8z1wt"))
        self.assertIn("Backup sessions are locked after each backup", protected["message"])
        self.assertFalse(unprotected["enabled"])
        self.assertIn("abr repo share protect on locks each session after its backup", unprotected["message"])


class CatalogTests(_SessionCase):
    def setUp(self) -> None:
        super().setUp()
        for store in (BACKUPS, REPOSITORIES, TASKS):
            store.clear()
            self.addCleanup(store.clear)
        REPOSITORIES["repo-1"] = self.repository

    def _point(self, point_id: str, folder: Path, state: dict | None = None) -> None:
        BACKUPS[point_id] = {
            "id": point_id,
            "repository_id": "repo-1",
            "artifact": {"backup_root": str(folder)},
            **({"session_lock": state} if state else {}),
        }

    def test_a_restore_point_keeps_the_lock_state_of_its_session(self) -> None:
        state = {"state": "locked", "locked_at": "2026-12-03T10:00:00+00:00", "items": 4, "seconds": 0.8}
        task = {
            "id": "task-1",
            "task_type": "backup",
            "status": "completed",
            "result": {"repository_id": "repo-1", "backup_root": str(self.session), "session_lock": state},
        }

        point = backup_catalog.register_backup_from_completed_task(task)

        self.assertEqual(point["session_lock"], state)

    def test_a_catalog_that_refuses_the_write_leaves_the_lock_states_and_says_so(self) -> None:
        state = {"state": "locked", "locked_at": "2026-12-03T10:00:00+00:00", "items": 4, "seconds": 0.8}
        self._point("p-1", self.session, state)
        self._point("p-2", self.session, state)
        refused = ApiError(503, "catalog_unavailable", "The catalog is unavailable.")

        with (
            patch.object(session_lock, "persist_backup", side_effect=refused) as persist,
            self.assertLogs(session_lock.LOGGER, "WARNING") as logged,
        ):
            forgotten = session_lock.forget_locks("repo-1")

        self.assertEqual(forgotten, 0)
        persist.assert_called_once()
        self.assertEqual(BACKUPS["p-1"]["session_lock"], state)
        self.assertIn("2 restore points are still recorded as locked", logged.output[0])

    def _task(self, task_id: str, repository_id: str = "repo-1", **result: object) -> dict:
        return {
            "id": task_id,
            "task_type": "backup",
            "status": "completed",
            "parameters": {"repository_id": repository_id},
            "result": {"backup_root": str(self.session), **result},
        }

    def test_a_session_this_server_wrote_wakes_the_pass_at_once(self) -> None:
        with patch.object(session_lock, "request_lock_pass") as woken:
            point = backup_catalog.register_backup_from_completed_task(self._task("synthetic-1"))

        self.assertNotIn("session_lock", point)
        woken.assert_called_once_with()

    def test_a_session_with_a_lock_state_or_outside_lock_mode_does_not_wake_the_pass(self) -> None:
        REPOSITORIES["repo-2"] = {**_repository(self.root), "id": "repo-2", "metadata": {"username": "x"}}
        tasks = [
            self._task("hyperv-1", session_lock={"state": "locked", "locked_at": "t"}),
            self._task("hyperv-2", session_lock={"state": "failed", "error": "refused"}),
            self._task("vmware-1", repository_id="repo-2"),
        ]
        with patch.object(session_lock, "request_lock_pass") as woken:
            points = [backup_catalog.register_backup_from_completed_task(task) for task in tasks]

        self.assertEqual([point["repository_id"] for point in points], ["repo-1", "repo-1", "repo-2"])
        woken.assert_not_called()

    def test_the_pass_locks_what_is_not_locked_and_skips_the_rest(self) -> None:
        gone = self.root / "web" / "gone"
        done = self.root / "web" / "done"
        done.mkdir()
        self._point("new", self.session)
        self._point("failed", done, {"state": "failed", "error": "x"})
        self._point("locked", done, {"state": "locked", "locked_at": "t"})
        self._point("gone", gone)
        REPOSITORIES["repo-2"] = {**_repository(self.root), "id": "repo-2", "metadata": {"username": "x"}}
        BACKUPS["other"] = {"id": "other", "repository_id": "repo-2", "artifact": {"backup_root": str(done)}}
        report = LockReport(2, 2, 1, 8, 0.2)
        with patch.object(smb_acl, "lock_session", return_value=report) as locked:
            counts = session_lock.lock_pending_sessions()

        self.assertEqual(counts, {"locked": 2, "failed": 0, "missing": 1})
        self.assertEqual(sorted(call.args[1].name for call in locked.call_args_list), ["done", "task-1"])
        self.assertEqual(BACKUPS["new"]["session_lock"]["state"], "locked")
        self.assertEqual(BACKUPS["failed"]["session_lock"]["state"], "locked")
        self.assertNotIn("session_lock", BACKUPS["gone"])
        self.assertNotIn("session_lock", BACKUPS["other"])

    def test_the_repository_view_counts_sessions_not_locked_yet(self) -> None:
        self._point("new", self.session)
        self._point("failed", self.session, {"state": "failed", "error": "x"})
        self._point("locked", self.session, {"state": "locked", "locked_at": "t"})

        view = session_lock.protection_view(self.repository)

        self.assertEqual(view["sessions"], {"locked": 1, "pending": 1, "failed": 1})
        self.assertTrue(view["message"].endswith(
            ". 2 of 3 sessions are not locked yet, 1 after a failed attempt; this server locks them in the background"
        ))

    def test_a_lock_that_fails_again_is_recorded_for_the_next_pass(self) -> None:
        self._point("new", self.session)
        with patch.object(smb_acl, "lock_session", side_effect=SmbAclError("refused")):
            counts = session_lock.lock_pending_sessions()

        self.assertEqual(counts["failed"], 1)
        self.assertEqual(BACKUPS["new"]["session_lock"]["error"], "refused")
        self.assertEqual([point["id"] for point in session_lock.pending_points("repo-1")], ["new"])

    def test_an_imported_session_outside_the_repository_is_not_locked_and_says_why(self) -> None:
        elsewhere = Path(tempfile.mkdtemp(prefix="abr-session-lock-elsewhere-"))
        self.addCleanup(shutil.rmtree, elsewhere, ignore_errors=True)
        imported = elsewhere / "web" / "task-9"
        imported.mkdir(parents=True)
        self._point("imported", imported)
        self._point("new", self.session)
        report = LockReport(2, 2, 1, 8, 0.2)
        with patch.object(smb_acl, "lock_session", return_value=report) as locked, self.assertLogs(
            "python.srv.services.session_lock", "INFO"
        ):
            counts = session_lock.lock_pending_sessions()

        self.assertEqual([call.args[1] for call in locked.call_args_list], [self.session])
        self.assertEqual(counts, {"locked": 1, "failed": 1, "missing": 0})
        state = BACKUPS["imported"]["session_lock"]
        self.assertEqual((state["state"], state["reason"]), ("failed", "outside_repository"))
        self.assertIn(f"its folder {imported} is outside the repository's folder {self.root.resolve()}", state["error"])
        self.assertIn("Copy the chain into the repository's folder and import it from there", state["error"])

        with patch.object(smb_acl, "lock_session") as locked:
            again = session_lock.lock_pending_sessions()

        locked.assert_not_called()
        self.assertEqual(again, {"locked": 0, "failed": 0, "missing": 0})
        self.assertIs(BACKUPS["imported"]["session_lock"], state)
        view = session_lock.protection_view(self.repository)
        self.assertEqual(view["sessions"], {"locked": 1, "pending": 0, "failed": 1})
        self.assertTrue(view["message"].endswith(
            "only Read on the backups written before. 1 imported session lies outside the repository's folder and is "
            "not locked"
        ))

    def test_an_imported_session_in_the_repository_folder_is_locked(self) -> None:
        self._point("imported", self.session)
        with patch.object(smb_acl, "lock_session", return_value=LockReport(2, 2, 1, 8, 0.2)) as locked:
            session_lock.lock_pending_sessions()

        locked.assert_called_once()
        self.assertEqual(BACKUPS["imported"]["session_lock"]["state"], "locked")

    def test_a_folder_of_this_server_outside_its_share_is_never_changed(self) -> None:
        own = {
            "id": "repo-own",
            "name": "Local-Repo-1",
            "path": str(self.root / "web"),
            "metadata": {"support_hyperv": True, "share": "abr-k3j9x2qa$", "username": "abr-smb-p4m8z1wt", "share_protected": True},
        }
        other = self.root / "other-repo" / "task-1"
        other.mkdir(parents=True)
        with patch.object(posix_acl, "lock_session") as locked:
            state = session_lock.lock_task_session(own, other)
            inside = session_lock.lock_task_session(own, self.session)

        self.assertEqual(state["reason"], "outside_repository")
        self.assertEqual([call.args[0] for call in locked.call_args_list], [self.session])
        self.assertNotIn("reason", inside)


if __name__ == "__main__":
    unittest.main()
