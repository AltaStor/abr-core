# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import unittest
from unittest.mock import patch
from zoneinfo import ZoneInfo

from python.srv.core.mongo_db_wrapper import BACKUPS
from python.srv.services.engine import point_records, server_time
from python.tests.srv.retention.test_min_fulls import MinFullsCase, _job

KYIV = ZoneInfo("Europe/Kyiv")
NEW_YORK = ZoneInfo("America/New_York")
ALL_TIERS = {"weekly": 5, "monthly": 5, "yearly": 5, "enabled": True}


def full(point_id: str, created_at: str) -> dict:
    return {
        "id": point_id,
        "created_at": created_at,
        "full_backup": True,
        "execution_type": "ActiveFull",
        "execution_reason": "ScheduledFull",
        "gfs_marks": {},
    }


def marks(points: list[dict], tier: str) -> dict[str, bool]:
    return {point["id"]: point["gfs_marks"][tier] for point in points}


def one_by_one(created: list[tuple[str, str]], gfs: dict, **options) -> list[dict]:
    points: list[dict] = []
    for point_id, created_at in created:
        points.append(full(point_id, created_at))
        point_records._apply_gfs_marks(points, gfs, **options)
    return points


class GfsPeriodZoneTests(unittest.TestCase):
    def test_a_full_after_local_midnight_on_the_first_of_the_month_starts_the_new_month(self) -> None:
        points = one_by_one(
            [("dec-31-noon", "2026-12-31T10:00:00+00:00"), ("jan-1-0030", "2026-12-31T22:30:00+00:00"), ("jan-1-noon", "2027-01-01T10:00:00+00:00")],
            ALL_TIERS,
            zone=KYIV,
        )

        self.assertEqual(marks(points, "monthly"), {"dec-31-noon": True, "jan-1-0030": True, "jan-1-noon": False})
        self.assertEqual(marks(points, "yearly"), {"dec-31-noon": True, "jan-1-0030": True, "jan-1-noon": False})

    def test_a_full_after_local_midnight_on_monday_starts_the_new_week(self) -> None:
        points = one_by_one(
            [("sun-noon", "2027-01-03T10:00:00+00:00"), ("mon-0030", "2027-01-03T22:30:00+00:00"), ("mon-noon", "2027-01-04T10:00:00+00:00")],
            ALL_TIERS,
            zone=KYIV,
        )

        self.assertEqual(marks(points, "weekly"), {"sun-noon": True, "mon-0030": True, "mon-noon": False})

    def test_a_zone_behind_utc_keeps_a_full_from_its_local_evening_in_the_old_month_and_year(self) -> None:
        points = one_by_one(
            [("dec-31-noon", "2026-12-31T17:00:00+00:00"), ("dec-31-2200", "2027-01-01T03:00:00+00:00"), ("jan-1-noon", "2027-01-01T17:00:00+00:00")],
            ALL_TIERS,
            zone=NEW_YORK,
        )

        self.assertEqual(marks(points, "monthly"), {"dec-31-noon": True, "dec-31-2200": False, "jan-1-noon": True})
        self.assertEqual(marks(points, "yearly"), {"dec-31-noon": True, "dec-31-2200": False, "jan-1-noon": True})

    def test_the_week_count_drops_the_oldest_local_week(self) -> None:
        points = one_by_one(
            [("w1", "2027-01-03T10:00:00+00:00"), ("w2", "2027-01-03T22:30:00+00:00"), ("w3", "2027-01-10T22:30:00+00:00")],
            {"weekly": 2, "monthly": 0, "yearly": 0, "enabled": True},
            zone=KYIV,
        )

        self.assertEqual(marks(points, "weekly"), {"w1": False, "w2": True, "w3": True})

    def test_a_summer_full_after_local_midnight_starts_the_new_month(self) -> None:
        points = one_by_one([("jun-30-noon", "2027-06-30T09:00:00+00:00"), ("jul-1-0030", "2027-06-30T21:30:00+00:00")], ALL_TIERS, zone=KYIV)

        self.assertEqual(marks(points, "monthly"), {"jun-30-noon": True, "jul-1-0030": True})

    def test_fulls_marked_in_two_utc_weeks_both_keep_their_marks_in_one_local_week(self) -> None:
        points = one_by_one([("mon-0100", "2027-01-03T23:00:00+00:00"), ("tue-0100", "2027-01-04T23:00:00+00:00")], ALL_TIERS, zone=ZoneInfo("UTC"))
        self.assertEqual(marks(points, "weekly"), {"mon-0100": True, "tue-0100": True})

        points.append(full("wed-0100", "2027-01-05T23:00:00+00:00"))
        point_records._apply_gfs_marks(points, ALL_TIERS, zone=KYIV)

        self.assertEqual(marks(points, "weekly"), {"mon-0100": True, "tue-0100": True, "wed-0100": False})

    def test_a_week_with_two_marked_fulls_still_counts_as_one_week(self) -> None:
        weeks = {"weekly": 1, "monthly": 0, "yearly": 0, "enabled": True}
        points = one_by_one([("mon-0100", "2027-01-03T23:00:00+00:00"), ("tue-0100", "2027-01-04T23:00:00+00:00")], weeks, zone=ZoneInfo("UTC"))

        points.append(full("next-mon", "2027-01-11T10:00:00+00:00"))
        point_records._apply_gfs_marks(points, weeks, zone=KYIV)

        self.assertEqual(marks(points, "weekly"), {"mon-0100": False, "tue-0100": False, "next-mon": True})

    def test_without_a_zone_the_periods_follow_the_appliance_zone(self) -> None:
        with patch.object(server_time, "_server_timezone_name", return_value="Europe/Kyiv"):
            points = one_by_one([("dec-31-noon", "2026-12-31T10:00:00+00:00"), ("jan-1-0030", "2026-12-31T22:30:00+00:00")], ALL_TIERS)

        self.assertEqual(marks(points, "monthly"), {"dec-31-noon": True, "jan-1-0030": True})

    def test_on_an_appliance_in_utc_the_periods_stay_as_before(self) -> None:
        with patch.object(server_time, "_server_timezone_name", return_value="UTC"):
            points = one_by_one([("dec-31-noon", "2026-12-31T10:00:00+00:00"), ("dec-31-2230", "2026-12-31T22:30:00+00:00")], ALL_TIERS)

        self.assertEqual(marks(points, "monthly"), {"dec-31-noon": True, "dec-31-2230": False})


class RetentionGfsZoneTests(MinFullsCase):
    def store_new_year(self) -> None:
        for point_id, created_at in (("dec-31-noon", "2026-12-31T10:00:00+00:00"), ("jan-1-0030", "2026-12-31T22:30:00+00:00")):
            point = point_records.normalize_backup_point(
                {
                    "id": point_id,
                    "job_id": "job-1",
                    "vm_id": "vm-1",
                    "vm_name": "demo-vm",
                    "repository_id": "repo-1",
                    "execution_type": "ActiveFull",
                    "segment_id": point_id,
                    "created_at": created_at,
                    "artifact": {"backup_root": f"/does/not/matter/{point_id}"},
                }
            )
            point["status"] = "available"
            BACKUPS[point_id] = point

    def monthly(self) -> dict[str, bool]:
        return {point_id: BACKUPS[point_id]["gfs_marks"]["monthly"] for point_id in ("dec-31-noon", "jan-1-0030")}

    def test_retention_counts_the_months_in_the_zone_of_the_job_schedule(self) -> None:
        self.store_new_year()
        schedule = {"kind": "daily", "time": "00:30", "timezone": "Europe/Kyiv", "enabled": True}

        with patch.object(server_time, "_server_timezone_name", return_value="UTC"):
            self.retain(_job(retention_days=100000, schedule=schedule, gfs={"enabled": True, "monthly": 3}))

        self.assertEqual(self.monthly(), {"dec-31-noon": True, "jan-1-0030": True})

    def test_retention_of_a_job_without_a_schedule_counts_the_months_in_the_appliance_zone(self) -> None:
        self.store_new_year()

        with patch.object(server_time, "_server_timezone_name", return_value="Europe/Kyiv"):
            self.retain(_job(retention_days=100000, schedule=None, gfs={"enabled": True, "monthly": 3}))

        self.assertEqual(self.monthly(), {"dec-31-noon": True, "jan-1-0030": True})

    def test_a_schedule_that_is_not_a_record_counts_the_months_in_the_appliance_zone(self) -> None:
        self.store_new_year()

        with patch.object(server_time, "_server_timezone_name", return_value="Europe/Kyiv"):
            self.retain(_job(retention_days=100000, schedule="daily", gfs={"enabled": True, "monthly": 3}))

        self.assertEqual(self.monthly(), {"dec-31-noon": True, "jan-1-0030": True})

    def test_a_schedule_zone_in_utc_wins_over_the_appliance_zone(self) -> None:
        self.store_new_year()
        schedule = {"kind": "daily", "time": "00:30", "timezone": "UTC", "enabled": True}

        with patch.object(server_time, "_server_timezone_name", return_value="Europe/Kyiv"):
            self.retain(_job(retention_days=100000, schedule=schedule, gfs={"enabled": True, "monthly": 3}))

        self.assertEqual(self.monthly(), {"dec-31-noon": False, "jan-1-0030": True})


if __name__ == "__main__":
    unittest.main()
