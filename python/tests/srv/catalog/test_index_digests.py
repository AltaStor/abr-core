# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""The digest of a disk backup's index: how a manifest records it, and what is refused when the index has another."""

from __future__ import annotations

import hashlib
import io
import json
import pathlib
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from python.srv.core import storage_tool
from python.srv.core.mongo_db_wrapper import BACKUPS, REPOSITORIES
from python.srv.core.storage_tool import StorageToolError, reported_index_digest
from python.srv.plugins.hyperv import hyperv_restore, vhdx_tool
from python.srv.plugins.pve import pve_restore
from python.srv.plugins.vcenter import vcenter_restore
from python.srv.services import restore_chains, session_manifests, synthetic_full
from python.srv.services.api_errors import ApiError
from python.srv.services.engine import chain_verify, point_records, restore_start
from python.srv.services.session_manifests import INDEX_SIGNATURE
from python.tests.srv.catalog.test_session_manifests import _Repository
from python.tests.srv.s3_keys import S3_KEYS

FULL, INCREMENT, OTHER = "a" * 64, "b" * 64, "c" * 64
S3 = {"id": "repo-s3", "name": "Bucket", "type": "s3", "metadata": {"s3": {"bucket": "backups", **S3_KEYS}}}


def index_bytes(header: bytes, records: bytes) -> bytes:
    return INDEX_SIGNATURE + header.ljust(4088, b"\0") + records


class _Points(_Repository):
    """Restore points of one VM, each with one disk whose tool reported the digest of its index."""

    def setUp(self) -> None:
        super().setUp()
        REPOSITORIES["repo-s3"] = S3
        self.enterContext(patch.object(session_manifests, "INDEX_READ_PAUSE_SECONDS", 0))
        self.enterContext(patch.object(chain_verify, "list_disk_tool_backups", return_value=["scsi0"]))
        self.verified = self.enterContext(patch.object(chain_verify, "verify_disk_tool_backup", return_value=None))

    def point(self, point_id: str, *, parent: str | None = None, digest: str | None = None, s3: bool = False) -> Path:
        folder = self.root / "job-1" / "vm-1" / point_id
        folder.mkdir(parents=True)
        index = index_bytes(point_id.encode(), b"records of " + point_id.encode())
        (folder / "scsi0.abri").write_bytes(index)
        digest = hashlib.sha256(index).hexdigest() if digest is None else digest
        repository = S3 if s3 else self.repository
        disk = {
            "disk_key": "d1",
            "disk_label": "Hard disk 1",
            "abr_path": f"job-1/vm-1/{point_id}" if s3 else str(folder),
            "abr_backup_name": "scsi0",
            "store_mode": "incremental" if parent else "full",
            **reported_index_digest({"index_digest": digest}),
        }
        manifest = {"point_id": point_id, "disks": [disk]}
        with patch.object(session_manifests, "save_manifest", return_value=None):
            session_manifests.write_session_manifest(repository, disk["abr_path"], manifest, [])
        self.addCleanup(session_manifests.drop_manifest, point_id)
        BACKUPS[point_id] = point_records.normalize_backup_point(
            {
                "id": point_id,
                "chain_id": "chain-1",
                "job_id": "job-1",
                "vm_id": "vm-1",
                "repository_id": repository["id"],
                "repository_type": repository["type"],
                "execution_type": "Incremental" if parent else "ActiveFull",
                "full_backup": parent is None,
                "parent_point_id": parent,
                "status": "available",
                "created_at": f"2026-06-0{len(BACKUPS) + 1}T12:00:00+00:00",
                "artifact": {"session": f"job-1/vm-1/{point_id}", "disks": [dict(disk)]},
            }
        )
        return folder

    def recorded(self, point_id: str) -> str:
        manifest = session_manifests.stored_manifest(point_id) or {}
        return session_manifests.recorded_index_digest(manifest, manifest["disks"][0])


class RecordingTests(_Points):
    def test_a_manifest_records_the_digest_the_tool_reported_for_its_own_point(self) -> None:
        folder = self.point("p1")

        entry = session_manifests.stored_manifest("p1")["disks"][0]
        self.assertEqual(entry["index_digest"], hashlib.sha256((folder / "scsi0.abri").read_bytes()).hexdigest())
        self.assertEqual(entry["index_digest_point"], "p1")
        self.assertIn("index_sha256", entry)

    def test_s3_records_it_too_and_no_fingerprint_of_the_header(self) -> None:
        self.point("p1", s3=True)

        self.assertTrue(self.recorded("p1"))
        self.assertNotIn("index_sha256", session_manifests.stored_manifest("p1")["disks"][0])

    def test_an_older_tool_reports_none_and_only_the_header_is_recorded(self) -> None:
        self.point("p1", digest="")

        entry = session_manifests.stored_manifest("p1")["disks"][0]
        self.assertNotIn("index_digest", entry)
        self.assertNotIn("index_digest_point", entry)
        self.assertIn("index_sha256", entry)

    def test_something_else_than_a_digest_is_not_taken(self) -> None:
        for reported in ("", "abc", "g" * 64, None, 7):
            with self.subTest(reported=reported):
                self.assertEqual(
                    reported_index_digest({"index_digest": reported}),
                    {"index_digest": None, "index_digest_point": None},
                )

    def test_a_digest_carried_over_from_another_points_entry_does_not_count(self) -> None:
        self.point("p1")
        carried = session_manifests.stored_manifest("p1")["disks"][0]

        # v26.12 writes the merged point with the fields of the entries it read, this one among them
        merged_by_v26_12 = {"point_id": "p2", "disks": [carried]}
        self.assertEqual(session_manifests.recorded_index_digest(merged_by_v26_12, carried), "")

        manifest = {"point_id": "p2", "disks": [dict(carried)]}
        session_manifests._record_disk_fingerprints(S3, "job-1/vm-1/p2", manifest)
        self.assertNotIn("index_digest", manifest["disks"][0])


class RefusalTests(_Points):
    def refusal(self, point_id: str) -> ApiError:
        with self.assertLogs("python.srv.services.engine.restore_targets", "WARNING"), self.assertRaises(
            ApiError
        ) as raised:
            restore_start.ensure_restore_point_available(BACKUPS[point_id])
        return raised.exception

    def test_a_record_changed_behind_an_untouched_header_is_found_by_restore_and_verify(self) -> None:
        folder = self.point("p1")
        self.point("p2", parent="p1")
        restore_start.ensure_restore_point_available(BACKUPS["p2"])
        (folder / "scsi0.abri").write_bytes(index_bytes(b"p1", b"records of others"))

        refused = self.refusal("p2")
        self.assertEqual((refused.status_code, refused.code), (409, "restore_point_foreign_files"))
        self.assertIn("The backup files of disk Hard disk 1", refused.message)
        self.assertIn("are not the ones restore point p1 wrote", refused.message)

        report = chain_verify.verify_backup_chain("chain-1")
        self.assertEqual([error["point_id"] for error in report["errors"]], ["p1"])
        self.assertEqual([BACKUPS[point]["status"] for point in ("p1", "p2")], ["corrupt", "corrupt"])

    def test_a_point_that_has_only_the_fingerprint_of_the_header_is_judged_by_it(self) -> None:
        folder = self.point("p1", digest="")
        (folder / "scsi0.abri").write_bytes(index_bytes(b"p1", b"records of others"))
        restore_start.ensure_restore_point_available(BACKUPS["p1"])

        (folder / "scsi0.abri").write_bytes(index_bytes(b"another full", b"records of p1"))
        self.assertIn("are not the ones restore point p1 wrote", self.refusal("p1").message)

    def test_pages_an_smb_client_still_holds_as_zeros_are_read_again(self) -> None:
        folder = self.point("p1")
        index = (folder / "scsi0.abri").read_bytes()
        stale = index[:4096] + bytes(len(index) - 4096)
        recorded = session_manifests.RecordedIndex(digest=self.recorded("p1"))

        with patch.object(session_manifests, "open", create=True, side_effect=[io.BytesIO(stale), io.BytesIO(index)]):
            self.assertFalse(session_manifests.foreign_disk_files(self.repository, str(folder), "scsi0", recorded))

    def test_an_index_that_is_gone_is_left_to_the_restore_to_report(self) -> None:
        folder = self.point("p1")
        (folder / "scsi0.abri").unlink()

        restore_start.ensure_restore_point_available(BACKUPS["p1"])


class S3RefusalTests(_Points):
    def setUp(self) -> None:
        super().setUp()
        self.takes_digests = self.enterContext(
            patch.object(session_manifests, "disk_tool_takes_index_digests", return_value=True)
        )
        self.info = self.enterContext(patch.object(session_manifests, "read_storage_backup_info"))
        self.info.side_effect = lambda repository, folder, name, **_: {"index_digest": self.stored[folder]}
        self.stored = {"job-1/vm-1/p1": FULL, "job-1/vm-1/p2": INCREMENT}
        self.point("p1", digest=FULL, s3=True)
        self.point("p2", digest=INCREMENT, parent="p1", s3=True)

    def test_the_files_of_another_full_in_s3_are_refused_before_the_restore_starts(self) -> None:
        restore_start.ensure_restore_point_available(BACKUPS["p2"])
        self.stored["job-1/vm-1/p1"] = OTHER

        with self.assertLogs("python.srv.services.engine.restore_targets", "WARNING"), self.assertRaises(
            ApiError
        ) as raised:
            restore_start.ensure_restore_point_available(BACKUPS["p2"])

        self.assertEqual(raised.exception.code, "restore_point_foreign_files")
        self.assertIn("scsi0.abri and .abrd in s3://backups/job-1/vm-1/p1", raised.exception.message)

    def test_verify_marks_them_without_reading_the_data(self) -> None:
        self.stored["job-1/vm-1/p2"] = OTHER

        report = chain_verify.verify_backup_chain("chain-1")

        self.assertEqual([error["point_id"] for error in report["errors"]], ["p2"])
        self.assertEqual(BACKUPS["p2"]["corruption"]["foreign_files"], True)
        self.assertEqual([call.args[1] for call in self.verified.call_args_list], ["job-1/vm-1/p1"])

    def refuse(self, damaged: str, digest: str) -> None:
        """Has the disk tool refuse to open the index in one folder, as it does for a record without a length."""

        def answer(repository: dict, folder: str, name: str, **_: object) -> dict:
            if folder != damaged:
                return {"index_digest": self.stored[folder]}
            error = StorageToolError(f"index record 8 in file {folder}/{name}.abri has no length")
            error.result_stdout = json.dumps({"command": "info", "status": "error", "index_digest": digest})
            raise error

        self.info.side_effect = answer

    def test_an_index_the_tool_refuses_to_open_marks_the_point_and_stops_its_restore(self) -> None:
        self.refuse("job-1/vm-1/p1", OTHER)

        with self.assertLogs("python.srv.services.engine.restore_targets", "WARNING"), self.assertRaises(
            ApiError
        ) as raised:
            restore_start.ensure_restore_point_available(BACKUPS["p2"])
        self.assertEqual(raised.exception.code, "restore_point_foreign_files")

        report = chain_verify.verify_backup_chain("chain-1")

        self.assertEqual([(error["point_id"], error["damaged"]) for error in report["errors"]], [("p1", True)])
        self.assertEqual([BACKUPS[point]["status"] for point in ("p1", "p2")], ["corrupt", "corrupt"])

    def test_a_refused_index_that_is_the_recorded_one_is_left_to_the_verify(self) -> None:
        self.refuse("job-1/vm-1/p1", FULL)

        report = chain_verify.verify_backup_chain("chain-1")

        self.assertEqual(report["errors"], [])
        self.assertIn("job-1/vm-1/p1", [call.args[1] for call in self.verified.call_args_list])

    def test_storage_that_does_not_answer_is_asked_no_more_and_refuses_nothing(self) -> None:
        self.info.side_effect = StorageToolError("connection refused")

        with patch.object(session_manifests, "INDEX_CHECK_CONCURRENCY", 1), self.assertLogs(
            "python.srv.services.session_manifests", "WARNING"
        ) as logs:
            restore_start.ensure_restore_point_available(BACKUPS["p2"])

        self.assertEqual(self.info.call_count, 1)
        self.assertIn("Could not compare the index of backup scsi0", logs.output[0])

    def test_a_tool_that_knows_no_digests_is_not_asked(self) -> None:
        self.takes_digests.return_value = False

        restore_start.ensure_restore_point_available(BACKUPS["p2"])

        self.info.assert_not_called()


class ToolArgumentTests(unittest.TestCase):
    """What the tools are given, so that each compares the indexes itself before it opens a target."""

    def setUp(self) -> None:
        for module in (storage_tool, vcenter_restore, restore_chains):
            self.enterContext(patch.object(module, "disk_tool_takes_index_digests", return_value=True))

    def test_a_backup_without_a_digest_is_a_dash_and_a_chain_without_any_gives_no_option(self) -> None:
        args = storage_tool.index_digest_args([FULL, "", None, INCREMENT], supported=True)

        self.assertEqual(args, ["--index-digest", f"{FULL},-,-,{INCREMENT}"])
        self.assertEqual(storage_tool.index_digest_args(["", None], supported=True), [])
        self.assertEqual(storage_tool.index_digest_args(None, supported=True), [])
        self.assertEqual(storage_tool.index_digest_args([FULL], supported=False), [])

    def layers(self) -> list[dict]:
        return [
            {"abr_path": "vm/t1", "abr_backup_name": "d", "store_mode": "full", "source": "t1", "index_digest": FULL},
            {
                "abr_path": "vm/t2",
                "abr_backup_name": "d",
                "store_mode": "incremental",
                "source": "t2",
                "index_digest": "",
            },
        ]

    def test_a_vsphere_restore_of_a_chain_or_of_one_layer(self) -> None:
        with patch.object(vcenter_restore, "disk_tool_restores_chains", return_value=True):
            (run,) = vcenter_restore._abr_restore_runs(self.layers(), tool_path=pathlib.Path("/tool"), repository=S3)
        for layer, expected in ((run, f"{FULL},-"), (self.layers()[0], FULL)):
            command = vcenter_restore._build_abr_restore_command(
                tool_path=pathlib.Path("/tool"),
                repository=S3,
                abr_path=layer["abr_path"],
                backup_name=layer["abr_backup_name"],
                source_names=layer.get("source_names"),
                index_digests=vcenter_restore.layer_digests(layer),
                remote_datastore_path="[ds] vm/vm.vmdk",
                host="vc.local",
                port=443,
                username="svc",
                password="placeholder",
                thumbprint="AA",
                vm_moref="moref=vm-1",
                transport_mode="nbdssl",
            )
            self.assertEqual(command[command.index("--index-digest") + 1], expected)

    def test_a_hyperv_restore_asks_the_tool_it_deploys(self) -> None:
        with patch.object(vhdx_tool, "restores_chains", return_value=True):
            (run,) = hyperv_restore._restore_runs(self.layers(), S3)
        with patch.object(vhdx_tool, "_local_tool_mentions", return_value=True):
            self.assertEqual(vhdx_tool.index_digest_invocation(run), ["--index-digest", f"{FULL},-"])
            self.assertEqual(vhdx_tool.index_digest_invocation(self.layers()[0]), ["--index-digest", FULL])
            self.assertEqual(vhdx_tool.index_digest_invocation(self.layers()[1]), [])
        with patch.object(vhdx_tool, "_local_tool_mentions", return_value=False):
            self.assertEqual(vhdx_tool.index_digest_invocation(run), [])

    def test_a_proxmox_run_file_lists_them_for_the_disks_that_have_any(self) -> None:
        old = [{**layer, "index_digest": ""} for layer in self.layers()]
        digests = pve_restore.chain_digests({"scsi0": self.layers(), "scsi1": old})
        self.assertEqual(digests, {"scsi0": [FULL, None]})

        run = pve_restore.build_run_file(
            run_id="task-9",
            task_user="abr@pve!abr",
            storage="abr",
            archive="backup/9002/qemu-1795467995",
            target_vmid="120",
            guest_config="",
            firewall_config=None,
            repository={"mode": "s3", "folder": "backups", "path": "vm", "s3": {}},
            secrets={},
            disks=[{"drive": drive, "capacity_bytes": 1 << 30} for drive in ("scsi0", "scsi1")],
            chains={"scsi0": ["t1/d", "t2/d"], "scsi1": ["t1/e", "t2/e"]},
            digests=digests,
            now=datetime(2026, 12, 28, tzinfo=timezone.utc),
        )

        self.assertEqual(run["disks"]["drive-scsi0"]["index_digests"], [FULL, None])
        self.assertNotIn("index_digests", run["disks"]["drive-scsi1"])

    def test_the_plugin_of_a_file_level_restore(self) -> None:
        layers = tuple(
            restore_chains.ChainLayer(point_id=name, folder=f"vm/{name}", name="d", store_mode="", index_digest=digest)
            for name, digest in (("t1", FULL), ("t2", INCREMENT))
        )
        chain = restore_chains.DiskChain(
            name="scsi0", index=1, label="scsi0", capacity_bytes=1, firmware=False, layers=layers
        )

        (arguments,) = restore_chains.plugin_arguments(S3, [chain])
        self.assertEqual(arguments.parameters[-2:], ("chain=t1/d,t2/d", f"index-digest={FULL},{INCREMENT}"))

        with patch.object(restore_chains, "disk_tool_takes_index_digests", return_value=False):
            (arguments,) = restore_chains.plugin_arguments(S3, [chain])
        self.assertEqual(arguments.parameters[-1], "chain=t1/d,t2/d")

    def test_a_merge_or_copy_gives_those_of_the_backups_it_reads_from_the_newest_full_on(self) -> None:
        points = []
        for name, mode, digest in (("t1", "full", OTHER), ("t2", "full", FULL), ("t3", "incremental", INCREMENT)):
            disk = {
                "disk_key": "d1",
                "abr_path": f"vm/{name}",
                "abr_backup_name": "d",
                "store_mode": mode,
                "index_digest": digest,
                "index_digest_point": name,
            }
            session_manifests.store_manifest(name, {"point_id": name, "disks": [disk]})
            self.addCleanup(session_manifests.drop_manifest, name)
            points.append({"id": name, "artifact": {"disks": [disk]}})

        (merge,) = synthetic_full.build_disk_merges(points)

        self.assertEqual(merge["source_names"], ["t2/d", "t3/d"])
        self.assertEqual(merge["source_digests"], [FULL, INCREMENT])
        with patch.object(storage_tool, "run_disk_tool") as run, patch.object(
            storage_tool, "parse_disk_tool_result", return_value={}
        ), patch.object(storage_tool, "_disk_tool_help_mentions", return_value=False):
            storage_tool.copy_disk_tool_chain(
                source_repository=S3,
                source_abr_path=merge["source_path"],
                source_names=merge["source_names"],
                source_digests=merge["source_digests"],
                destination_repository=S3,
                destination_abr_path="vm/t4",
                backup_name="d",
            )
        command = run.call_args.args[0]
        self.assertEqual(command[command.index("--index-digest") + 1], f"{FULL},{INCREMENT}")


if __name__ == "__main__":
    unittest.main()
