# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""The replay of a registry log, on small hives made of blocks with one letter each."""

from __future__ import annotations

import os
import struct
import tempfile
import unittest

from python.srv.convert import registry, registry_log
from python.srv.convert.registry_log import BLOCK, SECTOR, TornHive
from python.srv.flr.worker import WorkerError
from python.tests.srv.convert.windows_guest import WindowsGuest


def hive(first: int, second: int, blocks: str) -> bytes:
    """A hive with two numbers in its header that differ while Windows has changes of it in the log."""
    header = struct.pack("<4sII", b"regf", first, second).ljust(40, b"\0") + struct.pack("<I", len(blocks) * BLOCK)
    header = header.ljust(508, b"\0")
    header += struct.pack("<I", registry_log._header_sum(header))
    return header.ljust(BLOCK, b"\0") + b"".join(letter.encode() * BLOCK for letter in blocks)


def entry(number: int, blocks: int, **pages: str) -> bytes:
    """A log entry: the size of the hive in blocks, and new letters for some of them, as b1="x"."""
    changes = {int(name[1:]): letter.encode() * BLOCK for name, letter in pages.items()}
    places = b"".join(struct.pack("<II", block * BLOCK, BLOCK) for block in changes)
    body = places + b"".join(changes.values())
    size = (registry_log.ENTRY_HEADER + len(body) + SECTOR - 1) // SECTOR * SECTOR
    body = body.ljust(size - registry_log.ENTRY_HEADER, b"\0")
    head = struct.pack("<4s5I", b"HvLE", size, 0, number, blocks * BLOCK, len(changes)) + registry_log.checksum(body)
    return head + registry_log.checksum(head) + body


def log(*entries: bytes) -> bytes:
    return bytes(SECTOR) + b"".join(entries)


def letters(content: bytes) -> str:
    return "".join(chr(content[at]) for at in range(BLOCK, len(content), BLOCK))


class ReplayTests(unittest.TestCase):
    def test_a_complete_hive_stays_as_it_is(self) -> None:
        complete = hive(7, 7, "abc")

        self.assertEqual(registry_log.replay(complete, [log(entry(7, 3, b0="x"))]), (complete, 0))

    def test_the_entries_of_both_logs_are_taken_in_their_order(self) -> None:
        first = log(entry(7, 3, b0="k", b2="l"))
        second = log(entry(8, 3, b2="m"), entry(9, 3, b1="n"))
        changed, taken = registry_log.replay(hive(8, 7, "abc"), [second, first])

        self.assertEqual((letters(changed), taken), ("knm", 3))
        self.assertTrue(registry_log.is_complete(changed[:SECTOR]))
        self.assertEqual(struct.unpack_from("<II", changed, 4), (10, 10))

    def test_what_the_hive_has_already_is_left_out(self) -> None:
        old = log(entry(5, 3, b0="x"), entry(6, 3, b1="y"), entry(7, 3, b2="z"))

        self.assertEqual(letters(registry_log.replay(hive(8, 7, "abc"), [old])[0]), "abz")

    def test_an_entry_that_was_cut_off_ends_the_replay(self) -> None:
        torn = bytearray(entry(8, 3, b1="n"))
        torn[-SECTOR:] = bytes(SECTOR)
        changed, taken = registry_log.replay(hive(8, 7, "abc"), [log(entry(7, 3, b0="k"), bytes(torn))])

        self.assertEqual((letters(changed), taken), ("kbc", 1))

    def test_a_hive_grows_with_its_log(self) -> None:
        changed, _taken = registry_log.replay(hive(8, 7, "abc"), [log(entry(7, 5, b3="d", b4="e"))])

        self.assertEqual(letters(changed), "abcde")

    def test_damage_is_not_taken_for_a_hive(self) -> None:
        damaged = bytearray(hive(8, 7, "abc"))
        damaged[20] ^= 1

        for content, logs in ((bytes(damaged), []), (b"nothing", []), (hive(8, 7, "abc"), [log(entry(9, 3, b0="x"))])):
            with self.subTest(content=content[:8]), self.assertRaises(TornHive):
                registry_log.replay(content, logs)


class GuestTests(unittest.TestCase):
    """The same in a guest, whose file names have any letters."""

    path = "/Windows/System32/config/SYSTEM"

    def replay(self, files: dict[str, bytes]) -> tuple[WindowsGuest, int]:
        g = WindowsGuest(files)
        with tempfile.TemporaryDirectory() as folder:
            taken = registry.replay_log(g, "SYSTEM", folder)
            self.assertEqual(os.listdir(folder), [])
        return g, taken

    def test_the_hive_of_a_guest_is_brought_up_to_date(self) -> None:
        files = {self.path: hive(8, 7, "abc"), f"{self.path}.LOG1": log(entry(7, 3, b1="n"))}
        self.assertFalse(registry.is_complete(WindowsGuest(files), "SYSTEM"))
        g, taken = self.replay(files)

        self.assertEqual((letters(g.files[self.path]), taken), ("anc", 1))
        self.assertTrue(registry.is_complete(g, "SYSTEM"))

    def test_a_damaged_registry_stops_the_change(self) -> None:
        files = {self.path: b"nothing", f"{self.path}.LOG1": log(), f"{self.path}.LOG2": log()}
        self.assertFalse(registry.is_complete(WindowsGuest(files), "SYSTEM"))

        with self.assertRaisesRegex(WorkerError, "Restore another backup, or the disks alone"):
            self.replay(files)


if __name__ == "__main__":
    unittest.main()
