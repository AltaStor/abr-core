# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import unittest

from python.srv.core.disk_sizes import capacity_bytes, capacity_text, matches_recorded_size, same_capacity

GIB = 1 << 30
MIB = 1 << 20
EXACT = {"capacity_bytes": 40 * GIB, "capacity_gb": 40.0}
GROWN = {"capacity_bytes": 40 * GIB + 4 * MIB, "capacity_gb": 40.0}
OLD = {"capacity_gb": 40.0}


class DiskSizeTests(unittest.TestCase):
    def test_the_exact_size_comes_first_and_the_rounded_one_stands_in_for_it(self) -> None:
        self.assertEqual(capacity_bytes(GROWN), 40 * GIB + 4 * MIB)
        self.assertEqual(capacity_bytes(OLD), 40 * GIB)
        self.assertEqual(capacity_bytes({}), 0)

    def test_two_exact_sizes_are_compared_to_the_byte(self) -> None:
        self.assertTrue(same_capacity(EXACT, dict(EXACT)))
        self.assertFalse(same_capacity(EXACT, GROWN))

    def test_an_older_record_is_compared_at_the_precision_it_has(self) -> None:
        self.assertTrue(same_capacity(OLD, GROWN))
        self.assertTrue(same_capacity(EXACT, OLD))
        self.assertFalse(same_capacity(OLD, {"capacity_bytes": 41 * GIB}))

    def test_a_record_without_a_size_matches_any(self) -> None:
        self.assertTrue(same_capacity({}, EXACT))

    def test_a_recorded_size_may_come_from_an_older_record(self) -> None:
        self.assertTrue(matches_recorded_size(GROWN, 40 * GIB + 4 * MIB))
        self.assertTrue(matches_recorded_size(GROWN, 40 * GIB))
        self.assertTrue(matches_recorded_size({"capacity_bytes": 512 * MIB}, GIB))
        self.assertFalse(matches_recorded_size(GROWN, 41 * GIB))

    def test_messages_name_the_bytes_when_they_are_known(self) -> None:
        self.assertEqual(capacity_text(EXACT), f"40.0 GB ({40 * GIB} bytes)")
        self.assertEqual(capacity_text(OLD), "40.0 GB")


if __name__ == "__main__":
    unittest.main()
