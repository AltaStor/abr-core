#!/usr/bin/python3
"""Opens a layout test point of the FLR spike through the plugin and checks it: what inspection finds, the mounts,
and the SHA-256 of every known file read inside the appliance."""

import argparse
import os
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import guestfs
from probe import start_nbdkit

SPIKE = os.environ.get("FLR_SPIKE_DIR", os.path.abspath("flr-spike"))

# Where each file group of build_layouts.py lies once inspection has mounted the guest's fstab.
PLACES = {
    "root": "/flr/root", "root-dirty": "/flr/root-dirty", "ext3": "/boot/flr/ext3", "xfs": "/srv/flr/xfs",
    "xfs-dirty": "/srv/flr/xfs-dirty", "btrfs-home": "/home/flr/btrfs-home", "btrfs-data": "/data/flr/btrfs-data",
    "md": "/data-md/flr/md",
}


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("state", choices=["clean", "dirty"])
    ap.add_argument("--disks", default="disk1,disk2,disk3,disk4", help="the disks to attach, to test a missing one")
    ap.add_argument("--sums", default=f"{SPIKE}/layouts/sha256.txt")
    args = ap.parse_args()

    ns = argparse.Namespace(folder=f"{SPIKE}/repo", path="layouts", mode="file", key_file=None,
                            filter=[], filter_param=[], raw=False)
    work = tempfile.mkdtemp(prefix="verify-", dir=os.environ.get("TMPDIR", "/tmp"))
    servers = [start_nbdkit(work, i, ns, f"{args.state}/{d}") for i, d in enumerate(args.disks.split(","))]
    t0 = time.time()
    g = guestfs.GuestFS(python_return_dict=True)
    g.set_memsize(512)
    for _, sock, _ in servers:
        g.add_drive_opts("", readonly=True, format="raw", protocol="nbd", server=[f"unix:{sock}"])
    g.launch()
    print("filesystems:", g.list_filesystems())
    print("lvs:", g.lvs(), "md:", g.list_md_devices())
    roots = g.inspect_os()
    print("roots:", roots)
    for root in roots:
        mps = g.inspect_get_mountpoints(root)
        print("mountpoints:", mps)
        for mp, dev in sorted(mps.items(), key=lambda kv: len(kv[0])):
            try:
                g.mount_ro(dev, mp)
            except RuntimeError as e:
                print(f"mount {mp} ({dev}) failed: {e}")
    print(f"ready in {time.time() - t0:.1f} s")
    for line in g.dmesg().splitlines():
        if any(k in line for k in ("recovery", "Recovery", "orphan", "md0", "degraded", "XFS (sdd)")):
            print("dmesg:", line.strip()[:160])

    ok = bad = missing = 0
    for line in open(args.sums):
        digest, name = line.split(None, 1)
        group, rest = name.strip().split("/", 1)
        path = f"{PLACES[group]}/{rest}"
        if not g.exists(path):
            missing += 1
            continue
        if g.checksum("sha256", path) == digest:
            ok += 1
        else:
            bad += 1
            print("mismatch", path)
    print(f"files: {ok} match, {bad} differ, {missing} missing; {time.time() - t0:.1f} s")
    g.umount_all()
    g.close()
    for p, _, _ in servers:
        p.terminate()


if __name__ == "__main__":
    main()
