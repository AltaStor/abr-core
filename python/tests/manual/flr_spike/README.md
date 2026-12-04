# FLR spike tools (F0)

Tools of F0, the spike of the file-level restore plan. They serve restore points with `nbdkit-abr-plugin`, read them
with libguestfs as the FLR worker will, and measure what the plan's decisions rest on. They are manual tools, not tests
that run in CI, and they give the numbers to compare before and after the chain reader's cache and the FLR worker.

## Setup

- Debian 13 with `libguestfs-tools`, `python3-guestfs` and `nbdkit`; the user in the `kvm` group (or `sg kvm -c ...`).
- `nbdkit-abr-plugin.so` and `abr-nbd-tool` from abr-disk-tools: set `PLUGIN` and `ABR_NBD_TOOL` to their paths.
- `FLR_SPIKE_DIR`: the work folder for the layout images and their chains (default `./flr-spike`). Set `TMPDIR` and
  `LIBGUESTFS_CACHEDIR` to folders with room, so that overlays and the appliance cache stay off the root file system.
- The scripts run with the system `python3`, which has the `guestfs` module; S3 credentials come from an AWS profile.

The plugin reads a repository folder only when its mode is 750 or stricter: copy chains from a share to a local folder.

## Tools

| Script | What it does |
| --- | --- |
| `probe.py` | One nbdkit per disk, libguestfs over NBD, inspection, mounts, listings, a walk, find and a tar stream, with timings, memory, overlay size and the plugin's read and decode counters |
| `chunk_cache_sim.py LOG INDEX...` | Replays the reads of an nbdkit `-v` log against the chain's `.abri` files and counts decodes per cache size |
| `build_layouts.py` | Builds test disks (ext3, ext4 on LVM, btrfs subvolumes, md RAID1, whole-disk xfs) clean and with dirty journals, and backs them up as chains |
| `verify_layouts.py clean\|dirty [--disks ...]` | Opens a layout point and checks every file's SHA-256; leave out a disk to see a degraded array |
| `verify_windows.py ... [--tcg] [--quick] [--no-find]` | Opens a Windows point: drive letters, other volumes, large listings, a walk of C:\Windows, NTFS details and the hash lists written by the guest |
| `make_unattend.py` | Builds an answer-file ISO for a Windows Server test VM whose first logon fills a data disk F: with known files and their SHA-256 list |

A disk's chain is given as `--disk full,inc1,...`, each part a backup's folder and disk name under `--folder` and
`--path`; with `--mode s3` the folder is the bucket.

```console
$ sg kvm -c "python3 -I probe.py --folder $REPO --path $JOB --disk $FULL/scsi0,$INC/scsi0 --memsize 512 \
    --walk /usr --tar /usr/share --json out.json"
$ python3 -I chunk_cache_sim.py $TMPDIR/probe-*/nbdkit0.log $REPO/$JOB/$FULL/scsi0.abri $REPO/$JOB/$INC/scsi0.abri \
    --sizes 64,256
$ sg kvm -c "python3 -I verify_windows.py --mode s3 --folder $BUCKET --endpoint $S3 --path $JOB \
    --disk $FULL/01-system.vhdx --disk $FULL/02-data.vhdx --tcg"
```

Timings depend on the host and the repository's link: compare variants on the same path (KVM or TCG, cache or not,
plugin or raw image) rather than against absolute targets.
