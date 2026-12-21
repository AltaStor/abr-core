# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)
#
# The test image: a Debian cloud image changed on the machine that runs the tests, without booting it, and kept as a
# VHDX beside the test VMs. The guest reports its addresses to the host and freezes its file systems for a backup
# through the Hyper-V daemons, takes DHCP on any adapter by its MAC address, and lets root in with the tests' SSH key.

import hashlib
import os
import subprocess

import requests

from lab import LabError

NETWORK = """[Match]
Name=en* eth*

[Network]
DHCP=ipv4

[DHCPv4]
ClientIdentifier=mac
"""
UNITS = "hv-kvp-daemon hv-vss-daemon systemd-networkd ssh"


def image_path(lab):
    return f"{lab.root}\\image\\{lab.config['image']['file']}"


def prepare_image(lab, force=False):
    """Makes the test image and copies it to the test folder on the hosts, unless it is there."""
    host = lab.host()
    target = image_path(lab)
    if host.ps("Test-Path -LiteralPath $a.target", target=target)[0] and not force:
        lab.log(f"test image ready: {target}; --force makes it again")
        return
    image = build(lab)
    lab.log(f"copying {os.path.getsize(image) >> 20} MiB to {target} on {host.name}")
    host.ps("$null = New-Item -ItemType Directory -Force -Path (Split-Path $a.target)", target=target)
    host.put(image, target + ".part")
    made = host.ps(
        'Move-Item -Force -LiteralPath "$($a.target).part" $a.target; (Get-VHD $a.target).Size', target=target
    )
    lab.log(f"test image ready: {target}, {made[0] >> 30} GiB")


def build(lab):
    """Downloads the cloud image, checks it, installs what the tests need and converts it; returns the VHDX's path."""
    config = lab.config["image"]
    work = config["work"]
    os.makedirs(work, exist_ok=True)
    key = lab.config["ssh_key"]
    if not os.path.exists(key):
        run("ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "abr-e2e", "-f", key)
    source = os.path.join(work, os.path.basename(config["url"]))
    sums = requests.get(config["checksums"], timeout=60)
    sums.raise_for_status()
    expected = next(
        (line.split()[0] for line in sums.text.splitlines() if line.split()[1:] == [os.path.basename(source)]), None
    )
    if not expected:
        raise LabError(f"{config['checksums']} names no {os.path.basename(source)}")
    if not os.path.exists(source) or sha512(source) != expected:
        lab.log(f"downloading {config['url']}")
        with requests.get(config["url"], stream=True, timeout=60) as answer, open(source, "wb") as handle:
            answer.raise_for_status()
            for chunk in answer.iter_content(1 << 20):
                handle.write(chunk)
        if sha512(source) != expected:
            raise LabError(f"{source} does not have the checksum its publisher names")
    network = os.path.join(work, "10-abr-e2e.network")
    with open(network, "w", encoding="utf-8") as handle:
        handle.write(NETWORK)
    disk, image = os.path.join(work, "work.qcow2"), os.path.join(work, config["file"])
    run("qemu-img", "create", "-q", "-f", "qcow2", "-F", "qcow2", "-b", source, disk)
    lab.log("installing the Hyper-V daemons and the SSH key into the test image")
    run(
        "virt-customize",
        "-a",
        disk,
        "--no-logfile",
        "--install",
        "hyperv-daemons,openssh-server",
        "--ssh-inject",
        f"root:file:{key}.pub",
        "--copy-in",
        f"{network}:/etc/systemd/network",
        "--run-command",
        "rm -f /etc/netplan/*.yaml; touch /etc/cloud/cloud-init.disabled; ssh-keygen -A",
        "--run-command",
        f"systemctl enable {UNITS} && systemctl is-enabled {UNITS}",
        "--run-command",
        "apt-get clean",
        "--run-command",
        "fstrim -a",
        "--truncate",
        "/etc/machine-id",
        env={"LIBGUESTFS_BACKEND": "direct"},
    )
    run("qemu-img", "convert", "-O", "vhdx", "-o", "subformat=dynamic", disk, image)
    os.remove(disk)
    return image


def run(*command, env=None):
    proc = subprocess.run(command, capture_output=True, text=True, env=dict(os.environ, **(env or {})), timeout=1800)
    if proc.returncode != 0:
        raise LabError(f"{command[0]} failed ({proc.returncode}): {(proc.stderr or proc.stdout).strip()[-800:]}")


def sha512(path):
    with open(path, "rb") as handle:
        return hashlib.file_digest(handle, "sha512").hexdigest()
