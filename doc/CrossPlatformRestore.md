# Restore to another platform

A restore point of a vSphere, Hyper-V or Proxmox VE VM can be restored as a new VM on one of the other two platforms.
The new VM gets hardware of its platform, and its guest is changed so that it starts and has its network there.

**What works in this version.** The server checks such a restore and reports what it would do. It does not run one on
vSphere, Hyper-V or Proxmox VE yet: each of them answers with the refusal `target_not_ready`. Nothing is written.

## What is restored

- Always a new VM. In-place restores and replication stay on their platform.
- The firmware stays as it was, BIOS or EFI, since the guest's boot loader needs it.
- CPU, memory, disks and network adapters, in the order of the source VM. Disks of the firmware and the TPM of a
  Proxmox VE VM are not copied: the target makes new ones.
- The report names what the new VM does not get, such as the CD in its drive.

## Choices

| Choice | `abr restore start` | `conversion` in the API | Without it |
|---|---|---|---|
| Change the guest, or write the disks as they are | `--convert [adapt\|disk-only]` | `mode`: `adapt`, `disk_only` | `adapt` |
| The guest's network: its static addresses, or DHCP | `--guest-network keep\|dhcp` | `network`: `keep`, `dhcp` | the server's setting |
| MAC addresses: new, or the recorded ones | `--new-mac`, `--preserve-mac` | `preserve_mac_addresses`, beside `conversion` | the server's setting |
| Leave the tools of the source platform in the guest | `--keep-old-tools` | `remove_tools: false` | they are removed |
| Do not install the tools or agent of the target | `--no-new-tools` | `install_tools: false` | they are installed |
| Wait until the guest has started | `--wait-first-boot`, with `--power-on` | `wait_for_first_boot: true` | the session ends before |
| Model of the disk controller | `--disk-controller` | `disk_controller` | the first one below |
| Model of the network adapters | `--adapter-model` | `adapter_model` | the first one below |
| The VLAN of one adapter, 1 to 4094 or `none` | `--nic-vlan "<adapter>=<VLAN>"` | `adapter_vlans: ["<adapter>=<VLAN>"]` | the recorded one |

`disk-only` changes nothing in the guest and takes none of the choices for it. Use it for a guest that cannot be
changed, and make it start by hand.

| Target | Disk controllers | Network adapters |
|---|---|---|
| vSphere | `pvscsi` for Linux, otherwise `lsi-sas`; `nvme` | `vmxnet3`, `e1000e` |
| Hyper-V | `scsi`; a BIOS guest starts from an IDE disk | `synthetic`; `legacy` for BIOS guests |
| Proxmox VE | `virtio-scsi`, `sata` | `virtio`, `e1000e` |

Two settings in `/etc/altastor-backup/server.conf` decide where the user does not:

| Setting | Shipped as | Values |
|---|---|---|
| `ALTASTOR_CROSS_RESTORE_NETWORK` | `keep` | `keep`, `dhcp` |
| `ALTASTOR_CROSS_RESTORE_MAC_ADDRESSES` | `new` | `new`, `keep`; new ones where the target cannot keep them |

Networks and datastores are chosen as for any restore, with `--network-map`, `--nic-network`, `--datastore-map` and
`--disk-datastore`. A network of the source platform is none of the target: every source network needs a mapping, and
the request is refused with the names of those without one.

## The report

The report comes before the restore and has three lists. Each item has a `code` for programs and a `text`.

- **Refusals** stop the restore before anything is written: a disk larger than the target takes, sectors of 4096 bytes
  on vSphere and Proxmox VE, more disks or adapters than the target takes, a kept MAC address the target does not
  take, a boot disk that is not in the restore point, a shielded VM. Where only the change of the guest is ruled out,
  the report says that the disks can be restored alone.
- **Warnings** have to be confirmed: static or MAC addresses that conflict while the source VM runs on the same
  network, the activation of Windows, a new and empty TPM, a VLAN that is not recorded or belongs to a port group.
- **Not carried over** is what the source VM has and the new one does not get. It has to be confirmed too.

## The guest on the disks

Before a restore that changes the guest, the server reads the guest from the disks of the restore point. Nothing is
written. `guest.inspected` is then `true`, and `guest` has the system, its version and its architecture.

The server does this only when nothing else rules the restore out, and not for `disk-only`. It keeps what it found until
it restarts, so the next report on the same restore point comes at once. The first one took 5 to 7 seconds for each of
eleven test guests.

These guests can be changed, all of them for x86-64:

| Windows | Linux |
|---|---|
| Windows Server 2019, 2022 and 2025; Windows 11 | RHEL, Rocky Linux and AlmaLinux 8, 9 and 10; Debian 12 and 13; Ubuntu 22.04, 24.04 and 26.04 |

What the disks can add to the report:

| Code | | Meaning |
|---|---|---|
| `guest_version`, `guest_architecture` | refusal | Another system, version or architecture than those above |
| `guest_not_found`, `several_guests` | refusal | No system on the disks, or more than one |
| `guest_encrypted` | refusal | BitLocker or LUKS on the system volume |
| `guest_hibernated` | refusal | Hibernated, or a Windows shut down with Fast Startup: start the source VM, shut it down fully (`shutdown /s /f /t 0`) and back it up again |
| `volume_damaged` | refusal | The NTFS of the system volume is damaged: run `chkdsk /f` in the source VM and back it up again |
| `kernel_not_found`, `kernel_driver_missing` | refusal | No kernel of the Linux can start on the target |
| `guest_not_inspected` | refusal | The disks could not be read; the text says why |
| `driver_missing` | refusal | Windows has no driver for the chosen disk controller: choose another one. Windows Server 2019 has none for `pvscsi` |
| `drivers_missing`, `agent_missing` | refusal | The server lacks what Windows needs, see [below](#what-the-server-needs-for-windows) |
| `drivers_untested` | warning | The drivers come from another version of the ISO than the one ABR was tested with |
| `network_driver_missing` | warning | Windows has no driver for the chosen adapter, and no tools are installed that bring it |
| `kernel_cannot_start`, `kernel_without_network` | warning | Some of its kernels lack the driver of the new disk controller or adapter |
| `volume_encrypted` | warning | An encrypted volume of data, which the guest may ask the key for |

The disks of a guest with such a refusal can still be restored alone.

Reading the disks is a session of type `guest_inspection` in `abr session list`. Retention leaves the backup chain alone
while it runs, and `abr session stop` ends it. Two run at a time, and others wait. The worker needs what
[file-level restore](./FileLevelRestore.md) needs: nbdkit with its plugin, `python3-guestfs`, and KVM, without which it
works several times slower.

### What changes in a Windows guest

Most of it is done on the disks, before the VM is started for the first time:

| | |
|---|---|
| Registry and volume | Completed from their logs when the backup was taken of a running VM without quiescing. Windows then checks the system volume at its first start, which takes minutes, and restarts |
| Driver of the disk controller | Set to start with Windows. For Proxmox VE the VirtIO driver is added |
| Other disks | They come online, also on a server whose SAN policy keeps new disks offline. The policy is set back later |
| EFI partition | Gets the boot loader in the place where a new firmware looks for it |
| Tools of the source platform | Their services and drivers are turned off and their filters taken out of the device classes. A driver of Windows with the same name stays |
| Network settings | Read, for the first start |

The rest needs a running Windows. The service `AltaStorFirstBoot` does it at the first start, in this order:

| | |
|---|---|
| Drivers | Adds the driver packages of the new platform the regular way, for Proxmox VE |
| Old devices | Removes the devices of the source platform that the new VM does not have, with the names and addresses they hold |
| Network | With `keep`, gives each new adapter the name and the settings of its connection. It finds the adapter by its MAC address |
| Old tools | Runs their uninstallers. Where one refuses to run on the new platform, it removes the services, folders and registry keys of the tools one by one. The driver packages of the source platform go as well, unless a device of the new VM uses one |
| New tools | Runs the installer from the payload folder, or for vSphere from the CD that the host offers |
| SAN policy | Sets the one that Windows had |

A step that Windows refuses is tried three times, and then the next one runs. When a step needs it, which the removal
and the installation of tools do, the service restarts Windows once, after the last step. Then it removes itself and
the files it brought.

`C:\ProgramData\AltaStor\FirstBoot`, which only administrators can open, keeps `firstboot.log` and `report.json`.
The report says for each step whether it is `done` or `failed`, what it did, and why it failed. After a failed step the
installers stay in that folder too, and `abr-firstboot run` there, as an administrator, tries the failed steps again
once their cause is gone. `C:\ProgramData\AltaStor\conversion.json` lists what was changed on the disks.

With `keep`, each connection keeps its name, IPv4 and IPv6 addresses, gateways, DNS servers and suffix, routes, metric
and MTU. WINS servers are not carried over. The adapters of the new VM are told apart by the MAC address in the name of
the old device, by the addresses and names in the restore point, and at last by their order, which a warning names:

| Code in the session | Meaning |
|---|---|
| `connections_by_order` | The restore point does not tell which adapter these connections had: check them |
| `connections_lost` | The new VM has no adapter for these connections |
| `virtual_connections` | Connections of a team or a virtual switch in Windows: set them up again |

### What the server needs for Windows

| For | File | Place |
|---|---|---|
| Proxmox VE | `virtio-win-0.1.302.iso`, with the drivers and the guest tools | The payload folder. Another version works with a warning |
| vSphere | VMware Tools: from the CD that the host offers, or `VMware-tools-<version>-x64.exe` | The payload folder, for the file |
| All three | `abr-firstboot.exe`, the service of the first start | Comes with the server |

| Setting | Shipped as | |
|---|---|---|
| `ALTASTOR_CONVERT_PAYLOAD_DIR` | `/var/lib/altastor-backup/payloads` | The payload folder |
| `ALTASTOR_FIRST_BOOT_AGENT` | empty | Another `abr-firstboot.exe` than the one of the server |
| `ALTASTOR_CONVERT_DIR` | `/var/lib/altastor-backup/convert` | Folders of the workers, and the change of each guest until its new VM has it |
| `ALTASTOR_CONVERT_MEMORY_MIB` | `1024` | Memory of the small virtual machine that opens the disks |

## VLANs

On Hyper-V and Proxmox VE an adapter has its VLAN, on vSphere its port group has it. So:

- Between Hyper-V and Proxmox VE an adapter keeps its access VLAN. Trunk and private VLANs are not carried over.
- A restore point of a vSphere VM does not hold the VLAN of the port group. Without `--nic-vlan` the adapter has none,
  and the report says so for each of them (`vlan_not_recorded`). `--nic-vlan "Network adapter 1=none"` confirms that
  this is right. On Proxmox VE the bridge has to be VLAN-aware for a VLAN.
- On vSphere as the target, map the adapter to a port group with the VLAN. A VLAN for the adapter is refused.

An adapter is named by the ID or label that `abr restore context` lists. Adapters of a Hyper-V VM often have the same
name: use the ID.

## With the CLI

```
abr restore context --restore-point <id> --target-inventory pve-lab

abr restore start --restore-point <id> --convert --new-name web-01 --target-inventory pve-lab \
    --target-host pve-1 --datastore local-lvm --network-map "VM Network=vmbr0" --dry-run
```

`restore context` lists the hosts, datastores and networks of the target inventory and the models it offers. Without
`--target-inventory` it names the inventories of other platforms. `--dry-run` shows the report and ends, with exit code
0 when the restore is possible. Without it the command shows the report and asks before it starts a restore with
warnings; `--yes` accepts them without asking, which a script needs. Each of them waits until the guest has been read.

## With the API

| Request | Answer |
|---|---|
| `GET /api/v1/restore/context?restore_point_id=…&target_inventory_id=…` | The targets of that inventory, and in `conversion` the choices and what rules the restore out already |
| `POST /api/v1/restore/preflight` | The report. Takes the body of a start and starts nothing |
| `POST /api/v1/restore/start` with `conversion` | The session |

A start answers `409 conversion_refused` when the report has refusals, and `409 conversion_not_confirmed` when it has
warnings or something is not carried over and `conversion.accept_warnings` is not `true`. Both hold the report in
`error.details.report`. Choices that contradict each other answer `422 invalid_conversion`.

Reading the guest can take longer than a request should. Both requests wait 20 seconds for it, then answer with the
refusal `guest_inspection_running` and `guest.inspection.state` `running`. Send the request again until the state is
`done` or `failed`. `guest.inspection.session_id` is the session.

The session has the choices in `conversion`, with what was accepted and its `stages`: `restore`, `adapt` and
`first_boot`, each `pending`, `running`, `done`, `failed` or `stopped`.

## Rights and audit

The report and the restore need `restore.cross_platform`, and the restore `restore.start` as well. The Administrator,
Backup Administrator and Restore Operator have both. A custom role made before this version has to be given the new
right. The audit log records each report and each start, a start with its platforms and choices.
