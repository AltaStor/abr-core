# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import hashlib
import io
import json
import os
import stat
import tarfile
import tempfile
import unittest
from pathlib import Path

from python.srv.services.inventory_backup import archive, sealing
from python.srv.services.inventory_backup.archive import ArchiveError, ArchiveWriter, SealedArchive
from python.srv.services.inventory_backup.sealing import SealError


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class ArchiveTestCase(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.root = Path(self.folder.name)
        self.key = sealing.new_data_key()
        self.path = self.root / "backup.sealed"

    def build(self, files: dict[str, bytes], links: dict[str, str] | None = None, **fields) -> archive.Manifest:
        with self.path.open("wb") as out:
            writer = ArchiveWriter(out, self.key, chunk_bytes=512)
            for name, content in files.items():
                writer.add_file(name, content, mode=0o640, uid=0, gid=33, mtime=1_700_000_000)
            for name, target in (links or {}).items():
                writer.add_link(name, target)
            return writer.finish(fields)

    def raw(self, members: list[tuple[tarfile.TarInfo, bytes | None]], items: list[dict] | None, manifest_first=False):
        """An archive put together by hand, to hold what the writer would not let through."""

        def add_manifest(tar):
            body = json.dumps({"format": archive.MANIFEST_FORMAT, "version": 1, "items": items or []}).encode()
            info = tarfile.TarInfo("manifest.json")
            info.size = len(body)
            tar.addfile(info, io.BytesIO(body))

        with self.path.open("wb") as out:
            seal = sealing.SealWriter(out, self.key, chunk_bytes=512)
            tar = tarfile.open(fileobj=seal, mode="w|gz", format=tarfile.PAX_FORMAT)
            if manifest_first:
                add_manifest(tar)
            for info, data in members:
                tar.addfile(info, io.BytesIO(data) if data is not None else None)
            if items is not None and not manifest_first:
                add_manifest(tar)
            tar.close()
            seal.close()

    @staticmethod
    def member(name: str, data: bytes) -> tuple[tarfile.TarInfo, bytes]:
        info = tarfile.TarInfo(name)
        info.size = len(data)
        return info, data

    @staticmethod
    def entry(name: str, data: bytes) -> dict:
        return {"path": name, "type": "file", "size": len(data), "sha256": sha(data)}


class WritingAndReadingTest(ArchiveTestCase):
    def test_what_is_written_is_what_verification_returns(self):
        files = {
            "cluster/pve/storage.cfg": b"dir: local\n\tpath /var/lib/vz\n",
            "cluster/corosync/authkey": os.urandom(256),
            "nodes/pve1/report.json": b"{}",
        }
        written = self.build(files, {"cluster/pve/local": "nodes/pve1"}, platform="proxmox-ve", partial=False)
        manifest = SealedArchive(self.path, self.key).verify()
        self.assertEqual([item.path for item in manifest.items], list(files) + ["cluster/pve/local"])
        self.assertEqual(manifest.fields, {"platform": "proxmox-ve", "partial": False})
        self.assertEqual(manifest.by_path["cluster/pve/storage.cfg"].sha256, sha(files["cluster/pve/storage.cfg"]))
        self.assertEqual(manifest.by_path["cluster/pve/local"].link, "nodes/pve1")
        self.assertEqual(manifest.as_json()["items"], written.as_json()["items"])

    def test_the_manifest_keeps_modes_owners_and_times(self):
        self.build({"a/b": b"x"})
        item = SealedArchive(self.path, self.key).verify().by_path["a/b"]
        self.assertEqual((item.mode, item.uid, item.gid, item.mtime), (0o640, 0, 33, 1_700_000_000))

    def test_a_file_on_disk_is_added_without_being_read_into_memory_first(self):
        source = self.root / "config.db"
        source.write_bytes(b"sqlite" * 1000)
        with self.path.open("wb") as out:
            writer = ArchiveWriter(out, self.key)
            writer.add_file("cluster/config.db", source)
            writer.finish({})
        manifest = SealedArchive(self.path, self.key).verify()
        self.assertEqual(manifest.by_path["cluster/config.db"].size, 6000)

    def test_one_file_can_be_read_and_is_checked_against_the_manifest(self):
        self.build({"a": b"one", "b": b"two"})
        sealed = SealedArchive(self.path, self.key)
        manifest = sealed.verify()
        self.assertEqual(sealed.read_file("b", manifest=manifest), b"two")
        with self.assertRaises(KeyError):
            sealed.read_file("missing")

    def test_a_large_archive_that_spans_many_chunks_verifies(self):
        content = os.urandom(300_000)
        self.build({"big": content})
        self.assertEqual(SealedArchive(self.path, self.key).read_file("big"), content)

    def test_the_wrong_key_does_not_read_it(self):
        self.build({"a": b"one"})
        with self.assertRaises(SealError):
            SealedArchive(self.path, sealing.new_data_key()).verify()

    def test_an_archive_cut_short_is_not_verified(self):
        self.build({"a": os.urandom(5000)})
        data = self.path.read_bytes()
        self.path.write_bytes(data[: len(data) // 2])
        with self.assertRaises(SealError):
            SealedArchive(self.path, self.key).verify()

    def test_a_member_cannot_be_added_twice_or_take_the_manifests_name(self):
        writer = ArchiveWriter(io.BytesIO(), self.key)
        writer.add_file("a", b"1")
        with self.assertRaisesRegex(ArchiveError, "added twice"):
            writer.add_file("a", b"2")
        with self.assertRaisesRegex(ArchiveError, "manifest's own name"):
            writer.add_file("manifest.json", b"{}")

    def test_names_that_leave_the_archive_are_not_added(self):
        writer = ArchiveWriter(io.BytesIO(), self.key)
        for name in ("/etc/passwd", "../x", "a/../b", "a//b", "a/./b", "", "a\\..\\b", "..\\x", "a\\.", "x" * 300):
            with self.subTest(name=name[:20]):
                with self.assertRaises(ArchiveError):
                    writer.add_file(name, b"")

    def test_systemd_unit_names_with_escapes_go_through_whole(self):
        unit = "nodes/pve1/files/etc/systemd/system/mnt-pve-pve\\x2d01\\x2dqcow.mount"
        wants = "nodes/pve1/files/etc/systemd/system/multi-user.target.wants/mnt-pve-pve\\x2d01\\x2dqcow.mount"
        self.build({unit: b"[Mount]\nWhat=/dev/sdb1\n"}, {wants: "/etc/systemd/system/mnt-pve-pve\\x2d01\\x2dqcow.mount"})
        sealed = SealedArchive(self.path, self.key)
        manifest = sealed.verify()

        self.assertEqual([item.path for item in manifest.items], [unit, wants])
        self.assertEqual(sealed.read_file(unit, manifest=manifest), b"[Mount]\nWhat=/dev/sdb1\n")
        target = self.root / "out"
        self.assertEqual(sealed.extract(target, manifest=manifest).files, 1)
        self.assertEqual((target / unit).read_bytes(), b"[Mount]\nWhat=/dev/sdb1\n")
        download = io.BytesIO()
        sealed.export(download, manifest)
        with tarfile.open(fileobj=io.BytesIO(download.getvalue()), mode="r:gz") as tar:
            self.assertEqual(tar.getnames(), [unit, wants])
            self.assertEqual(tar.getmember(wants).linkname, "/etc/systemd/system/mnt-pve-pve\\x2d01\\x2dqcow.mount")


class VerificationTest(ArchiveTestCase):
    def test_a_changed_file_is_named(self):
        self.raw([self.member("a", b"changed")], [self.entry("a", b"original")])
        with self.assertRaisesRegex(ArchiveError, "a differs from its checksum"):
            SealedArchive(self.path, self.key).verify()

    def test_a_missing_member_is_named(self):
        self.raw([self.member("a", b"1")], [self.entry("a", b"1"), self.entry("b", b"2")])
        with self.assertRaisesRegex(ArchiveError, "b is missing"):
            SealedArchive(self.path, self.key).verify()

    def test_a_member_the_manifest_does_not_list_is_named(self):
        self.raw([self.member("a", b"1"), self.member("extra", b"2")], [self.entry("a", b"1")])
        with self.assertRaisesRegex(ArchiveError, "extra is not in the manifest"):
            SealedArchive(self.path, self.key).verify()

    def test_an_archive_without_a_manifest_is_refused(self):
        self.raw([self.member("a", b"1")], None)
        with self.assertRaisesRegex(ArchiveError, "no manifest"):
            SealedArchive(self.path, self.key).verify()

    def test_a_member_after_the_manifest_is_refused(self):
        self.raw([self.member("late", b"x")], [], manifest_first=True)
        with self.assertRaisesRegex(ArchiveError, "after its manifest"):
            SealedArchive(self.path, self.key).verify()

    def test_a_member_named_outside_the_archive_is_refused(self):
        for name in ("/etc/passwd", "../outside", "a/../../outside"):
            with self.subTest(name=name):
                self.raw([self.member(name, b"1")], [])
                with self.assertRaises(ArchiveError):
                    SealedArchive(self.path, self.key).verify()

    def test_a_device_or_a_directory_is_refused(self):
        for kind in (tarfile.DIRTYPE, tarfile.CHRTYPE, tarfile.FIFOTYPE, tarfile.LNKTYPE):
            with self.subTest(kind=kind):
                info = tarfile.TarInfo("thing")
                info.type = kind
                info.linkname = "other" if kind == tarfile.LNKTYPE else ""
                self.raw([(info, None)], [])
                with self.assertRaisesRegex(ArchiveError, "neither a file nor a symbolic link"):
                    SealedArchive(self.path, self.key).verify()

    def test_a_manifest_that_is_not_ours_is_refused(self):
        with self.path.open("wb") as out:
            seal = sealing.SealWriter(out, self.key)
            tar = tarfile.open(fileobj=seal, mode="w|gz")
            body = b'{"format": "something else"}'
            info = tarfile.TarInfo("manifest.json")
            info.size = len(body)
            tar.addfile(info, io.BytesIO(body))
            tar.close()
            seal.close()
        with self.assertRaisesRegex(ArchiveError, "not an inventory backup's manifest"):
            SealedArchive(self.path, self.key).verify()

    def test_a_manifest_item_with_a_bad_checksum_is_refused(self):
        self.raw([self.member("a", b"1")], [{"path": "a", "type": "file", "size": 1, "sha256": "zz"}])
        with self.assertRaisesRegex(ArchiveError, "no valid checksum"):
            SealedArchive(self.path, self.key).verify()


class ExtractionTest(ArchiveTestCase):
    def test_everything_is_written_with_the_modes_of_the_manifest(self):
        self.build({"cluster/pve/priv/key": b"secret", "nodes/pve1/files/etc/hosts": b"127.0.0.1 localhost\n"})
        target = self.root / "out"
        result = SealedArchive(self.path, self.key).extract(target)
        self.assertEqual((result.files, result.links), (2, 0))
        self.assertEqual((target / "cluster/pve/priv/key").read_bytes(), b"secret")
        self.assertEqual(stat.S_IMODE((target / "cluster/pve/priv/key").stat().st_mode), 0o640)

    def test_only_the_selected_members_are_written(self):
        self.build({"cluster/a": b"1", "cluster/b": b"2", "nodes/n/c": b"3"})
        target = self.root / "out"
        result = SealedArchive(self.path, self.key).extract(target, select=lambda path: path.startswith("nodes/"))
        self.assertEqual(result.files, 1)
        self.assertFalse((target / "cluster").exists())

    def test_a_link_inside_the_target_is_made_and_one_leaving_it_is_not(self):
        self.build(
            {"cluster/pve/nodes/pve1/qemu-server/100.conf": b"cores: 2\n"},
            {
                "cluster/pve/local": "nodes/pve1",
                "nodes/pve1/files/root/.ssh/authorized_keys": "/etc/pve/priv/authorized_keys",
                "cluster/pve/up": "../../../outside",
            },
        )
        target = self.root / "out"
        result = SealedArchive(self.path, self.key).extract(target)
        self.assertEqual(result.links, 1)
        self.assertEqual(os.readlink(target / "cluster/pve/local"), "nodes/pve1")
        self.assertEqual(
            sorted(result.skipped_links),
            [
                ("cluster/pve/up", "../../../outside"),
                ("nodes/pve1/files/root/.ssh/authorized_keys", "/etc/pve/priv/authorized_keys"),
            ],
        )
        self.assertFalse((target / "nodes/pve1/files/root/.ssh/authorized_keys").is_symlink())

    def test_a_file_is_not_written_through_a_link_already_in_the_target(self):
        outside = self.root / "outside"
        outside.mkdir()
        target = self.root / "out"
        target.mkdir()
        (target / "a").symlink_to(outside)
        self.build({"a/evil": b"x"})
        with self.assertRaisesRegex(ArchiveError, "outside the target"):
            SealedArchive(self.path, self.key).extract(target)
        self.assertEqual(list(outside.iterdir()), [])

    def test_a_file_replaces_a_link_at_its_own_place_without_following_it(self):
        outside = self.root / "outside.txt"
        outside.write_text("keep")
        target = self.root / "out"
        target.mkdir()
        (target / "f").symlink_to(outside)
        self.build({"f": b"new"})
        SealedArchive(self.path, self.key).extract(target)
        self.assertEqual(outside.read_text(), "keep")
        self.assertEqual((target / "f").read_bytes(), b"new")
        self.assertFalse((target / "f").is_symlink())

    def test_a_damaged_archive_writes_nothing(self):
        self.raw([self.member("a", b"changed")], [self.entry("a", b"original")])
        target = self.root / "out"
        with self.assertRaises(ArchiveError):
            SealedArchive(self.path, self.key).extract(target)
        self.assertFalse(target.exists())

    def test_set_user_id_bits_are_not_restored(self):
        with self.path.open("wb") as out:
            writer = ArchiveWriter(out, self.key)
            writer.add_file("tool", b"#!/bin/sh\n", mode=0o4755)
            writer.finish({})
        target = self.root / "out"
        SealedArchive(self.path, self.key).extract(target)
        self.assertEqual(stat.S_IMODE((target / "tool").stat().st_mode), 0o755)


if __name__ == "__main__":
    unittest.main()
