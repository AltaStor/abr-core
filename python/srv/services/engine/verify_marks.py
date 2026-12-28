# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""The corrupt marks a verify leaves on restore points, and those it clears."""

from __future__ import annotations

import logging
from typing import Any

from python.srv.core.mongo_db_wrapper import persist_backup
from python.srv.core.storage_tool import condense_disk_tool_message
from python.srv.core.utils import utc_now
from python.srv.services.engine import point_records
from python.srv.services.engine.constants import POINT_CORRUPT

LOGGER = logging.getLogger(__name__)

HEALTHY_POINT_STATUSES = {"available", "completed", "healthy"}


def _damaged_ancestor(point: dict[str, Any], by_id: dict[str, dict[str, Any]], damaged: set[str]) -> str | None:
    seen: set[str] = set()
    parent_id = str(point.get("parent_point_id") or "")
    while parent_id and parent_id in by_id and parent_id not in seen:
        if parent_id in damaged:
            return parent_id
        seen.add(parent_id)
        parent_id = str(by_id[parent_id].get("parent_point_id") or "")
    return None


def apply_verify_marks(
    outcomes: dict[str, list[dict[str, Any]]],
    *,
    session_id: str | None,
    found_by: str,
    quick: bool = False,
) -> dict[str, list[str]]:
    """Mark the points a verify found damaged, and those that build on them, and clear the marks of the points it
    found intact. A quick check read no data, so it clears nothing."""
    summary: dict[str, list[str]] = {"damaged": [], "dependent": [], "cleared": [], "corrupt_now": []}
    if not outcomes:
        return summary
    now = utc_now()
    chains = {
        str(point.get("chain_id") or "")
        for point in point_records.normalized_backup_points()
        if str(point.get("id") or "") in outcomes
    }
    for chain_id in chains:
        points = point_records.grouped_backup_points().get(chain_id, [])
        by_id = {str(point.get("id") or ""): point for point in points}
        cleared_by_check = {
            point_id
            for point_id, results in outcomes.items()
            if not quick and point_id in by_id and results and all(result.get("status") == "ok" for result in results)
        }
        found: dict[str, dict[str, Any]] = {}
        damaged: set[str] = set()
        for point_id, point in by_id.items():
            corrupt = [result for result in outcomes.get(point_id) or [] if result.get("status") == "corrupt"]
            corruption = point.get("corruption") if isinstance(point.get("corruption"), dict) else {}
            if corrupt:
                found[point_id] = corrupt[0]
                damaged.add(point_id)
            elif (
                point.get("status") == POINT_CORRUPT
                and corruption.get("kind") == "damaged"
                and point_id not in cleared_by_check
            ):
                damaged.add(point_id)
        for point_id, point in by_id.items():
            status = str(point.get("status") or "available")
            corruption = point.get("corruption") if isinstance(point.get("corruption"), dict) else {}
            if point_id in damaged:
                if point_id not in found or (status not in HEALTHY_POINT_STATUSES and status != POINT_CORRUPT):
                    continue
                result = found[point_id]
                point["status"] = POINT_CORRUPT
                point["corruption"] = {
                    "kind": "damaged",
                    "found_at": now,
                    "found_by": found_by,
                    "session_id": session_id,
                    "message": str(result.get("message") or ""),
                    "corrupt_ranges": result.get("corrupt_ranges"),
                    "data_ranges": result.get("data_ranges"),
                    **({"foreign_files": True} if result.get("foreign_files") else {}),
                }
                persist_backup(point)
                summary["damaged"].append(point_id)
                LOGGER.warning(
                    "Verification found damaged data in restore point %s of chain %s (%s); it and the restore points "
                    "that build on it are marked corrupt and are not offered for restore",
                    point_id,
                    chain_id,
                    condense_disk_tool_message(str(result.get("message") or "")) or "damaged data",
                )
                continue
            ancestor = _damaged_ancestor(point, by_id, damaged)
            if ancestor:
                if status not in HEALTHY_POINT_STATUSES and status != POINT_CORRUPT:
                    continue
                if status == POINT_CORRUPT and corruption.get("damaged_point_id") == ancestor:
                    continue
                point["status"] = POINT_CORRUPT
                point["corruption"] = {
                    "kind": "dependent",
                    "damaged_point_id": ancestor,
                    "found_at": now,
                    "found_by": found_by,
                    "session_id": session_id,
                }
                persist_backup(point)
                summary["dependent"].append(point_id)
                continue
            if status != POINT_CORRUPT:
                continue
            if corruption.get("kind") == "damaged" and point_id not in cleared_by_check:
                continue
            point["status"] = "available"
            point["corruption"] = None
            persist_backup(point)
            summary["cleared"].append(point_id)
            LOGGER.info(
                "Verification found restore point %s of chain %s intact again; it is no longer marked corrupt",
                point_id,
                chain_id,
            )
        summary["corrupt_now"].extend(
            point_id for point_id, point in by_id.items() if point.get("status") == POINT_CORRUPT
        )
    return summary
