# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import io
import unittest

from python.srv.services.inventory_backup import sealing
from python.srv.services.inventory_backup.sealing import (
    SealError,
    SealReader,
    SealWriter,
    WrongSecretError,
)

# A small iteration count keeps the tests fast; the slot keeps the count it was made with
FAST = 1000


def seal(data: bytes, key: bytes, chunk_bytes: int = 16) -> bytes:
    out = io.BytesIO()
    writer = SealWriter(out, key, chunk_bytes=chunk_bytes)
    writer.write(data)
    writer.close()
    return out.getvalue()


def unseal(blob: bytes, key: bytes) -> bytes:
    reader = SealReader(io.BytesIO(blob), key)
    data = reader.read()
    reader.drain()
    return data


class RecoveryKeyTest(unittest.TestCase):
    def test_a_new_key_reads_back_with_the_case_and_dashes_a_person_changes(self):
        text, _ = sealing.new_recovery_key()
        self.assertTrue(text.startswith("abrk1-"))
        raw = sealing.recovery_key_bytes(text)
        self.assertEqual(len(raw), 32)
        typed = text.upper().replace("-", " ")
        self.assertEqual(sealing.recovery_key_bytes(typed.replace("ABRK1 ", "abrk1-")), raw)

    def test_two_keys_differ(self):
        self.assertNotEqual(sealing.new_recovery_key()[0], sealing.new_recovery_key()[0])

    def test_the_public_half_is_what_the_key_gives_back_when_it_is_typed(self):
        text, public = sealing.new_recovery_key()
        self.assertEqual(len(public), 32)
        self.assertEqual(sealing.recovery_public_key(text), public)
        self.assertEqual(sealing.recovery_public_key(text.upper()), public)
        self.assertNotEqual(public, sealing.recovery_key_bytes(text))

    def test_a_typing_mistake_is_told_from_a_key_of_another_backup(self):
        text, _ = sealing.new_recovery_key()
        body = text[len("abrk1-") :]
        flipped = ("B" if body[0] != "B" else "C") + body[1:]
        with self.assertRaisesRegex(ValueError, "typing mistake"):
            sealing.recovery_key_bytes("abrk1-" + flipped)

    def test_text_that_is_no_key_is_refused(self):
        with self.assertRaisesRegex(ValueError, "not a recovery key"):
            sealing.recovery_key_bytes("a password")
        with self.assertRaisesRegex(ValueError, "wrong length"):
            sealing.recovery_key_bytes("abrk1-AAAA-AAAA")


class SlotsTest(unittest.TestCase):
    def test_the_password_opens_the_data_key(self):
        key = sealing.new_data_key()
        slots = sealing.make_slots(key, password="correct horse", iterations=FAST)
        self.assertEqual(sealing.slot_types(slots), ["password"])
        self.assertEqual(sealing.open_slots(slots, "correct horse"), key)

    def test_the_recovery_key_opens_the_same_data_key(self):
        key = sealing.new_data_key()
        recovery, public = sealing.new_recovery_key()
        slots = sealing.make_slots(key, password="correct horse", recovery_public=public, iterations=FAST)
        self.assertEqual(sealing.slot_types(slots), ["password", "recovery"])
        self.assertEqual(sealing.open_slots(slots, recovery), key)
        self.assertEqual(sealing.open_slots(slots, recovery.upper()), key)

    def test_every_backup_of_a_job_opens_with_the_key_though_the_job_keeps_only_its_public_half(self):
        recovery, public = sealing.new_recovery_key()
        first, second = sealing.new_data_key(), sealing.new_data_key()
        slots_one = sealing.make_slots(first, password="correct horse", recovery_public=public, iterations=FAST)
        slots_two = sealing.make_slots(second, password="correct horse", recovery_public=public, iterations=FAST)
        self.assertEqual(sealing.open_slots(slots_one, recovery), first)
        self.assertEqual(sealing.open_slots(slots_two, recovery), second)
        self.assertNotEqual(slots_one[1]["ephemeral_public"], slots_two[1]["ephemeral_public"])
        self.assertNotIn(recovery, str(slots_one))

    def test_a_wrong_password_is_refused(self):
        slots = sealing.make_slots(sealing.new_data_key(), password="correct horse", iterations=FAST)
        with self.assertRaisesRegex(WrongSecretError, "password is not the one"):
            sealing.open_slots(slots, "battery staple")

    def test_a_recovery_key_of_another_backup_is_refused(self):
        slots = sealing.make_slots(
            sealing.new_data_key(),
            password="correct horse",
            recovery_public=sealing.new_recovery_key()[1],
            iterations=FAST,
        )
        with self.assertRaisesRegex(WrongSecretError, "recovery key is not the one"):
            sealing.open_slots(slots, sealing.new_recovery_key()[0])

    def test_a_backup_without_a_recovery_key_says_it_has_no_slot_for_one(self):
        slots = sealing.make_slots(sealing.new_data_key(), password="correct horse", iterations=FAST)
        with self.assertRaisesRegex(WrongSecretError, "no slot for one"):
            sealing.open_slots(slots, sealing.new_recovery_key()[0])

    def test_the_password_does_not_open_the_recovery_slot_and_the_other_way_round(self):
        key = sealing.new_data_key()
        recovery, public = sealing.new_recovery_key()
        slots = sealing.make_slots(key, password="correct horse", recovery_public=public, iterations=FAST)
        only_recovery = [slot for slot in slots if slot["type"] == "recovery"]
        with self.assertRaises(WrongSecretError):
            sealing.open_slots(only_recovery, "correct horse")

    def test_an_empty_password_is_refused_when_sealing(self):
        with self.assertRaises(ValueError):
            sealing.make_slots(sealing.new_data_key(), password="", iterations=FAST)

    def test_a_slot_with_damaged_base64_is_a_seal_error(self):
        slots = sealing.make_slots(sealing.new_data_key(), password="correct horse", iterations=FAST)
        slots[0]["salt"] = "not base64!"
        with self.assertRaises(SealError):
            sealing.open_slots(slots, "correct horse")


class ChunksTest(unittest.TestCase):
    def setUp(self):
        self.key = sealing.new_data_key()

    def test_data_of_every_size_around_the_chunk_comes_back(self):
        for size in (0, 1, 15, 16, 17, 31, 32, 33, 100):
            data = bytes(range(256)) * 2
            data = data[:size]
            with self.subTest(size=size):
                self.assertEqual(unseal(seal(data, self.key), self.key), data)

    def test_reads_of_any_size_give_the_same_bytes(self):
        data = bytes(range(200))
        reader = SealReader(io.BytesIO(seal(data, self.key)), self.key)
        pieces = []
        while True:
            piece = reader.read(7)
            if not piece:
                break
            pieces.append(piece)
        self.assertEqual(b"".join(pieces), data)

    def test_another_data_key_does_not_read_the_stream(self):
        data = b"cluster configuration" * 5
        blob = seal(data, self.key)
        with self.assertRaises(SealError):
            unseal(blob, sealing.new_data_key())

    def test_a_cut_stream_is_found(self):
        blob = seal(b"x" * 100, self.key)
        for length in (len(blob) - 1, len(blob) - 20, len(sealing.MAGIC) + 3, 2):
            with self.subTest(length=length):
                with self.assertRaises(SealError):
                    unseal(blob[:length], self.key)

    def test_a_stream_cut_at_a_record_boundary_is_found_too(self):
        # Without the flag of the last record a cut at a boundary would read as a shorter archive
        blob = seal(b"y" * 64, self.key, chunk_bytes=16)
        first = len(sealing.MAGIC) + 1 + 4 + 16 + 16
        with self.assertRaises(SealError):
            unseal(blob[:first], self.key)

    def test_an_altered_byte_is_found(self):
        blob = bytearray(seal(b"z" * 100, self.key))
        blob[-3] ^= 0x01
        with self.assertRaises(SealError):
            unseal(bytes(blob), self.key)

    def test_data_after_the_last_record_is_found(self):
        with self.assertRaises(SealError):
            unseal(seal(b"data", self.key) + b"\x00", self.key)

    def test_records_in_another_order_are_found(self):
        blob = seal(b"0123456789abcdef" * 3, self.key, chunk_bytes=16)
        header = len(sealing.MAGIC)
        record = 1 + 4 + 16 + 16
        first, second = blob[header : header + record], blob[header + record : header + 2 * record]
        swapped = blob[:header] + second + first + blob[header + 2 * record :]
        with self.assertRaises(SealError):
            unseal(swapped, self.key)

    def test_something_that_is_not_sealed_is_refused_by_name(self):
        with self.assertRaisesRegex(SealError, "not a sealed"):
            SealReader(io.BytesIO(b"PK\x03\x04 and so on"), self.key)

    def test_a_huge_record_length_is_refused_before_it_is_read(self):
        blob = sealing.MAGIC + b"\x00" + (0xFFFFFFFF).to_bytes(4, "big")
        with self.assertRaisesRegex(SealError, "damaged"):
            SealReader(io.BytesIO(blob), self.key).read()


if __name__ == "__main__":
    unittest.main()
