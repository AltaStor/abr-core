# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""How long a program that moves a disk may report no progress, when a line for each percent is its only sign of life."""

from __future__ import annotations

MIB = 1 << 20
SLOWEST_BYTES_PER_SECOND = MIB
# Once a disk is copied, the host may still hold much of it in its memory and send it on without another line
SLOWEST_FLUSH_BYTES_PER_SECOND = 10 * MIB


def progress_timeout_seconds(
    base_timeout_seconds: int, capacity_bytes: int, *, bandwidth_limit_mib: int | None = None
) -> int:
    """A percent of a large disk takes a slow storage long, so the time grows with the disk, at 1 MB/s. A bandwidth
    limit near that gets twice the time it needs."""
    speed = min(SLOWEST_BYTES_PER_SECOND, bandwidth_limit_mib * MIB / 2) if bandwidth_limit_mib else SLOWEST_BYTES_PER_SECOND
    return max(base_timeout_seconds, int(capacity_bytes / 100 / speed))


def flush_timeout_seconds(base_timeout_seconds: int, capacity_bytes: int) -> int:
    """The same for the end of a disk, after its last percent."""
    return max(base_timeout_seconds, int(capacity_bytes / SLOWEST_FLUSH_BYTES_PER_SECOND))
