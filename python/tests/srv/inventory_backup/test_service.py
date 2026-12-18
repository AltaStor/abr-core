# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import base64
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from python.srv.plugins.pve import config_provider
from python.srv.plugins.pve.config_provider import PveConfigProvider
from python.srv.plugins.pve.ssh import SshUnreachableError
from python.srv.services.inventory_backup import envelope, sealing, service
from python.srv.services.inventory_backup.archive import ArchiveError
from python.srv.services.inventory_backup.envelope import EnvelopeError
from python.srv.services.inventory_backup.provider import CollectionFailed
from python.srv.services.inventory_backup.sealing import SealError, WrongSecretError
from python.tests.srv.pve.fake_collect import StandInCluster, stream

RECORD = {"id": "inv-7", "name": "lab cluster"}
WHEN = "2026-12-15T12:30:00Z"
PASSWORD = "correct horse battery"
FAST = 1000


class ServiceTestCase(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.cluster = StandInCluster()
        self.addCleanup(self.cluster.cleanup)
        self.enterContext(mock.patch.object(config_provider, "ensure_helper", return_value={}))
        self.enterContext(mock.patch.object(config_provider, "package_path", return_value=None))
        self.provider = PveConfigProvider(connect=lambda record: self.cluster)

    def make(self, with_recovery_key: bool = False, **options) -> service.MadeBackup:
        options.setdefault("password", PASSWORD)
        self.recovery_key = None
        if with_recovery_key:
            self.recovery_key, options["recovery_public"] = sealing.new_recovery_key()
        return service.make_backup(
            RECORD,
            self.provider,
            folder=self.root / "made",
            created_at=WHEN,
            server_id="server-1",
            product_version="1.4.0",
            iterations=FAST,
            **options,
        )

    def open(self, made: service.MadeBackup, secret: str, **options) -> service.OpenedBackup:
        return service.open_backup(made.path, secret, self.provider, self.root / "opened", **options)


class MakingTest(ServiceTestCase):
    def test_the_object_is_named_for_the_inventory_and_the_time_and_is_the_only_file_left(self):
        made = self.make()
        self.assertEqual(made.name, "abr-inventory-inv-7-20261215T123000Z")
        self.assertEqual(made.path, self.root / "made" / "abr-inventory-inv-7-20261215T123000Z.abrm")
        self.assertEqual([path.name for path in (self.root / "made").iterdir()], [made.path.name])

    def test_the_envelope_has_what_the_administrator_may_see_without_a_secret(self):
        made = self.make()
        document = envelope.read_envelope(made.path)
        self.assertEqual(
            {name: document[name] for name in ("platform", "platform_version", "inventory_id", "inventory_name")},
            {
                "platform": "proxmox-ve",
                "platform_version": "9.2.2",
                "inventory_id": "inv-7",
                "inventory_name": "lab cluster",
            },
        )
        self.assertEqual((document["cluster_name"], document["node_names"]), ("abrc0", ["pve-a", "pve-b"]))
        self.assertEqual((document["server_id"], document["product_version"]), ("server-1", "1.4.0"))
        self.assertFalse(document["partial"])
        self.assertEqual(document["counts"]["nodes"], 2)
        self.assertGreater(document["sizes"]["content_bytes"], document["sizes"]["archive_bytes"] // 100)

    def test_no_secret_and_no_address_is_in_the_object_in_clear(self):
        made = self.make(with_recovery_key=True)
        text = made.path.read_text()
        for secret in (PASSWORD, self.recovery_key, "10.0.0.1", "localhost", "authorized_keys", "storage.cfg"):
            self.assertNotIn(secret, text)

    def test_a_job_without_a_recovery_key_gets_none_and_one_with_it_gets_a_key_once(self):
        self.make()
        self.assertIsNone(self.recovery_key)
        made = self.make(with_recovery_key=True)
        self.assertTrue(self.recovery_key.startswith("abrk1-"))
        self.assertEqual(sealing.slot_types(envelope.slots_of(made.envelope)), ["password", "recovery"])

    def test_a_partial_backup_is_marked_in_the_envelope(self):
        self.cluster.nodes["pve-b"].online = False
        made = self.make()
        self.assertTrue(made.envelope["partial"])
        self.assertEqual(made.envelope["parts"], ["cluster", "nodes/pve-a"])
        self.assertEqual(made.envelope["node_names"], ["pve-a", "pve-b"])

    def test_an_empty_password_is_refused(self):
        with self.assertRaisesRegex(ValueError, "needs a password"):
            self.make(password="")

    def test_a_failed_collection_leaves_nothing_behind(self):
        for node in self.cluster.nodes.values():
            node.answers["cluster"] = SshUnreachableError("broke")
        with self.assertRaises(CollectionFailed):
            self.make()
        self.assertFalse((self.root / "made").exists())

    def test_the_progress_reaches_the_caller(self):
        events = []
        self.make(progress=events.append)
        self.assertEqual(events[0], {"stage": "collect", "node": "pve-a", "part": "cluster"})


class OpeningTest(ServiceTestCase):
    def test_the_password_opens_it_and_every_file_is_there(self):
        made = self.make()
        opened = self.open(made, PASSWORD)
        self.assertEqual(opened.problems, [])
        self.assertEqual(opened.envelope["inventory_id"], "inv-7")
        self.assertEqual(opened.manifest.fields["platform"], "proxmox-ve")
        self.assertEqual(
            opened.archive.read_file("cluster/pve/storage.cfg", manifest=opened.manifest),
            self.cluster.pve_files["storage.cfg"],
        )

    def test_the_recovery_key_opens_it_to_the_same_content(self):
        made = self.make(with_recovery_key=True)
        by_password = self.open(made, PASSWORD)
        by_key = service.open_backup(made.path, self.recovery_key, self.provider, self.root / "opened-by-key")
        self.assertEqual([i.sha256 for i in by_key.manifest.items], [i.sha256 for i in by_password.manifest.items])

    def test_a_wrong_password_and_a_wrong_recovery_key_are_refused_apart(self):
        made = self.make(with_recovery_key=True)
        with self.assertRaisesRegex(WrongSecretError, "password is not the one"):
            self.open(made, "wrong password here")
        with self.assertRaisesRegex(WrongSecretError, "recovery key is not the one"):
            self.open(made, sealing.new_recovery_key()[0])

    def test_a_recovery_key_for_a_backup_that_has_none_is_refused_by_saying_so(self):
        made = self.make()
        with self.assertRaisesRegex(WrongSecretError, "no slot for one"):
            self.open(made, sealing.new_recovery_key()[0])

    def test_the_provider_checks_what_it_wrote(self):
        members = self.cluster.cluster_members()
        members["cluster/pve/user.cfg"] = b"user:other@pam:1:0::::::\n"
        self.cluster.nodes["pve-a"].answers["cluster"] = stream("cluster", "pve-a", members)
        made = self.make()
        opened = self.open(made, PASSWORD)
        self.assertEqual(len(opened.problems), 1)

    def test_the_check_can_be_left_out(self):
        made = self.make()
        self.assertEqual(self.open(made, PASSWORD, check=False).problems, [])

    def test_an_envelope_changed_in_clear_is_found(self):
        made = self.make()
        for name, value in (
            ("cluster_name", "another"),
            ("node_names", ["pve-a"]),
            ("partial", True),
            ("inventory_id", "inv-9"),
        ):
            with self.subTest(name=name):
                document = json.loads(made.path.read_text())
                document[name] = value
                copy = self.root / f"changed-{name}.abrm"
                copy.write_text(json.dumps(document))
                with self.assertRaisesRegex(ArchiveError, f"another {name}"):
                    service.open_backup(copy, PASSWORD, self.provider, self.root / f"opened-{name}")

    def test_an_archive_changed_inside_the_object_is_found(self):
        made = self.make()
        document = json.loads(made.path.read_text())
        archive = bytearray(base64.b64decode(document["archive_base64"]))
        archive[len(archive) // 2] ^= 0x01
        document["archive_base64"] = base64.b64encode(bytes(archive)).decode()
        copy = self.root / "changed.abrm"
        copy.write_text(json.dumps(document))
        with self.assertRaises(SealError):
            service.open_backup(copy, PASSWORD, self.provider, self.root / "opened-changed")

    def test_a_file_that_is_not_an_inventory_backup_is_refused(self):
        other = self.root / "abr-config-backup.abrm"
        other.write_text(json.dumps({"format": "altastor-config-backup", "archive_base64": ""}))
        with self.assertRaises(EnvelopeError):
            service.open_backup(other, PASSWORD, self.provider, self.root / "opened-other")

    def test_an_archive_cut_short_inside_the_object_is_found(self):
        made = self.make()
        data = made.path.read_bytes()
        cut = self.root / "cut.abrm"
        cut.write_bytes(data[: len(data) // 2])
        with self.assertRaises((EnvelopeError, SealError)):
            service.open_backup(cut, PASSWORD, self.provider, self.root / "opened-cut")


if __name__ == "__main__":
    unittest.main()
