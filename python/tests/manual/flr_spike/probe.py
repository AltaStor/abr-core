#!/usr/bin/python3
"""FLR spike probe: serve each disk of a restore point with nbdkit-abr-plugin and read it with libguestfs.

It does what the FLR worker will do, with timings: one nbdkit per disk on a Unix socket, the sockets as read-only
NBD drives of one libguestfs appliance, OS inspection, read-only mounts, folder listings, a search and a tar stream.
At the end it reports memory of qemu and nbdkit, the overlay's size and the plugin's read and decode counters.
"""

import argparse
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import time

import guestfs

PLUGIN = os.environ.get("PLUGIN", "nbdkit-abr-plugin.so")


def log(msg):
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def proc_mem(pid):
    """Current and peak resident memory of a process, in MiB."""
    try:
        text = open(f"/proc/{pid}/status").read()
    except OSError:
        return None
    rss = int(re.search(r"VmRSS:\s+(\d+)", text).group(1)) // 1024
    hwm = int(re.search(r"VmHWM:\s+(\d+)", text).group(1)) // 1024
    return {"rss_mib": rss, "peak_mib": hwm}


def start_nbdkit(work, index, args, chain):
    """One nbdkit per disk, in the foreground, read-only, on a Unix socket; waits for the socket."""
    sock = os.path.join(work, f"disk{index}.sock")
    errlog = open(os.path.join(work, f"nbdkit{index}.log"), "w")
    filters = [f"--filter={f}" for f in args.filter]
    cmd = ["nbdkit", "-f", "-v", "-r", "-U", sock, "--exit-with-parent", *filters]
    if args.raw:
        cmd += ["file", chain, *args.filter_param]
    else:
        cmd += [PLUGIN, f"folder={args.folder}", f"chain={chain}", *args.filter_param]
    if args.path and not args.raw:
        cmd.append(f"path={args.path}")
    if args.mode == "s3":
        cmd += ["mode=s3", f"endpoint={args.endpoint}", f"region={args.region}", f"aws-profile={args.aws_profile}",
                "path-style=true"]
    pass_fds = ()
    if args.key_file:
        r, w = os.pipe()
        os.write(w, open(args.key_file, "rb").read())
        os.close(w)
        cmd.append(f"key=-{r}")
        pass_fds = (r,)
    p = subprocess.Popen(cmd, stdout=errlog, stderr=subprocess.STDOUT, pass_fds=pass_fds)
    for fd in pass_fds:
        os.close(fd)
    deadline = time.time() + 120
    while not os.path.exists(sock):
        if p.poll() is not None:
            sys.exit(f"nbdkit for disk {index} ended with {p.returncode}, see {errlog.name}")
        if time.time() > deadline:
            sys.exit(f"nbdkit for disk {index} did not open its socket")
        time.sleep(0.05)
    return p, sock, errlog.name


def timed(name, results, fn, *a, **kw):
    t = time.time()
    value = fn(*a, **kw)
    results[name] = round(time.time() - t, 2)
    return value


def count_tree(g, root, limit):
    """Walks a folder with ls0 and lstatnslist, as paged listings would, and counts entries and bytes."""
    entries = files = size = 0
    stack = [root]
    while stack and entries < limit:
        folder = stack.pop()
        try:
            names = g.ls(folder)
        except RuntimeError:
            continue
        if not names:
            continue
        stats = g.lstatnslist(folder, names)
        for name, st in zip(names, stats):
            entries += 1
            mode = st["st_mode"]
            if (mode & 0o170000) == 0o040000:
                stack.append(folder.rstrip("/") + "/" + name)
            elif (mode & 0o170000) == 0o100000:
                files += 1
                size += st["st_size"]
    return {"entries": entries, "files": files, "bytes": size}


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--folder", default="", help="repository folder, or the bucket with --mode s3")
    ap.add_argument("--raw", action="store_true", help="each --disk is a raw image served by nbdkit's file plugin")
    ap.add_argument("--path", default="", help="subfolder of the backups in the repository")
    ap.add_argument("--disk", action="append", required=True, help="one disk's chain: full,inc1,...")
    ap.add_argument("--mode", choices=["file", "s3"], default="file")
    ap.add_argument("--endpoint", default="")
    ap.add_argument("--region", default="us-east-1")
    ap.add_argument("--aws-profile", default="default")
    ap.add_argument("--key-file", help="file with the decryption key, passed to nbdkit on a pipe")
    ap.add_argument("--filter", action="append", default=[], help="nbdkit filter in front of the plugin")
    ap.add_argument("--filter-param", action="append", default=[], help="a filter's parameter, KEY=VALUE")
    ap.add_argument("--tcg", action="store_true", help="force TCG emulation")
    ap.add_argument("--memsize", type=int, default=0, help="appliance memory in MiB")
    ap.add_argument("--list", action="append", default=[], help="folder to list, as /mountpoint/path")
    ap.add_argument("--walk", default="", help="folder to walk with listings, as a search would")
    ap.add_argument("--walk-limit", type=int, default=200000)
    ap.add_argument("--find", default="", help="folder to search with find0")
    ap.add_argument("--tar", default="", help="folder to stream as tar")
    ap.add_argument("--json", help="write the results here")
    args = ap.parse_args()

    if args.tcg:
        os.environ["LIBGUESTFS_BACKEND_SETTINGS"] = "force_tcg"
    work = tempfile.mkdtemp(prefix="probe-", dir=os.environ.get("TMPDIR", "/tmp"))
    results = {"args": vars(args), "times": {}}
    times = results["times"]
    t0 = time.time()

    servers = []
    for i, chain in enumerate(args.disk):
        servers.append(timed(f"nbdkit_open_{i}", times, start_nbdkit, work, i, args, chain))

    g = guestfs.GuestFS(python_return_dict=True)
    if args.memsize:
        g.set_memsize(args.memsize)
    results["memsize_mib"] = g.get_memsize()
    for _, sock, _ in servers:
        g.add_drive_opts("", readonly=True, format="raw", protocol="nbd", server=[f"unix:{sock}"])
    timed("launch", times, g.launch)
    log(f"launched in {times['launch']} s")

    results["filesystems"] = timed("list_filesystems", times, g.list_filesystems)
    results["lvs"] = g.lvs()
    results["md"] = g.list_md_devices()
    try:
        results["ldm"] = g.list_ldm_volumes()
    except RuntimeError as e:
        results["ldm"] = str(e)
    roots = timed("inspect_os", times, g.inspect_os)
    results["roots"] = {}
    mounted = set()
    for root in roots:
        info = {
            "type": g.inspect_get_type(root), "distro": g.inspect_get_distro(root),
            "product": g.inspect_get_product_name(root),
            "version": f"{g.inspect_get_major_version(root)}.{g.inspect_get_minor_version(root)}",
            "mountpoints": g.inspect_get_mountpoints(root),
        }
        if info["type"] == "windows":
            info["drives"] = g.inspect_get_drive_mappings(root)
        results["roots"][root] = info
        t = time.time()
        for mp, dev in sorted(info["mountpoints"].items(), key=lambda kv: len(kv[0])):
            try:
                g.mount_ro(dev, mp)
                mounted.add(dev)
            except RuntimeError as e:
                info.setdefault("mount_errors", {})[mp] = str(e)
        times[f"mount_{root}"] = round(time.time() - t, 2)
    times["ready"] = round(time.time() - t0, 2)
    log(f"ready in {times['ready']} s: {json.dumps(results['roots'])}")

    # File systems inspection did not mount: what a session lists under other volumes.
    others = {}
    for dev, fstype in results["filesystems"].items():
        if dev in mounted or fstype in ("swap", "unknown"):
            continue
        others[dev] = {"type": fstype}
        try:
            g.mkmountpoint(f"/.other{len(others)}")
            g.mount_ro(dev, f"/.other{len(others)}")
            others[dev]["top"] = g.ls(f"/.other{len(others)}")[:20]
            others[dev]["statvfs"] = {k: v for k, v in g.statvfs(f"/.other{len(others)}").items()
                                      if k in ("bsize", "blocks", "bfree")}
        except RuntimeError as e:
            others[dev]["error"] = str(e)
    results["other_volumes"] = others

    listings = results["listings"] = {}
    for folder in args.list:
        t = time.time()
        names = g.ls(folder)
        stats = g.lstatnslist(folder, names) if names else []
        listings[folder] = {"entries": len(names), "seconds": round(time.time() - t, 2)}
        log(f"list {folder}: {len(names)} entries in {listings[folder]['seconds']} s")
    if args.walk:
        results["walk"] = timed("walk", times, count_tree, g, args.walk, args.walk_limit)
        log(f"walk {args.walk}: {results['walk']} in {times['walk']} s")
    if args.find:
        out = os.path.join(work, "find0")
        timed("find", times, g.find0, args.find, out)
        results["find_entries"] = open(out, "rb").read().count(b"\0")
        log(f"find {args.find}: {results['find_entries']} entries in {times['find']} s")
    if args.tar:
        out = os.path.join(work, "out.tar")
        timed("tar", times, g.tar_out, args.tar, out, numericowner=True, xattrs=True, selinux=True, acls=True)
        size = os.path.getsize(out)
        results["tar_bytes"] = size
        results["tar_mb_s"] = round(size / 1e6 / max(times["tar"], 0.01), 1)
        os.unlink(out)
        log(f"tar {args.tar}: {size / 1e6:.0f} MB in {times['tar']} s, {results['tar_mb_s']} MB/s")

    results["qemu_mem"] = proc_mem(g.get_pid())
    results["nbdkit_mem"] = [proc_mem(p.pid) for p, _, _ in servers]
    overlays = subprocess.run(["sh", "-c", f"du -k {os.environ.get('TMPDIR', '/tmp')}/libguestfs*/overlay* 2>/dev/null"],
                              capture_output=True, text=True).stdout.split()
    results["overlay_kib"] = sum(int(x) for x in overlays[0::2])

    g.umount_all()
    g.shutdown()
    g.close()
    for p, _, logname in servers:
        p.send_signal(signal.SIGTERM)
        p.wait(30)
    stats = []
    for _, _, logname in servers:
        text = open(logname).read()
        stats.append([line.split("debug: ", 1)[-1] for line in text.splitlines()
                      if re.search(r"debug: (served|.*chain of|cache|readahead)", line)][-4:])
    results["plugin_stats"] = stats
    times["total"] = round(time.time() - t0, 2)
    log(f"total {times['total']} s; qemu {results['qemu_mem']}, nbdkit {results['nbdkit_mem']}, "
        f"overlay {results['overlay_kib']} KiB")
    for s in stats:
        log(f"plugin: {s}")
    if args.json:
        json.dump(results, open(args.json, "w"), indent=1, default=str)


if __name__ == "__main__":
    main()
