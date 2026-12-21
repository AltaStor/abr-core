# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path

from python.srv.services.inventory_backup import envelope, sealing
from python.srv.services.inventory_backup.envelope import EnvelopeError


def sample(**changes) -> dict:
    slots = sealing.make_slots(sealing.new_data_key(), password="correct horse", iterations=1000)
    values = dict(
        platform="proxmox-ve",
        platform_version="9.2.2",
        product_version="1.4.0",
        server_id="server-1",
        inventory_id="inv-7",
        inventory_name="lab cluster",
        cluster_name="abrc0",
        node_names=["pve-a", "pve-b"],
        created_at="2026-12-15T12:30:00Z",
        parts=["cluster", "nodes/pve-a", "nodes/pve-b"],
        counts={"files": 152, "nodes": 2},
        sizes={"content_bytes": 400_000, "archive_bytes": 90_000},
        partial=False,
        slots=slots,
    )
    values.update(changes)
    return envelope.make_envelope(**values)


class ObjectTestCase(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.root = Path(self.folder.name)

    def write(self, archive: bytes, **changes) -> Path:
        sealed = self.root / "archive.sealed"
        sealed.write_bytes(archive)
        path = self.root / "object.abrm"
        envelope.write_object(path, sample(**changes), sealed)
        return path


class NamesTest(unittest.TestCase):
    def test_the_name_has_the_inventory_and_the_utc_time(self):
        name = envelope.object_name("inv-7", "2026-12-15T12:30:00Z")
        self.assertEqual(name, "abr-inventory-inv-7-20261215T123000Z")
        self.assertEqual(envelope.parse_object_name(name), ("inv-7", "20261215T123000Z"))
        self.assertEqual(envelope.parse_object_name(name + ".abrm"), ("inv-7", "20261215T123000Z"))

    def test_the_name_ends_in_the_job_that_made_the_backup(self):
        name = envelope.object_name("inv-7", "2026-12-15T12:30:00Z", "4f1c-job")
        self.assertEqual(name, "abr-inventory-inv-7-20261215T123000Z-job-4f1c-job")
        self.assertEqual(envelope.parse_object_name(name + ".abrm"), ("inv-7", "20261215T123000Z"))
        self.assertEqual(envelope.job_of_name(name + ".abrm"), "4f1c-job")
        self.assertIsNone(envelope.job_of_name("abr-inventory-inv-7-20261215T123000Z"))
        with self.assertRaises(EnvelopeError):
            envelope.object_name("inv-7", "2026-12-15T12:30:00Z", "a/b")

    def test_names_of_other_objects_are_not_taken_for_ours(self):
        for name in ("abr-config-backup", "abr-config-backup-previous", "abr-inventory-", "abr-inventory-x-2026"):
            with self.subTest(name=name):
                self.assertIsNone(envelope.parse_object_name(name))

    def test_an_inventory_id_that_cannot_be_a_name_is_refused(self):
        for inventory_id in ("../x", "a b", "", "a/b"):
            with self.subTest(inventory_id=inventory_id):
                with self.assertRaises(EnvelopeError):
                    envelope.object_name(inventory_id, "2026-12-15T12:30:00Z")

    def test_a_time_that_is_not_utc_to_the_second_is_refused(self):
        with self.assertRaises(EnvelopeError):
            envelope.object_name("inv-7", "2026-12-15 12:30")


class EnvelopeTest(unittest.TestCase):
    def test_the_envelope_holds_no_node_address_and_no_secret(self):
        text = json.dumps(sample())
        self.assertNotIn("password", text.replace('"type": "password"', ""))
        self.assertEqual(
            sorted(sample()),
            sorted(
                [
                    "format",
                    "format_version",
                    "platform",
                    "platform_version",
                    "product_version",
                    "server_id",
                    "inventory_id",
                    "inventory_name",
                    "cluster_name",
                    "node_names",
                    "created_at",
                    "parts",
                    "counts",
                    "sizes",
                    "partial",
                    "encryption",
                ]
            ),
        )

    def test_a_good_envelope_is_checked_and_a_broken_one_is_named(self):
        good = sample()
        self.assertEqual(envelope.check_envelope(good), good)
        for change, message in (
            ({"format": "other"}, "not an inventory backup"),
            ({"format_version": 2}, "format version 2"),
            ({"inventory_id": ""}, "no inventory_id"),
            ({"created_at": "yesterday"}, "not a UTC time"),
            ({"node_names": "pve-a"}, "node names"),
            ({"encryption": {"cipher": "rot13", "slots": [{}]}}, "cipher"),
            ({"encryption": {"cipher": sealing.CIPHER, "slots": []}}, "no key slots"),
        ):
            with self.subTest(change=change):
                broken = sample()
                broken.update(change)
                with self.assertRaisesRegex(EnvelopeError, message):
                    envelope.check_envelope(broken)

    def test_the_slots_come_out_of_the_envelope(self):
        self.assertEqual(sealing.slot_types(envelope.slots_of(sample())), ["password"])


class WritingAndReadingTest(ObjectTestCase):
    def test_the_envelope_is_read_from_the_head_and_the_archive_comes_back_byte_for_byte(self):
        archive = os.urandom(2_000_000)
        path = self.write(archive)
        read = envelope.read_envelope(path)
        expected = sample()
        for name in expected:
            if name != "encryption":
                self.assertEqual(read[name], expected[name], name)
        self.assertEqual(sealing.slot_types(envelope.slots_of(read)), ["password"])
        out = self.root / "back.sealed"
        answered = envelope.extract_archive(path, out)
        self.assertEqual(out.read_bytes(), archive)
        self.assertEqual(answered["inventory_name"], "lab cluster")

    def test_the_object_is_json_a_tool_that_lists_metadata_can_read(self):
        archive = os.urandom(1000)
        document = json.loads(self.write(archive).read_text())
        self.assertEqual(document["format"], envelope.ENVELOPE_FORMAT)
        self.assertEqual(list(document)[-1], envelope.ARCHIVE_KEY)

    def test_an_empty_archive_and_one_of_one_byte_come_back(self):
        for archive in (b"", b"x", b"xy", b"xyz", b"abcd"):
            with self.subTest(size=len(archive)):
                path = self.write(archive)
                out = self.root / "back.sealed"
                envelope.extract_archive(path, out)
                self.assertEqual(out.read_bytes(), archive)

    def test_an_object_with_its_keys_in_another_order_is_read_whole(self):
        path = self.write(b"payload")
        document = json.loads(path.read_text())
        reordered = {envelope.ARCHIVE_KEY: document.pop(envelope.ARCHIVE_KEY), **document}
        path.write_text(json.dumps(reordered, indent=1))
        self.assertEqual(envelope.read_envelope(path)["platform"], "proxmox-ve")
        out = self.root / "back.sealed"
        envelope.extract_archive(path, out)
        self.assertEqual(out.read_bytes(), b"payload")

    def test_an_object_cut_short_is_found_when_the_archive_is_taken(self):
        path = self.write(os.urandom(5000))
        data = path.read_bytes()
        path.write_bytes(data[:-10])
        with self.assertRaisesRegex(EnvelopeError, "cut short"):
            envelope.extract_archive(path, self.root / "back.sealed")

    def test_text_that_is_not_an_object_is_refused(self):
        for text in ("not json", "[]", '{"format": "altastor-config-backup"}'):
            with self.subTest(text=text):
                path = self.root / "other.abrm"
                path.write_text(text)
                with self.assertRaises(EnvelopeError):
                    envelope.read_envelope(path)

    def test_damaged_base64_is_found(self):
        path = self.write(b"payload payload payload")
        path.write_bytes(path.read_bytes()[:-6] + b'!!!!!!"}')
        with self.assertRaises(EnvelopeError):
            envelope.extract_archive(path, self.root / "back.sealed")


if __name__ == "__main__":
    unittest.main()
