# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""The log of a registry hive, and its replay.

Windows writes a change of a hive to its log first and to the hive up to an hour later. In a backup of a running VM
the hive is therefore behind. hivex knows no log: it would write the old hive back and mark it as complete, and Windows
would never read the log again. So the log is replayed before a hive is changed, as Windows does it at its start.
"""

from __future__ import annotations

import struct
from typing import Iterable, Iterator, NamedTuple

BLOCK = 4096
# The entries of a log start behind its own copy of the hive's header, and each fills whole sectors.
SECTOR = 512
ENTRY_HEADER = 40
WORD = 0xFFFFFFFF
# The start value of the checksum that Windows uses here, which is Marvin32
SEED = (0x7A4E55C5, 0x82EF4D88)


class TornHive(ValueError):
    """The hive cannot be completed: its header or what its log should hold is damaged."""


class Entry(NamedTuple):
    sequence: int
    bins_size: int
    pages: tuple[tuple[int, bytes], ...]


def checksum(data: bytes) -> bytes:
    low, high = SEED
    whole = len(data) & ~3
    last = data[whole:] + b"\x80"
    for (word,) in struct.iter_unpack("<I", data[:whole] + last.ljust(4, b"\0") + bytes(4)):
        low = (low + word) & WORD
        high ^= low
        low = ((low << 20 | low >> 12) + high) & WORD
        high = (high << 9 | high >> 23) & WORD ^ low
        low = ((low << 27 | low >> 5) + high) & WORD
        high = (high << 19 | high >> 13) & WORD
    return struct.pack("<II", low, high)


def _header_sum(header: bytes) -> int:
    found = 0
    for (word,) in struct.iter_unpack("<I", header[:508]):
        found ^= word
    return {0: 1, WORD: WORD - 1}.get(found, found)


def entries(log: bytes, since: int = 0) -> Iterator[Entry]:
    """The entries of one log from a number on, up to the first that is not complete."""
    at = SECTOR
    while log[at : at + 4] == b"HvLE":
        size, _flags, sequence, bins_size, count = struct.unpack_from("<5I", log, at + 4)
        entry = log[at : at + size]
        pages_at = ENTRY_HEADER + 8 * count
        if size % SECTOR or len(entry) < max(size, pages_at) or bins_size % BLOCK:
            return
        at += size
        if sequence < since:
            continue
        if checksum(entry[:32]) != entry[32:40] or checksum(entry[ENTRY_HEADER:]) != entry[24:32]:
            return
        pages = []
        for offset, length in struct.iter_unpack("<II", entry[ENTRY_HEADER:pages_at]):
            pages.append((offset, entry[pages_at : pages_at + length]))
            pages_at += length
            if pages_at > size or offset + length > bins_size:
                return
        yield Entry(sequence, bins_size, tuple(pages))


def is_complete(header: bytes) -> bool:
    """Whether Windows wrote everything to the hive, as its first 512 bytes tell."""
    if header[:4] != b"regf" or len(header) < SECTOR:
        raise TornHive("its header is damaged")
    first, second = struct.unpack_from("<II", header, 4)
    if _header_sum(header) != struct.unpack_from("<I", header, 508)[0]:
        raise TornHive("its header is damaged")
    return first == second


def replay(hive: bytes, logs: Iterable[bytes]) -> tuple[bytes, int]:
    """The complete hive and how many entries of its logs it took. Windows has two logs and fills them in turn, so the
    entries are put in order by their numbers. Older ones are in the hive already."""
    if is_complete(hive[:SECTOR]):
        return hive, 0
    sequence = struct.unpack_from("<I", hive, 8)[0]
    known = {entry.sequence: entry for log in logs for entry in entries(log, sequence)}
    changed, taken, bins_size = bytearray(hive), 0, struct.unpack_from("<I", hive, 40)[0]
    while sequence in known:
        entry = known[sequence]
        bins_size = entry.bins_size
        if len(changed) < BLOCK + bins_size:
            changed.extend(bytes(BLOCK + bins_size - len(changed)))
        for offset, page in entry.pages:
            changed[BLOCK + offset : BLOCK + offset + len(page)] = page
        sequence, taken = sequence + 1, taken + 1
    if not taken:
        raise TornHive("its log has none of the changes that it is missing")
    struct.pack_into("<II", changed, 4, sequence, sequence)
    struct.pack_into("<I", changed, 40, bins_size)
    struct.pack_into("<I", changed, 508, _header_sum(bytes(changed[:SECTOR])))
    return bytes(changed), taken
