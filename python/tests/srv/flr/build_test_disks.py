#!/usr/bin/python3
# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""Builds the disks of the FLR worker's image tests and backs them up as chains, as abr-core would find them.

disk1 is a GPT disk: an EFI partition (vfat), an NTFS data partition and an LVM volume group with an ext4 root and
an ext4 /home. disk2 is a whole-disk xfs mounted as /srv. The root's fstab and os-release make the guest a Debian
13 that inspection recognizes. Files cover a folder of 2,500 entries, links, owners, modes, an extended attribute,
an ACL, names in UTF-8 and a large file.

disk1 is backed up as a full through a qemu-storage-daemon export with a dirty bitmap, changed through the same
export and backed up again as an incremental. disk2 is backed up once, encrypted. The chains go to
OUT/repo/job/s1 and s2, and OUT/expected.json gives the key, the chains and the SHA-256 of the files at the
incremental, by the path they get in an archive.

Run with the system Python, which has python3-guestfs: build_test_disks.py OUT ABR_NBD_TOOL
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import random
import subprocess
import sys
import tarfile
import time

import guestfs

KEY = "flr-test-key-0123456789"
FSTAB = """# FLR worker test guest
LABEL=flrroot / ext4 defaults 0 1
LABEL=flrhome /home ext4 defaults 0 2
LABEL=EFI /boot/efi vfat umask=0077 0 1
LABEL=flrsrv /srv xfs defaults 0 2
"""
OS_RELEASE = 'PRETTY_NAME="Debian GNU/Linux 13 (trixie)"\nNAME="Debian GNU/Linux"\nVERSION_ID="13"\nID=debian\n'
MANY = 2500


def data(name: str, size: int) -> bytes:
    """Content that a test can check without the image."""
    return random.Random(name).randbytes(size)


def many_files_tar() -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        for index in range(MANY):
            payload = f"file {index}\n".encode()
            info = tarfile.TarInfo(f"f{index:04d}.txt")
            info.size, info.mtime = len(payload), 1_700_000_000
            archive.addfile(info, io.BytesIO(payload))
    return buffer.getvalue()


def write(g: guestfs.GuestFS, path: str, content: bytes, sums: dict, name: str) -> None:
    g.write(path, content)
    sums[name] = hashlib.sha256(content).hexdigest()


def build(out: str, sums: dict) -> None:
    disk1, disk2 = f"{out}/disk1.qcow2", f"{out}/disk2.raw"
    subprocess.run(["qemu-img", "create", "-q", "-f", "qcow2", disk1, "320M"], check=True)
    with open(disk2, "wb") as handle:
        handle.truncate(320 << 20)
    # The appliance has no mkfs.xfs without libguestfs-xfs; the host's makes the whole-disk xfs.
    subprocess.run(["/sbin/mkfs.xfs", "-q", "-L", "flrsrv", disk2], check=True)

    g = guestfs.GuestFS(python_return_dict=True)
    g.add_drive_opts(disk1, format="qcow2")
    g.add_drive_opts(disk2, format="raw")
    g.launch()
    g.part_init("/dev/sda", "gpt")
    g.part_add("/dev/sda", "p", 2048, 2048 + (32 << 11) - 1)
    g.part_add("/dev/sda", "p", 2048 + (32 << 11), 2048 + (80 << 11) - 1)
    g.part_add("/dev/sda", "p", 2048 + (80 << 11), -2048)
    g.mkfs("vfat", "/dev/sda1", label="EFI")
    g.mkfs("ntfs", "/dev/sda2", label="DATA")
    g.pvcreate("/dev/sda3")
    g.vgcreate("vgflr", ["/dev/sda3"])
    g.lvcreate("root", "vgflr", 160)
    g.lvcreate_free("home", "vgflr", 100)
    g.mkfs("ext4", "/dev/vgflr/root", label="flrroot")
    g.mkfs("ext4", "/dev/vgflr/home", label="flrhome")

    g.mount("/dev/sda2", "/")
    g.mkdir_p("/Docs/Sub")
    write(g, "/Docs/report.txt", b"quarterly report\r\n", sums, "volumes/DATA/Docs/report.txt")
    write(g, "/Docs/Sub/deep.txt", data("deep", 70_000), sums, "volumes/DATA/Docs/Sub/deep.txt")
    write(g, "/Docs/Отчёт.txt", "отчёт\r\n".encode(), sums, "volumes/DATA/Docs/Отчёт.txt")
    g.umount_all()

    g.mount("/dev/vgflr/root", "/")
    for folder in ("/etc", "/bin", "/sbin", "/usr/bin", "/home", "/boot/efi", "/srv", "/data/many", "/data/meta",
                   "/data/tree/a/b/c", "/data/tree/x", "/data/empty"):
        g.mkdir_p(folder)
    g.write("/etc/fstab", FSTAB)
    g.write("/etc/os-release", OS_RELEASE)
    g.write("/etc/debian_version", "13.2\n")
    g.write("/etc/hostname", "flr-test\n")
    g.mount("/dev/vgflr/home", "/home")
    g.mount("/dev/sda1", "/boot/efi")
    g.mount("/dev/sdb", "/srv")

    tar_path = f"{out}/many.tar"
    with open(tar_path, "wb") as handle:
        handle.write(many_files_tar())
    g.tar_in(tar_path, "/data/many")
    os.unlink(tar_path)
    for index in range(MANY):
        sums[f"data/many/f{index:04d}.txt"] = hashlib.sha256(f"file {index}\n".encode()).hexdigest()

    write(g, "/data/tree/a/b/c/deep-notes.txt", b"deep notes\n", sums, "data/tree/a/b/c/deep-notes.txt")
    g.write("/data/tree/a/removed.txt", b"removed by the incremental\n")
    write(g, "/data/tree/x/Notes.TXT", b"NOTES\n", sums, "data/tree/x/Notes.TXT")
    write(g, "/data/meta/owned.txt", b"owned by 1000\n", sums, "data/meta/owned.txt")
    g.chown(1000, 1001, "/data/meta/owned.txt")
    g.chmod(0o640, "/data/meta/owned.txt")
    g.setxattr("user.flr", "hello", 5, "/data/meta/owned.txt")
    g.acl_set_file("/data/meta/owned.txt", "access", "u::rw-,u:1002:r--,g::r--,m::r--,o::---")
    g.ln("/data/meta/owned.txt", "/data/meta/hard.txt")
    sums["data/meta/hard.txt"] = sums["data/meta/owned.txt"]
    g.ln_s("owned.txt", "/data/meta/link")
    g.ln_s("/data/tree", "/data/meta/abs-link")
    write(g, "/data/naïve résumé.txt", "naïve résumé\n".encode(), sums, "data/naïve résumé.txt")
    write(g, "/data/big.bin", data("big", 48 << 20), sums, "data/big.bin")
    g.mkdir_p("/home/user")
    write(g, "/home/user/doc.txt", b"version 1\n", sums, "home/user/doc.txt")
    write(g, "/home/user/.bashrc", b"alias ll='ls -l'\n", sums, "home/user/.bashrc")
    g.mkdir_p("/boot/efi/EFI/debian")
    write(g, "/boot/efi/EFI/debian/grubx64.efi", data("grub", 4096), sums, "boot/efi/EFI/debian/grubx64.efi")
    g.mkdir_p("/srv/www")
    write(g, "/srv/www/index.html", b"<html>flr</html>\n", sums, "srv/www/index.html")
    g.umount_all()
    g.shutdown()
    g.close()


def run(command: list[str], stdin: bytes | None = None) -> None:
    done = subprocess.run(command, input=stdin, capture_output=True)
    if done.returncode:
        sys.exit(f"{' '.join(command)} failed: {done.stdout.decode()} {done.stderr.decode()}")


def backup(out: str, tool: str, sums: dict) -> None:
    repo = f"{out}/repo/job"
    os.makedirs(repo, mode=0o750)
    disk1, sock = f"{out}/disk1.qcow2", f"{out}/disk1.sock"
    run(["qemu-img", "bitmap", "--add", "--granularity", "64k", disk1, "b0"])
    daemon = subprocess.Popen([
        "qemu-storage-daemon",
        "--blockdev", f"driver=file,node-name=file,filename={disk1}",
        "--blockdev", "driver=qcow2,node-name=disk,file=file",
        "--nbd-server", f"addr.type=unix,addr.path={sock}",
        "--export", "type=nbd,id=export,node-name=disk,name=drive-scsi0,writable=on,bitmaps.0=b0",
    ])
    try:
        deadline = time.monotonic() + 30
        while not os.path.exists(sock):
            if daemon.poll() is not None or time.monotonic() > deadline:
                sys.exit("qemu-storage-daemon did not start")
            time.sleep(0.05)
        nbd = ["--folder", repo, "--nbd", sock, "--export", "drive-scsi0"]
        run([tool, "backup", "--json", "--name", "s1/disk1", *nbd])
        run([tool, "backup", "--json", "--name", "s1/disk2", "--folder", repo, "--source", f"{out}/disk2.raw",
             "--stdin-keys"], stdin=f"key={KEY}\n\n".encode())

        # The changes of the incremental, written through the export so that its bitmap records them.
        g = guestfs.GuestFS(python_return_dict=True)
        g.add_drive_opts("drive-scsi0", format="raw", protocol="nbd", server=[f"unix:{sock}"])
        g.launch()
        g.mount("/dev/vgflr/root", "/")
        g.mount("/dev/vgflr/home", "/home")
        g.write("/etc/hostname", "flr-test-inc\n")
        sums["etc/hostname"] = hashlib.sha256(b"flr-test-inc\n").hexdigest()
        write(g, "/data/added.txt", b"added by the incremental\n", sums, "data/added.txt")
        g.rm("/data/tree/a/removed.txt")
        write(g, "/home/user/doc.txt", b"version 2\n", sums, "home/user/doc.txt")
        g.umount_all()
        g.shutdown()
        g.close()
        run([tool, "backup", "--json", "--name", "s2/disk1", "--type", "incremental", "--change-id", "b0", *nbd])
    finally:
        daemon.terminate()
        daemon.wait(30)
    subprocess.run(["sh", "-c", f"find {out}/repo -type d -exec chmod 750 {{}} +"], check=True)


def main() -> None:
    if len(sys.argv) != 3:
        sys.exit(__doc__)
    out, tool = os.path.abspath(sys.argv[1]), sys.argv[2]
    os.makedirs(out, exist_ok=True)
    sums: dict[str, str] = {}
    build(out, sums)
    backup(out, tool, sums)
    for image in ("disk1.qcow2", "disk2.raw"):
        os.unlink(f"{out}/{image}")
    expected = {
        "key": KEY,
        "folder": f"{out}/repo/job",
        "disks": {"disk1": "s1/disk1,s2/disk1", "disk2": "s1/disk2"},
        "files": sums,
    }
    with open(f"{out}/expected.json", "w", encoding="utf-8") as handle:
        json.dump(expected, handle, ensure_ascii=False, indent=1)


if __name__ == "__main__":
    main()
