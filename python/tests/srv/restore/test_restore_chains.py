# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from python.srv.core.mongo_db_wrapper import BACKUPS
from python.srv.core.storage_tool import MetadataNotFound
from python.srv.services import restore_chains, session_manifests
from python.srv.services.api_errors import ApiError
from python.srv.services.engine import encryption_keys
from python.srv.services.engine import encryption_keys as engine_encryption_keys
from python.srv.services.restore_chains import (
    RestoreChainError,
    disk_chains,
    plugin_arguments,
    restore_point_chain,
    same_disk,
)
from python.srv.services.share_mount import ShareNotMountedError

GIB = 1 << 30
S3_REPOSITORY = {
    "id": "repo-s3",
    "name": "Minio",
    "type": "s3",
    "s3": {
        "bucket": "abr-backups",
        "endpoint_url": "https://minio.lab:9000/",
        "region": "us-east-1",
        "access_key": "ABRACCESS",
        "secret_key": "s3-secret",
        "path_style": True,
        "verify_tls": False,
    },
}
LOCAL_REPOSITORY = {"id": "repo-local", "name": "Local", "type": "local", "path": "/srv/backups"}
SMB_REPOSITORY = {"id": "repo-smb", "name": "Share", "type": "smb", "path": "/run/altastor-backup-mounts/repo-smb"}
READ_SETTINGS = {"ALTASTOR_S3_READ_THREADS": "8", "ALTASTOR_S3_READ_AHEAD": "16"}


def pve_disk(index: int, drive: str, mode: str, folder: str) -> dict:
    return {
        "index": index,
        "drive": drive,
        "disk_label": drive,
        "datastore_path": f"local-lvm:vm-9002-disk-{index - 1}",
        "uuid": None,
        "capacity_bytes": 8 * GIB,
        "store_mode": mode,
        "abr_path": folder,
        "abr_backup_name": drive,
    }


def vsphere_disk(index: int, uuid: str, file: str, folder: str, mode: str | None = None) -> dict:
    disk = {
        "index": index,
        "disk_label": f"Hard disk {index}",
        "datastore_path": f"[ds1] web/{file}.vmdk",
        "uuid": uuid,
        "capacity_gb": 16,
        "abr_path": folder,
        "abr_backup_name": f"{index:02d}-{file}.vmdk",
    }
    return disk if mode is None else {**disk, "store_mode": mode}


def hyperv_disk(index: int, slot: str, uuid: str, mode: str, folder: str) -> dict:
    return {
        "index": index,
        "slot": slot,
        "disk_label": slot,
        "datastore_path": f"C:\\VMs\\web\\disk{index}.vhdx",
        "uuid": uuid,
        "capacity_bytes": 40 * GIB,
        "store_mode": mode,
        "abr_path": folder,
        "abr_backup_name": f"{index:02d}-disk{index}.vhdx",
    }


class CatalogTestCase(unittest.TestCase):
    """Restore points in the catalog, each with its manifest in a folder of its own."""

    def setUp(self) -> None:
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.addCleanup(BACKUPS.clear)
        # The points keep their manifests as manifest.json files, as sessions of 26.11 did, and the repository has no
        # manifest.abrm. The disk tool is not asked: it would wait seconds for an S3 endpoint that does not exist.
        self.enterContext(patch.object(session_manifests, "load_metadata", side_effect=MetadataNotFound("none")))

    def point(
        self,
        point_id: str,
        disks: list[dict],
        *,
        parent: str | None = None,
        full: bool = False,
        repository_id: str = "repo-s3",
        **manifest: object,
    ) -> dict:
        path = self.folder / point_id / "manifest.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"disks": disks, **manifest}), encoding="utf-8")
        BACKUPS[point_id] = {
            "id": point_id,
            "parent_point_id": parent,
            "execution_type": "ActiveFull" if full else "Incremental",
            "repository_id": repository_id,
            "artifact": {"manifest_path": str(path)},
        }
        return BACKUPS[point_id]


class CopiedPrefixLayerTests(unittest.TestCase):
    def setUp(self) -> None:
        from python.srv.core.mongo_db_wrapper import REPOSITORIES

        moved = {**S3_REPOSITORY, "id": "repo-b", "metadata": {"s3": {"bucket": "abr-backups", "prefix": "copy"}}}
        self.repository = moved
        self.enterContext(patch.dict(REPOSITORIES, {"repo-b": moved}))
        self.point = {
            "id": "p2",
            "repository_id": "repo-b",
            "repository_type": "s3",
            "artifact": {"session": "job/vm/t2", "disks": [{"abr_path": "copy/job/vm/t2", "abr_backup_name": "scsi0"}]},
        }
        self.manifest = {"storage_mode": "s3", "session": "job/vm/t2", "repository_storage_path": "orig/job/vm/t2"}

    def test_a_layer_of_a_session_copied_under_another_prefix_is_read_where_the_point_lies(self) -> None:
        entry = pve_disk(1, "scsi0", "full", "orig/job/vm/t2")

        layer = restore_chains._layer(entry, self.point, self.manifest, "", self.repository, "scsi0")

        self.assertEqual(layer.folder, "copy/job/vm/t2")

    def test_a_layer_read_from_another_repository_keeps_its_folder(self) -> None:
        entry = pve_disk(1, "scsi0", "full", "orig/job/vm/t2")

        layer = restore_chains._layer(entry, self.point, self.manifest, "", S3_REPOSITORY, "scsi0")

        self.assertEqual(layer.folder, "orig/job/vm/t2")


def layer_names(chain: restore_chains.DiskChain) -> list[tuple[str, str]]:
    return [(layer.point_id, layer.name) for layer in chain.layers]


class PveChainTests(CatalogTestCase):
    def test_each_disk_chains_from_its_full_backup_over_the_sessions_folders(self) -> None:
        self.point("p1", [pve_disk(1, "scsi0", "full", "pve/9002/t1"), pve_disk(2, "efidisk0", "full", "pve/9002/t1")], full=True)
        self.point("p2", [pve_disk(1, "scsi0", "incremental", "pve/9002/t2"), pve_disk(2, "efidisk0", "incremental", "pve/9002/t2")], parent="p1")
        point = self.point("p3", [pve_disk(1, "scsi0", "incremental", "pve/9002/t3"), pve_disk(2, "efidisk0", "incremental", "pve/9002/t3")], parent="p2")

        scsi0, efidisk0 = disk_chains(point, S3_REPOSITORY)

        self.assertEqual(layer_names(scsi0), [("p1", "scsi0"), ("p2", "scsi0"), ("p3", "scsi0")])
        self.assertEqual(scsi0.source(), ("pve/9002", ["t1/scsi0", "t2/scsi0", "t3/scsi0"]))
        self.assertEqual((scsi0.name, scsi0.index, scsi0.capacity_bytes, scsi0.firmware), ("scsi0", 1, 8 * GIB, False))
        self.assertTrue(efidisk0.firmware)

    def test_a_disk_backed_up_in_full_among_incrementals_starts_its_chain_there(self) -> None:
        self.point("p1", [pve_disk(1, "scsi0", "full", "t1"), pve_disk(2, "tpmstate0", "full", "t1")], full=True)
        self.point("p2", [pve_disk(1, "scsi0", "incremental", "t2"), pve_disk(2, "tpmstate0", "full", "t2")], parent="p1")
        point = self.point("p3", [pve_disk(1, "scsi0", "incremental", "t3"), pve_disk(2, "tpmstate0", "full", "t3")], parent="p2")

        scsi0, tpmstate0 = disk_chains(point, S3_REPOSITORY)

        self.assertEqual(len(scsi0.layers), 3)
        self.assertEqual(layer_names(tpmstate0), [("p3", "tpmstate0")])
        self.assertTrue(tpmstate0.firmware)

    def test_a_disk_added_during_the_chain_starts_with_its_own_full_backup(self) -> None:
        self.point("p1", [pve_disk(1, "scsi0", "full", "t1")], full=True)
        self.point("p2", [pve_disk(1, "scsi0", "incremental", "t2"), pve_disk(2, "scsi1", "full", "t2")], parent="p1")
        point = self.point("p3", [pve_disk(1, "scsi0", "incremental", "t3"), pve_disk(2, "scsi1", "incremental", "t3")], parent="p2")

        _, scsi1 = disk_chains(point, S3_REPOSITORY)

        self.assertEqual(layer_names(scsi1), [("p2", "scsi1"), ("p3", "scsi1")])

    def test_a_point_without_the_disk_ends_its_chain(self) -> None:
        self.point("p1", [pve_disk(1, "scsi0", "full", "t1"), pve_disk(2, "scsi1", "full", "t1")], full=True)
        self.point("p2", [pve_disk(1, "scsi0", "incremental", "t2")], parent="p1")
        point = self.point("p3", [pve_disk(1, "scsi0", "incremental", "t3"), pve_disk(2, "scsi1", "incremental", "t3")], parent="p2")

        with self.assertRaises(RestoreChainError) as caught:
            disk_chains(point, S3_REPOSITORY)

        self.assertEqual(str(caught.exception), "The chain of restore point p3 holds no full backup of disk scsi1 to start from")


class VSphereChainTests(CatalogTestCase):
    def test_a_full_point_that_records_no_store_mode_starts_the_chain(self) -> None:
        self.point("v1", [vsphere_disk(1, "6000C291", "web", "/srv/backups/job/web/t1")], full=True, repository_id="repo-local")
        point = self.point("v2", [vsphere_disk(1, "6000C291", "web", "/srv/backups/job/web/t2", "incremental")], parent="v1", repository_id="repo-local")

        (disk,) = disk_chains(point, LOCAL_REPOSITORY)

        self.assertEqual(layer_names(disk), [("v1", "01-web.vmdk"), ("v2", "01-web.vmdk")])
        self.assertEqual(disk.source(), ("/srv/backups/job/web", ["t1/01-web.vmdk", "t2/01-web.vmdk"]))
        self.assertEqual((disk.name, disk.capacity_bytes), ("Hard disk 1", 16 * GIB))

    def test_an_incremental_point_that_records_no_store_mode_continues_the_chain(self) -> None:
        self.point("v1", [vsphere_disk(1, "6000C291", "web", "t1")], full=True)
        point = self.point("v2", [vsphere_disk(1, "6000C291", "web", "t2")], parent="v1")

        (disk,) = disk_chains(point, S3_REPOSITORY)

        self.assertEqual(len(disk.layers), 2)

    def test_a_disk_is_followed_by_its_uuid_when_its_file_was_renamed(self) -> None:
        self.point("v1", [vsphere_disk(1, "6000C291", "web", "t1")], full=True)
        point = self.point("v2", [vsphere_disk(1, "6000C291", "web_1", "t2", "incremental")], parent="v1")

        (disk,) = disk_chains(point, S3_REPOSITORY)

        self.assertEqual(layer_names(disk), [("v1", "01-web.vmdk"), ("v2", "01-web_1.vmdk")])

    def test_a_new_disk_in_an_incremental_session_starts_its_chain_there(self) -> None:
        self.point("v1", [vsphere_disk(1, "6000C291", "web", "t1")], full=True)
        point = self.point(
            "v2",
            [vsphere_disk(1, "6000C291", "web", "t2", "incremental"), vsphere_disk(2, "6000C292", "data", "t2", "full-new-disk")],
            parent="v1",
        )

        _, data = disk_chains(point, S3_REPOSITORY)

        self.assertEqual(layer_names(data), [("v2", "02-data.vmdk")])

    def test_a_point_that_holds_only_changed_areas_cannot_be_read(self) -> None:
        self.point("v1", [vsphere_disk(1, "6000C291", "web", "t1")], full=True)
        point = self.point("v2", [vsphere_disk(1, "6000C291", "web", "t2", "query-only")], parent="v1")

        with self.assertRaises(RestoreChainError) as caught:
            disk_chains(point, S3_REPOSITORY)

        self.assertIn("Restore point v2 holds only the changed areas of disk Hard disk 1", str(caught.exception))

    def test_changed_areas_before_a_newer_full_backup_do_not_matter(self) -> None:
        self.point("v1", [vsphere_disk(1, "6000C291", "web", "t1")], full=True)
        self.point("v2", [vsphere_disk(1, "6000C291", "web", "t2", "query-only")], parent="v1")
        point = self.point("v3", [vsphere_disk(1, "6000C291", "web", "t3", "full-no-cbt-baseline")], parent="v2")

        (disk,) = disk_chains(point, S3_REPOSITORY)

        self.assertEqual(layer_names(disk), [("v3", "01-web.vmdk")])


class HyperVChainTests(CatalogTestCase):
    def test_a_session_folder_moved_with_its_repository_is_read_where_its_manifest_is(self) -> None:
        old = "/mnt/old-repo/job/web"
        self.point("h1", [hyperv_disk(1, "SCSI 0:0", "a1b2", "full", f"{old}/t1")], full=True, repository_id="repo-local", backup_root=f"{old}/t1")
        point = self.point("h2", [hyperv_disk(1, "SCSI 0:0", "a1b2", "incremental", f"{old}/t2")], parent="h1", repository_id="repo-local", backup_root=f"{old}/t2")

        (disk,) = disk_chains(point, LOCAL_REPOSITORY)

        self.assertEqual([layer.folder for layer in disk.layers], [str(self.folder / "h1"), str(self.folder / "h2")])
        self.assertEqual(disk.source(), (str(self.folder), ["h1/01-disk1.vhdx", "h2/01-disk1.vhdx"]))
        self.assertEqual(disk.name, "SCSI 0:0")

    def test_disks_in_another_order_keep_their_own_chains(self) -> None:
        self.point("h1", [hyperv_disk(1, "SCSI 0:0", "a1", "full", "t1"), hyperv_disk(2, "SCSI 0:1", "b2", "full", "t1")], full=True)
        point = self.point("h2", [hyperv_disk(2, "SCSI 0:1", "b2", "incremental", "t2"), hyperv_disk(1, "SCSI 0:0", "a1", "incremental", "t2")], parent="h1")

        second, first = disk_chains(point, S3_REPOSITORY)

        self.assertEqual([layer.name for layer in second.layers], ["02-disk2.vhdx", "02-disk2.vhdx"])
        self.assertEqual([layer.name for layer in first.layers], ["01-disk1.vhdx", "01-disk1.vhdx"])


class BackupCopyChainTests(CatalogTestCase):
    def test_a_copy_chains_over_the_points_of_its_own_repository(self) -> None:
        self.point("src-1", [pve_disk(1, "scsi0", "full", "pve/9002/t1")], full=True)
        self.point("copy-1", [pve_disk(1, "scsi0", "full", "/srv/backups/copy/t1")], full=True, repository_id="repo-local")
        point = self.point("copy-2", [pve_disk(1, "scsi0", "incremental", "/srv/backups/copy/t2")], parent="copy-1", repository_id="repo-local")

        (disk,) = disk_chains(point, LOCAL_REPOSITORY)

        self.assertEqual(disk.source(), ("/srv/backups/copy", ["t1/scsi0", "t2/scsi0"]))

    def test_a_copy_that_copied_a_restarted_disk_whole_starts_its_chain_there(self) -> None:
        self.point("copy-1", [pve_disk(1, "scsi0", "full", "c/t1"), pve_disk(2, "tpmstate0", "full", "c/t1")], full=True)
        point = self.point("copy-2", [pve_disk(1, "scsi0", "incremental", "c/t2"), pve_disk(2, "tpmstate0", "full", "c/t2")], parent="copy-1")

        scsi0, tpmstate0 = disk_chains(point, S3_REPOSITORY)

        self.assertEqual((len(scsi0.layers), len(tpmstate0.layers)), (2, 1))


class PointChainTests(CatalogTestCase):
    def test_the_points_run_from_the_full_backup_to_the_restore_point(self) -> None:
        self.point("p1", [], full=True)
        self.point("p2", [], parent="p1")
        point = self.point("p3", [], parent="p2")

        self.assertEqual([item["id"] for item in restore_point_chain(point)], ["p1", "p2", "p3"])

    def test_a_parent_missing_from_the_catalog_is_named(self) -> None:
        point = self.point("p2", [pve_disk(1, "scsi0", "incremental", "t2")], parent="p1")

        with self.assertRaises(RestoreChainError) as caught:
            disk_chains(point, S3_REPOSITORY)

        self.assertEqual(str(caught.exception), "Restore point p2 builds on restore point p1, which is no longer in the catalog")

    def test_a_manifest_that_cannot_be_read_is_named(self) -> None:
        point = self.point("p1", [pve_disk(1, "scsi0", "full", "t1")], full=True)
        Path(point["artifact"]["manifest_path"]).write_text("{", encoding="utf-8")

        with self.assertRaises(RestoreChainError) as caught:
            disk_chains(point, S3_REPOSITORY)

        self.assertTrue(str(caught.exception).startswith("The manifest of restore point p1 cannot be read: "))
        self.assertIn("is not valid JSON", str(caught.exception))

    def test_the_manifest_of_another_placement_is_read_when_given(self) -> None:
        point = self.point("p1", [pve_disk(1, "scsi0", "full", "t1")], full=True)
        other = self.folder / "elsewhere.json"
        other.write_text(json.dumps({"disks": [pve_disk(1, "scsi0", "full", "elsewhere/t1")]}), encoding="utf-8")

        (disk,) = disk_chains(point, S3_REPOSITORY, manifest_path=str(other))

        self.assertEqual(disk.layers[0].folder, "elsewhere/t1")


class SameDiskTests(unittest.TestCase):
    def test_the_uuid_decides_when_both_entries_have_one(self) -> None:
        self.assertFalse(same_disk({"uuid": "a", "abr_backup_name": "01.vmdk"}, {"uuid": "b", "abr_backup_name": "01.vmdk"}))

    def test_a_placeholder_uuid_is_no_identity(self) -> None:
        self.assertTrue(same_disk({"uuid": "n/a", "drive": "scsi0"}, {"uuid": "unknown", "drive": "scsi0"}))

    def test_the_index_is_the_last_resort(self) -> None:
        self.assertTrue(same_disk({"index": 2}, {"index": 2}))
        self.assertFalse(same_disk({"index": 1}, {"index": 2}))


class PluginArgumentTests(CatalogTestCase):
    def chains(self, folders: list[str], repository_id: str = "repo-s3") -> list[restore_chains.DiskChain]:
        parent = None
        for position, folder in enumerate(folders, start=1):
            mode = "full" if parent is None else "incremental"
            point = self.point(f"p{position}", [pve_disk(1, "scsi0", mode, folder)], parent=parent, full=parent is None, repository_id=repository_id)
            parent = point["id"]
        return disk_chains(point, S3_REPOSITORY if repository_id == "repo-s3" else LOCAL_REPOSITORY)

    def test_an_s3_chain_takes_the_bucket_its_settings_and_the_common_prefix(self) -> None:
        chains = self.chains(["pve/9002/t1", "pve/9002/t2"])

        with patch.dict("os.environ", READ_SETTINGS):
            (arguments,) = plugin_arguments(S3_REPOSITORY, chains, key="chain-key")

        self.assertEqual(
            arguments.parameters,
            (
                "mode=s3",
                "folder=abr-backups",
                "endpoint=https://minio.lab:9000",
                "region=us-east-1",
                "access-key=ABRACCESS",
                "path-style=true",
                "verify-tls=false",
                "threads=8",
                "read-ahead=16",
                "path=pve/9002",
                "chain=t1/scsi0,t2/scsi0",
            ),
        )
        self.assertEqual(arguments.secrets, {"secret-key": "s3-secret", "key": "chain-key"})

    def test_an_s3_chain_with_no_common_prefix_names_its_backups_in_full(self) -> None:
        chains = self.chains(["a/t1", "b/t2"])

        with patch.dict("os.environ", READ_SETTINGS):
            (arguments,) = plugin_arguments(S3_REPOSITORY, chains)

        self.assertNotIn("path=", " ".join(arguments.parameters))
        self.assertEqual(arguments.parameters[-1], "chain=a/t1/scsi0,b/t2/scsi0")

    def test_a_local_chain_is_read_from_its_common_folder_without_secrets(self) -> None:
        chains = self.chains(["/srv/backups/job/vm/t1", "/srv/backups/job/vm/t2"], repository_id="repo-local")

        with patch.object(restore_chains, "ensure_share_mounted") as mounted:
            (arguments,) = plugin_arguments(LOCAL_REPOSITORY, chains)

        self.assertEqual(arguments.parameters, ("folder=/srv/backups/job/vm", "chain=t1/scsi0,t2/scsi0"))
        self.assertEqual(arguments.secrets, {})
        mounted.assert_called_once()

    def test_an_smb_share_that_cannot_be_mounted_stops_the_chain(self) -> None:
        chains = self.chains(["/run/altastor-backup-mounts/repo-smb/t1"], repository_id="repo-local")
        refusal = ShareNotMountedError("The share //nas/backups of repository Share is not mounted")

        with patch.object(restore_chains, "ensure_share_mounted", side_effect=refusal), self.assertRaises(RestoreChainError) as caught:
            plugin_arguments(SMB_REPOSITORY, chains)

        self.assertEqual(str(caught.exception), "The share //nas/backups of repository Share is not mounted")

    def test_local_backups_with_no_folder_in_common_cannot_be_served_as_one_chain(self) -> None:
        chains = self.chains(["/srv/a/t1", "/mnt/b/t2"], repository_id="repo-local")

        with patch.object(restore_chains, "ensure_share_mounted"), self.assertRaises(RestoreChainError) as caught:
            plugin_arguments(LOCAL_REPOSITORY, chains)

        self.assertIn("lie in folders with nothing in common, /mnt/b/t2, /srv/a/t1", str(caught.exception))

    def test_a_backup_name_with_a_comma_is_refused(self) -> None:
        point = self.point("p1", [{**pve_disk(1, "scsi0", "full", "t1"), "abr_backup_name": "scsi0,old"}], full=True)

        with patch.dict("os.environ", READ_SETTINGS), self.assertRaises(RestoreChainError) as caught:
            plugin_arguments(S3_REPOSITORY, disk_chains(point, S3_REPOSITORY))

        self.assertIn("has a comma in its name", str(caught.exception))

    def test_a_repository_of_another_kind_is_refused(self) -> None:
        with self.assertRaises(RestoreChainError) as caught:
            plugin_arguments({"id": "repo-x", "name": "Tape", "type": "tape"}, [])

        self.assertIn("Repository Tape is not a folder, an SMB share or S3", str(caught.exception))


class RestorePointKeyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.enterContext(patch.object(encryption_keys, "credential_key_problem", return_value=None))

    def test_a_point_without_encryption_needs_no_key(self) -> None:
        self.assertIsNone(engine_encryption_keys.restore_point_key({"id": "rp-1", "encryption_enabled": False}))

    def test_the_stored_key_is_used_when_none_is_given(self) -> None:
        point = {"id": "rp-1", "encryption_enabled": True, "encryption_key": "stored-key"}

        self.assertEqual(engine_encryption_keys.restore_point_key(point), "stored-key")

    def test_a_given_key_has_to_be_the_points_own(self) -> None:
        point = {"id": "rp-1", "encryption_enabled": True, "encryption_key": "stored-key"}

        with self.assertRaises(ApiError) as caught:
            engine_encryption_keys.restore_point_key(point, "other-key")

        self.assertEqual((caught.exception.status_code, caught.exception.code), (409, "encryption_key_mismatch"))

    def test_an_encrypted_point_without_a_key_is_refused(self) -> None:
        with self.assertRaises(ApiError) as caught:
            engine_encryption_keys.restore_point_key({"id": "rp-1", "encryption_enabled": True})

        self.assertEqual(caught.exception.code, "encryption_key_unavailable")


if __name__ == "__main__":
    unittest.main()
