#!/usr/bin/python3
"""Builds the Linux layout test disks of the FLR spike with libguestfs, then backs them up as .abr chains.

Four raw disks: disk1 GPT with an ext3 partition and an LVM volume group (ext4 root with os-release and fstab, btrfs
with subvolumes @home and @data); disk2 and disk3 an md RAID1 with ext4; disk4 a whole-disk xfs. Every file system gets known files. A second
copy of the disks is taken while ext4 and xfs are still mounted and written to, so its journals need replay.
"""

import argparse
import hashlib
import os
import shutil
import subprocess

import guestfs

SPIKE = os.environ.get("FLR_SPIKE_DIR", os.path.abspath("flr-spike"))

OUT = f"{SPIKE}/layouts"
TOOL = os.environ.get("ABR_NBD_TOOL", "abr-nbd-tool")
REPO = f"{SPIKE}/repo"
DISKS = {"disk1": 2048, "disk2": 1024, "disk3": 1024, "disk4": 512}

FSTAB = """# FLR spike layout test
LABEL=flrroot / ext4 defaults 0 1
LABEL=flrboot /boot ext3 defaults 0 2
LABEL=flrxfs /srv xfs defaults 0 2
LABEL=flrbtrfs /home btrfs subvol=@home 0 0
LABEL=flrbtrfs /data btrfs subvol=@data 0 0
LABEL=flrmd /data-md ext4 defaults 0 2
"""
OS_RELEASE = 'PRETTY_NAME="Debian GNU/Linux 13 (trixie)"\nNAME="Debian GNU/Linux"\nVERSION_ID="13"\nID=debian\n'


def content(name, size):
    """Deterministic file content, so a download can be checked without the image."""
    seed = hashlib.sha256(name.encode()).digest()
    out = bytearray()
    while len(out) < size:
        seed = hashlib.sha256(seed).digest()
        out += seed
    return bytes(out[:size])


def write_files(g, root, prefix, sums, count=200):
    g.mkdir_p(f"{root}/flr/{prefix}")
    for i in range(count):
        name = f"{root}/flr/{prefix}/f{i:04d}.bin"
        data = content(f"{prefix}/{i}", 1000 + 37 * i)
        g.write(name, data)
        sums[f"{prefix}/f{i:04d}.bin"] = hashlib.sha256(data).hexdigest()
    big = content(f"{prefix}/big", 32 << 20)
    g.write(f"{root}/flr/{prefix}/big-32m.bin", big)
    sums[f"{prefix}/big-32m.bin"] = hashlib.sha256(big).hexdigest()


def build():
    shutil.rmtree(OUT, ignore_errors=True)
    os.makedirs(OUT)
    g = guestfs.GuestFS(python_return_dict=True)
    for name, mib in DISKS.items():
        path = f"{OUT}/{name}.raw"
        with open(path, "wb") as f:
            f.truncate(mib << 20)
        if name == "disk4":
            # The appliance has no mkfs.xfs without libguestfs-xfs; the host's makes a whole-disk xfs.
            subprocess.run(["/sbin/mkfs.xfs", "-q", "-L", "flrxfs", path], check=True)
        g.add_drive_opts(path, format="raw")
    g.launch()

    g.part_init("/dev/sda", "gpt")
    g.part_add("/dev/sda", "p", 2048, 2048 + (512 << 11) - 1)
    g.part_add("/dev/sda", "p", 2048 + (512 << 11), -2048)
    g.mkfs("ext3", "/dev/sda1", label="flrboot")
    g.pvcreate("/dev/sda2")
    g.vgcreate("vgflr", ["/dev/sda2"])
    g.lvcreate("root", "vgflr", 700)
    g.lvcreate_free("btr", "vgflr", 100)
    g.mkfs("ext4", "/dev/vgflr/root", label="flrroot")
    g.mkfs_btrfs(["/dev/vgflr/btr"], label="flrbtrfs")
    g.md_create("md0", ["/dev/sdb", "/dev/sdc"], level="raid1", nrdevices=2)
    g.mkfs("ext4", "/dev/md/md0", label="flrmd")

    sums = {}
    g.mount("/dev/vgflr/root", "/")
    for d in ("/etc", "/bin", "/usr/bin", "/boot", "/srv", "/home", "/data", "/data-md", "/tmp/btr"):
        g.mkdir_p(d)
    g.write("/etc/fstab", FSTAB)
    g.write("/etc/os-release", OS_RELEASE)
    g.write("/etc/debian_version", "13.2\n")
    g.write("/etc/hostname", "flr-layouts\n")
    write_files(g, "", "root", sums)
    g.mount("/dev/sda1", "/boot")
    write_files(g, "/boot", "ext3", sums)
    g.mount("/dev/sdd", "/srv")
    write_files(g, "/srv", "xfs", sums)
    g.mount("/dev/vgflr/btr", "/tmp/btr")
    g.btrfs_subvolume_create("/tmp/btr/@home")
    g.btrfs_subvolume_create("/tmp/btr/@data")
    write_files(g, "/tmp/btr/@home", "btrfs-home", sums)
    write_files(g, "/tmp/btr/@data", "btrfs-data", sums)
    g.btrfs_subvolume_snapshot("/tmp/btr/@data", "/tmp/btr/@data-snap")
    g.mount("/dev/md/md0", "/data-md")
    write_files(g, "/data-md", "md", sums)
    g.umount_all()
    g.sync()

    # Clean copy: every file system unmounted.
    for name in DISKS:
        subprocess.run(["cp", "--sparse=always", f"{OUT}/{name}.raw", f"{OUT}/{name}-clean.raw"], check=True)

    # Dirty copy: ext4 and xfs mounted and written, the journals committed but not checkpointed.
    g.mount("/dev/vgflr/root", "/")
    g.mount("/dev/sdd", "/srv")
    write_files(g, "", "root-dirty", sums, count=50)
    write_files(g, "/srv", "xfs-dirty", sums, count=50)
    g.sync()
    for name in DISKS:
        subprocess.run(["cp", "--sparse=always", f"{OUT}/{name}.raw", f"{OUT}/{name}-dirty.raw"], check=True)
    g.close()

    with open(f"{OUT}/sha256.txt", "w") as f:
        for k, v in sorted(sums.items()):
            f.write(f"{v}  {k}\n")
    print("files", len(sums))


def backup():
    os.makedirs(f"{REPO}/layouts", mode=0o750, exist_ok=True)
    for state in ("clean", "dirty"):
        for name in DISKS:
            subprocess.run([TOOL, "backup", "-n", f"{state}/{name}", "-s", f"{OUT}/{name}-{state}.raw", "-F", REPO,
                            "-p", "layouts", "--create-folder"], check=True, stdout=subprocess.DEVNULL)
    subprocess.run(["sh", "-c", f"find {REPO} -type d -exec chmod 750 {{}} +; du -sh {REPO}/layouts"], check=True)


if __name__ == "__main__":
    argparse.ArgumentParser(description=__doc__ + f"\nImages go to $FLR_SPIKE_DIR/layouts, now {OUT}, and chains to "
                            f"{REPO}.", formatter_class=argparse.RawDescriptionHelpFormatter).parse_args()
    build()
    backup()
