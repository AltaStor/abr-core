# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""The size of a disk as the records of inventories, sessions and restore points name it.

capacity_bytes is the exact size, which every hypervisor records. vSphere records written before it hold capacity_gb
alone, rounded to two decimals, so a size is compared with such a record at that precision.
"""

from __future__ import annotations

from typing import Any, Mapping

GIB = 1 << 30
GIB_DECIMALS = 2


def exact_capacity_bytes(disk: Mapping[str, Any]) -> int:
    """The size of a disk in bytes as it was read from the hypervisor, or 0 when the record has none."""
    try:
        return max(int(disk.get("capacity_bytes") or disk.get("configured_bytes") or 0), 0)
    except (TypeError, ValueError):
        return 0


def capacity_bytes(disk: Mapping[str, Any]) -> int:
    """The size of a disk in bytes, from capacity_gb when the record has no exact one, or 0 when it has neither."""
    exact = exact_capacity_bytes(disk)
    if exact:
        return exact
    try:
        return max(int(round(float(disk.get("capacity_gb") or 0) * GIB)), 0)
    except (TypeError, ValueError, OverflowError):
        return 0


def same_capacity(first: Mapping[str, Any], second: Mapping[str, Any]) -> bool:
    """Whether two records of a disk name the same size. A record that names none matches any."""
    size, other = capacity_bytes(first), capacity_bytes(second)
    if not size or not other:
        return True
    if exact_capacity_bytes(first) and exact_capacity_bytes(second):
        return size == other
    return round(size / GIB, GIB_DECIMALS) == round(other / GIB, GIB_DECIMALS)


def matches_recorded_size(disk: Mapping[str, Any], recorded: int) -> bool:
    """Whether a disk has a size recorded in bytes, which from an older record of it was taken from its rounded GB,
    and at least 1 GB."""
    size = capacity_bytes(disk)
    rounded = int(round(max(round(size / GIB, GIB_DECIMALS), 1.0) * GIB))
    return recorded in (size, rounded)


def capacity_text(disk: Mapping[str, Any]) -> str:
    """The size of a disk as messages name it, with its bytes when the record has them."""
    text = f"{round(capacity_bytes(disk) / GIB, GIB_DECIMALS)} GB"
    exact = exact_capacity_bytes(disk)
    return f"{text} ({exact} bytes)" if exact else text
