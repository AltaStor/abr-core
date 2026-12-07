#!/usr/bin/python3
"""Opens a Windows test point of the FLR spike through the plugin and checks it: inspection and drive letters,
mounts, listing times of large folders, NTFS specifics, and the SHA-256 lists the guest wrote at install."""

import argparse
import json
import os
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import guestfs
from probe import proc_mem, start_nbdkit


def guest_path(g, windows_path, drives):
    """A Windows path such as F:\\flr\\x.txt as a path in the appliance, with case resolved."""
    letter, rest = windows_path[0].upper(), windows_path[2:].replace("\\", "/")
    return g.case_sensitive_path(f"/{letter}{rest}") if letter in drives else None


def check_sums(g, listing, drives):
    ok = bad = missing = 0
    for line in g.cat(listing).lstrip("\ufeff").splitlines():
        if not line.strip():
            continue
        digest, path = line.split(None, 1)
        try:
            p = guest_path(g, path.strip(), drives)
        except RuntimeError:
            p = None
        if not p or not g.exists(p):
            missing += 1
        elif g.checksum("sha256", p) == digest:
            ok += 1
        else:
            bad += 1
    return {"match": ok, "differ": bad, "missing": missing}


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--folder", required=True)
    ap.add_argument("--path", default="")
    ap.add_argument("--disk", action="append", required=True)
    ap.add_argument("--mode", default="file")
    ap.add_argument("--endpoint", default="")
    ap.add_argument("--region", default="us-east-1")
    ap.add_argument("--aws-profile", default="default")
    ap.add_argument("--tcg", action="store_true")
    ap.add_argument("--memsize", type=int, default=512)
    ap.add_argument("--quick", action="store_true", help="stop after the session is ready and the large listings")
    ap.add_argument("--no-find", action="store_true", help="skip the walk of C:\\Windows, which is slow without a cache")
    ap.add_argument("--json")
    args = ap.parse_args()
    if args.tcg:
        os.environ["LIBGUESTFS_BACKEND_SETTINGS"] = "force_tcg"

    ns = argparse.Namespace(folder=args.folder, path=args.path, mode=args.mode, endpoint=args.endpoint,
                            region=args.region, aws_profile=args.aws_profile, key_file=None, filter=[],
                            filter_param=[], raw=False)
    work = tempfile.mkdtemp(prefix="win-", dir=os.environ.get("TMPDIR", "/tmp"))
    servers = [start_nbdkit(work, i, ns, chain) for i, chain in enumerate(args.disk)]
    r = {"times": {}}
    t0 = time.time()
    g = guestfs.GuestFS(python_return_dict=True)
    g.set_memsize(args.memsize)
    for _, sock, _ in servers:
        g.add_drive_opts("", readonly=True, format="raw", protocol="nbd", server=[f"unix:{sock}"])
    g.launch()
    r["times"]["launch"] = round(time.time() - t0, 1)
    r["filesystems"] = g.list_filesystems()
    roots = g.inspect_os()
    r["times"]["inspect"] = round(time.time() - t0, 1)
    if not roots:
        sys.exit(f"no OS found: {r}")
    root = roots[0]
    r["os"] = {"product": g.inspect_get_product_name(root), "variant": g.inspect_get_product_variant(root),
               "version": f"{g.inspect_get_major_version(root)}.{g.inspect_get_minor_version(root)}",
               "systemroot": g.inspect_get_windows_systemroot(root)}
    drives = g.inspect_get_drive_mappings(root)
    r["drives"] = drives
    r["mount_errors"] = {}
    for letter, dev in sorted(drives.items()):
        g.mkmountpoint(f"/{letter}")
        try:
            g.mount_ro(dev, f"/{letter}")
        except RuntimeError as e:
            r["mount_errors"][letter] = str(e)
    r["times"]["ready"] = round(time.time() - t0, 1)
    others = [d for d, t in r["filesystems"].items() if d not in drives.values() and t not in ("unknown", "swap")]
    r["other_volumes"] = {}
    for i, dev in enumerate(others):
        g.mkmountpoint(f"/.other{i}")
        try:
            label = g.vfs_label(dev)
            g.mount_ro(dev, f"/.other{i}")
            r["other_volumes"][dev] = {"type": r["filesystems"][dev], "label": label, "top": g.ls(f"/.other{i}")[:8]}
        except RuntimeError as e:
            r["other_volumes"][dev] = {"error": str(e)}
    print(f"ready in {r['times']['ready']} s: {r['os']}, drives {drives}, other {r['other_volumes']}", flush=True)

    for folder in ("/C/Windows/System32", "/C/Windows/WinSxS"):
        t = time.time()
        p = g.case_sensitive_path(folder)
        names = g.ls(p)
        g.lstatnslist(p, names[:1000]) if names else None
        r["times"][f"list {folder}"] = round(time.time() - t, 2)
        r[f"entries {folder}"] = len(names)
    print(f"listed: {r['times']}", flush=True)
    if args.quick:
        r["qemu_mem"] = proc_mem(g.get_pid())
        g.close()
        for p, _, logname in servers:
            p.terminate()
            p.wait(30)
            r.setdefault("plugin", []).append([l.split("debug: ", 1)[-1] for l in open(logname) if "served" in l][-1:])
        print(json.dumps({k: v for k, v in r.items() if k != "filesystems"}, indent=1, default=str))
        if args.json:
            json.dump(r, open(args.json, "w"), indent=1, default=str)
        return
    if not args.no_find:
        t = time.time()
        r["find_windows"] = len(g.find(g.case_sensitive_path("/C/Windows")))
        r["times"]["find /C/Windows"] = round(time.time() - t, 1)

    def attempt(fn):
        try:
            return fn()
        except RuntimeError as e:
            return f"error: {e}"

    r["ntfs"] = {
        "hiberfil": attempt(lambda: g.filesize(g.case_sensitive_path("/C/hiberfil.sys"))),
        "pagefile": attempt(lambda: g.filesize(g.case_sensitive_path("/C/pagefile.sys"))),
        "unicode_folder": attempt(lambda: [n for n in g.ls("/F/flr") if n.startswith("unicode")]),
        "ads_xattrs": attempt(lambda: [x["attrname"] for x in g.lgetxattrs("/F/flr/ads.txt")]),
    }
    t = time.time()
    if "F" in drives:
        r["sums_F"] = check_sums(g, "/F/flr-sha256.txt", drives)
    r["sums_C"] = check_sums(g, "/C/flr-system32-sha256.txt", drives)
    r["times"]["checksums"] = round(time.time() - t, 1)
    r["qemu_mem"] = proc_mem(g.get_pid())
    g.umount_all()
    g.close()
    for p, _, logname in servers:
        p.terminate()
        p.wait(30)
        r.setdefault("plugin", []).append([l.split("debug: ", 1)[-1] for l in open(logname) if "served" in l][-1:])
    r["times"]["total"] = round(time.time() - t0, 1)
    print(json.dumps({k: v for k, v in r.items() if k != "filesystems"}, indent=1, default=str))
    if args.json:
        json.dump(r, open(args.json, "w"), indent=1, default=str)


if __name__ == "__main__":
    main()
