#!/usr/bin/python3
"""Replays the reads of an nbdkit -v log against a chain's indexes and counts the chunk decodes per cache policy.

The chain is given as .abri index files from the full backup to the newest incremental. A read is split over the
chunks that serve it: the newest backup with a chunk over a byte serves it, and a byte no chunk covers reads as zeros.
The "last" policy is the plugin's own, the last decoded chunk of each backup; the others are LRU caches of decoded
chunks bounded by the bytes they hold.
"""

import argparse
import bisect
import collections
import re
import struct

HEADER = 4096
RECORD = 32


def load_index(path):
    """Chunks of one backup sorted by disk offset, as (offset, length) lists."""
    data = open(path, "rb").read()
    chunks = []
    for i in range((len(data) - HEADER) // RECORD):
        _, _, _, orig_offset, orig_length, _ = struct.unpack_from("<QIIQII", data, HEADER + i * RECORD)
        chunks.append((orig_offset, orig_length))
    chunks.sort()
    return [c[0] for c in chunks], [c[1] for c in chunks]


def chunk_at(index, pos):
    """The chunk of one backup over a byte, and where the next chunk starts, or None and the next chunk's start."""
    starts, lengths = index
    i = bisect.bisect_right(starts, pos) - 1
    if i >= 0 and pos < starts[i] + lengths[i]:
        return i, starts[i] + lengths[i]
    nxt = starts[i + 1] if i + 1 < len(starts) else 1 << 62
    return None, nxt


def chunks_for(chain, offset, count):
    """The (backup, chunk, length) list that serves one read, in order."""
    out = []
    pos, end = offset, offset + count
    while pos < end:
        step = end
        hit = None
        for b in range(len(chain) - 1, -1, -1):
            i, nxt = chunk_at(chain[b], pos)
            if i is not None:
                hit = (b, i, chain[b][1][i])
                step = min(step, nxt)
                break
            step = min(step, nxt)
        # A newer backup's chunk that starts inside this span takes over from there.
        if hit:
            for b in range(len(chain) - 1, hit[0], -1):
                _, nxt = chunk_at(chain[b], pos)
                step = min(step, nxt)
            out.append(hit)
        pos = max(step, pos + 1)
    return out


def simulate(reads, chain, policy, capacity):
    decodes = decoded_bytes = 0
    last = {}
    lru = collections.OrderedDict()
    held = 0
    for offset, count in reads:
        for b, i, length in chunks_for(chain, offset, count):
            if policy == "last":
                if last.get(b) != i:
                    last[b] = i
                    decodes += 1
                    decoded_bytes += length
                continue
            key = (b, i)
            if key in lru:
                lru.move_to_end(key)
                continue
            decodes += 1
            decoded_bytes += length
            lru[key] = length
            held += length
            while held > capacity and len(lru) > 1:
                _, size = lru.popitem(last=False)
                held -= size
    return decodes, decoded_bytes


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("log", help="nbdkit -v log with the plugin's pread lines")
    ap.add_argument("index", nargs="+", help=".abri files, full backup first")
    ap.add_argument("--sizes", default="16,64,128,256,512,4096", help="LRU sizes in MiB")
    args = ap.parse_args()

    reads = [(int(m.group(2)), int(m.group(1)))
             for m in re.finditer(r"pread count=(\d+) offset=(\d+)", open(args.log).read())]
    chain = [load_index(p) for p in args.index]
    sizes = collections.Counter(min(4 << 20, 1 << max(0, (c - 1).bit_length())) for _, c in reads)
    print(f"{len(reads)} reads, {sum(c for _, c in reads) / 2**20:.0f} MiB; sizes: "
          + ", ".join(f"{s >> 10}K {n}" for s, n in sorted(sizes.items())))
    total_chunks = sum(len(c[0]) for c in chain)
    print(f"chain: {len(chain)} backups, {total_chunks} chunks")
    d, nbytes = simulate(reads, chain, "last", 0)
    print(f"last chunk per backup: {d} decodes, {nbytes / 2**20:.0f} MiB decoded")
    for mib in [int(x) for x in args.sizes.split(",")]:
        d, nbytes = simulate(reads, chain, "lru", mib << 20)
        print(f"LRU {mib:>5} MiB: {d} decodes, {nbytes / 2**20:.0f} MiB decoded")


if __name__ == "__main__":
    main()
