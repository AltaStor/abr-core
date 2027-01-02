# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import argparse
import re
import sys
import time
from typing import Any

from ..compact_help_formatter import CompactHelpFormatter
from ..errors import CliStructuredError
from ..exit_codes import INVALID_STATE, INVALID_USAGE
from ..models.conversion_report import report_lines
from ..models.views import human_size
from ..parsing.secret_arguments import ENCRYPTION_KEY_ENV_VAR, add_secret_argument
from ..progress_watch import session_watch_succeeded, watch_session
from .base import CommandDependencies
from .restore_file_commands import RestoreFileCommands

REPORT_POLL_SECONDS = 2


class RestoreCommands:
    def register(self, registry) -> None:
        group = registry.add_parser("restore", help="Restore operations", description="Restore commands", formatter_class=CompactHelpFormatter)
        commands = group.add_subparsers(dest="restore_command", required=True)

        list_parser = commands.add_parser(
            "list",
            help="List restore points.",
            description=(
                "List restore points available for VM restore.\n\n"
                "Examples:\n"
                "  abr restore list\n"
                '  abr restore list --vm "sql-01" --inventory "vCenter-Prod"'
            ),
            formatter_class=CompactHelpFormatter,
        )
        list_parser.add_argument("--vm", help="Filter by VM name or ID")
        list_parser.add_argument("--backup", help="Filter by backup chain ID")
        list_parser.add_argument("--inventory", help="Filter by inventory name or ID")
        list_parser.add_argument("--job", help="Filter by the job that wrote the restore points, a backup or a backup copy job, by name or ID")
        list_parser.set_defaults(handler=self.list)

        point = commands.add_parser("point", help="Restore point operations.", description="Restore point commands.", formatter_class=CompactHelpFormatter)
        point_commands = point.add_subparsers(dest="restore_point_command", required=True)
        point_list = point_commands.add_parser(
            "list",
            help="List restore points for a VM.",
            description=(
                "List restore points for a VM by unique VM ID.\n\n"
                "Examples:\n"
                "  abr restore point list --vm-id <vm-id>"
            ),
            formatter_class=CompactHelpFormatter,
        )
        point_list.add_argument("--vm-id", required=True, help="Unique VM ID")
        point_list.set_defaults(handler=self.point_list)

        context = commands.add_parser(
            "context",
            help="Show what a restore point can be mapped to.",
            description=(
                "List the disks, adapters, source datastores and networks a restore point carries, with\n"
                "the target each one falls back to. These are the names --disk-datastore, --nic-network,\n"
                "--datastore-map and --network-map take.\n\n"
                "Examples:\n"
                "  abr restore context --restore-point <point-id>\n"
                "  abr restore context --restore-point <point-id> --output json\n"
                '  abr restore context --restore-point <point-id> --target-inventory "pve-cluster"'
            ),
            formatter_class=CompactHelpFormatter,
        )
        context.add_argument("--restore-point", dest="restore_point", required=True, help="Restore point ID")
        context.add_argument(
            "--target-inventory",
            help=(
                "Only the targets of this inventory, by name. One of another platform shows where the VM can go with "
                "restore start --convert, and which disk controllers and adapter models it can have there"
            ),
        )
        context.add_argument("--target-inventory-id", help="The same by inventory ID")
        context.set_defaults(handler=self.context)

        start = commands.add_parser(
            "start",
            help="Start restore.",
            description=(
                "Start a full VM restore from a restore point.\n\n"
                "A restore point goes back to the platform it came from, or with --convert to another one.\n"
                "For Hyper-V, --datastore and\n"
                "--datastore-map name a volume or Cluster Shared Volume of the target host (D:,\n"
                "C:\\ClusterStorage\\Volume1) and --network-map maps the source adapters' virtual switches\n"
                "to switches on the target host; the VM's files go under <volume>\\Hyper-V\\<new name>, its\n"
                "configuration on the --datastore volume even when --disk-datastore moves a disk elsewhere.\n"
                "An in-place restore keeps the VM and replaces its disks; a Hyper-V VM with checkpoints is\n"
                "refused, a VMware VM keeps its snapshots.\n\n"
                "For Proxmox VE, --target-host names a node, --datastore and --datastore-map name storages\n"
                "that hold VM disks there, and --network-map maps bridges; a new VM gets the next free VMID\n"
                "and new MAC addresses. An in-place Proxmox VE restore turns the VM off and restores over\n"
                "it; PVE removes its disks before it writes the restored ones.\n\n"
                "With --convert the VM is made new on another platform and its guest is changed to run there.\n"
                "The command first shows a report: what rules the restore out, what to know before it and what\n"
                "the new VM does not get. --dry-run ends there. Otherwise it asks before it starts a restore\n"
                "with warnings, and --yes accepts them. This version checks and reports such restores, but\n"
                "cannot run them on VMware, Hyper-V or Proxmox VE yet.\n\n"
                "Examples:\n"
                '  abr restore start --restore-point <point-id> --new-name "sql-01-restored"\n'
                '  abr restore start --backup <backup-id> --vm "sql-01" --target-inventory "vCenter-Prod" '
                '--datastore "datastore1" --power-on\n'
                '  abr restore start --restore-point <point-id> --new-name "web-01-copy" --target-inventory "hv-cluster" '
                '--target-host "HV-NODE-2" --datastore "D:" --network-map "External=Isolated" --wait\n'
                "  abr restore start --restore-point <point-id> --in-place --force\n"
                '  abr restore start --restore-point <point-id> --convert --new-name "web-01" --target-inventory "pve-cluster" '
                '--target-host "pve-1" --datastore "local-lvm" --network-map "VM Network=vmbr0" --dry-run'
            ),
            formatter_class=CompactHelpFormatter,
        )
        start.add_argument("--restore-point", help="Restore point ID")
        start.add_argument("--point-id", help="Restore point ID (legacy alias)")
        start.add_argument("--backup", help="Backup chain ID to resolve the latest restore point from")
        start.add_argument("--vm", help="Source VM name or ID when resolving from --backup")
        start.add_argument("--new-name", help="Name for the restored VM")
        start.add_argument("--name", help="New VM name for out-of-place restore (legacy alias)")
        start.add_argument("--target-inventory", help="Target inventory name")
        start.add_argument("--target-inventory-id", help="Target inventory ID")
        start.add_argument("--target-host", help="Target host name or ID")
        start.add_argument("--datastore", help="Target datastore name or ID")
        start.add_argument("--target-datastore", help="Target datastore name (legacy alias)")
        start.add_argument("--network-map", action="append", default=[], help="Network mapping source=destination. Repeat as needed.")
        start.add_argument("--datastore-map", dest="datastore_map", action="append", default=[], help="Datastore mapping source=destination for disks that must not land on --datastore. Repeat as needed.")
        start.add_argument(
            "--disk-datastore",
            dest="disk_datastore",
            action="append",
            default=[],
            help=(
                'Per-disk placement disk=destination, where disk is the disk ID or label that restore context lists '
                '(for example "Hard disk 2=fast-ssd"). Wins over --datastore-map, which wins over --datastore. Repeat as needed.'
            ),
        )
        start.add_argument(
            "--nic-network",
            dest="nic_network",
            action="append",
            default=[],
            help=(
                'Per-adapter placement adapter=destination, where adapter is the adapter ID or label that restore '
                'context lists. Sends two adapters on one source network to different targets. Repeat as needed.'
            ),
        )
        start.add_argument("--repo", help="Repository that must hold the restore point, by name; a check only, never needed")
        start.add_argument("--repo-id", help="Repository that must hold the restore point, by ID; a check only, never needed")
        start.add_argument("--power-on", action="store_true", help="Power on after restore")
        addresses = start.add_mutually_exclusive_group()
        addresses.add_argument(
            "--preserve-mac",
            dest="preserve_mac",
            action="store_true",
            help=(
                "Give the restored VM's adapters the MAC addresses the restore point records (VMware and Hyper-V "
                "restore points that record them, and Proxmox VE ones with --convert). Off by default: the source VM may "
                "still be on the same network"
            ),
        )
        addresses.add_argument(
            "--new-mac",
            dest="new_mac",
            action="store_true",
            help="Give the restored VM's adapters new MAC addresses, also where the server's default for --convert keeps them",
        )
        self._add_conversion_options(start)
        start.add_argument(
            "--disk-provisioning",
            dest="disk_provisioning",
            choices=("thin", "thick", "eager-zeroed"),
            help=(
                "How the restored disks are provisioned; without it each disk is as its source was. VMware takes all "
                "three. Hyper-V makes thin disks dynamic and thick ones fixed. On Proxmox VE the storage decides"
            ),
        )
        firmware = start.add_mutually_exclusive_group()
        firmware.add_argument(
            "--preserve-firmware",
            dest="preserve_firmware",
            action="store_const",
            const=True,
            default=None,
            help="VMware: keep the source VM's firmware, BIOS or EFI; the default when the restore point records it",
        )
        firmware.add_argument(
            "--no-preserve-firmware",
            dest="preserve_firmware",
            action="store_const",
            const=False,
            help="VMware: let the target decide the firmware. Refused for a VM with EFI, which would not boot",
        )
        cluster = start.add_mutually_exclusive_group()
        cluster.add_argument(
            "--cluster-role",
            dest="cluster_role",
            action="store_const",
            const=True,
            default=None,
            help=(
                "Hyper-V, a restore as a new VM: make the restored VM highly available in the cluster of its host. "
                "Its files must be on a Cluster Shared Volume or share. The default when the source VM was highly "
                "available"
            ),
        )
        cluster.add_argument(
            "--no-cluster-role",
            dest="cluster_role",
            action="store_const",
            const=False,
            help="Hyper-V: leave the restored VM a VM of its host alone, even when the source VM was highly available",
        )
        start.add_argument(
            "--disconnect-nics",
            dest="disconnect_nics",
            action="store_true",
            help=(
                "Leave the restored VM's network adapters disconnected, for a copy beside a running source VM whose "
                "guest keeps its IP settings: a VMware adapter does not connect at power-on, a Hyper-V adapter gets "
                "no virtual switch, a Proxmox VE adapter has its link down. A restore as a new VM only, not with --in-place"
            ),
        )
        add_secret_argument(
            start,
            "--encryption-key",
            env_var=ENCRYPTION_KEY_ENV_VAR,
            help_text=(
                "Decryption key for this restore, for a restore point whose key the server does not hold or cannot "
                "read (for example when the job that held the key is gone). A key that is not the one the restore point "
                "was written with is refused before the restore starts"
            ),
        )
        start.add_argument(
            "--in-place",
            dest="in_place",
            action="store_true",
            help=(
                "Restore in place: keep the source VM and replace its disks with the restore point's, "
                "at its own host, datastore and name. Requires --force. Cannot be combined with --target-inventory/--target-host/"
                "--datastore/--new-name -- in-place restore always uses the source VM's own placement."
            ),
        )
        start.add_argument("--force", action="store_true", help="Authorize the overwrite for --in-place restore. Has no effect without --in-place.")
        start.add_argument(
            "--wait",
            action="store_true",
            help=(
                "Follow the started session's real progress on stderr until it finishes, then "
                "show its final state. Exits non-zero if the session does not complete "
                "successfully (failed, stopped, or canceled)."
            ),
        )
        start.set_defaults(handler=self.start)

        RestoreFileCommands().register(commands)

    @staticmethod
    def _add_conversion_options(start: argparse.ArgumentParser) -> None:
        group = start.add_argument_group("restore to another platform")
        group.add_argument(
            "--convert",
            nargs="?",
            const="adapt",
            choices=("adapt", "disk-only"),
            help=(
                "Restore the VM as a new one on another platform. adapt, the default, changes the guest to run there; "
                "disk-only writes the disks as they are. Needs restore.cross_platform as well"
            ),
        )
        group.add_argument(
            "--guest-network",
            choices=("keep", "dhcp"),
            help=(
                "keep sets the guest's static addresses again on the new adapters, dhcp makes it ask a DHCP server. "
                "Without it the server's default counts"
            ),
        )
        group.add_argument("--keep-old-tools", action="store_true", help="Leave the source platform's tools in the guest")
        group.add_argument("--no-new-tools", action="store_true", help="Do not install the target platform's tools or agent")
        group.add_argument(
            "--wait-first-boot",
            action="store_true",
            help="End the session only when the guest has started. Needs --power-on",
        )
        group.add_argument("--disk-controller", help="Model of the disk controller, as restore context --target-inventory lists it")
        group.add_argument("--adapter-model", help="Model of the network adapters, as restore context --target-inventory lists it")
        group.add_argument(
            "--nic-vlan",
            action="append",
            default=[],
            help=(
                "The VLAN of one adapter of the new VM, adapter=VLAN, where adapter is the adapter ID or label that restore "
                "context lists and VLAN is 1 to 4094 or none. Without it the adapter keeps the recorded VLAN, and one from "
                "VMware has none. Not for VMware as the target, whose port groups have the VLAN. Repeat as needed"
            ),
        )
        group.add_argument("--dry-run", action="store_true", help="Show the report and start nothing")
        group.add_argument("--yes", action="store_true", help="Accept the warnings of the report without asking")

    @staticmethod
    def _point_columns(items: Any = None) -> list[tuple[str, str]]:
        copied = isinstance(items, list) and any(isinstance(item, dict) and item.get("copied_at") for item in items)
        return [
            ("id", "POINT ID"),
            ("backup_id", "BACKUP ID"),
            ("vm_name", "VM NAME"),
            ("inventory_name", "INVENTORY"),
            ("repository_name", "REPOSITORY"),
            ("taken_at", "CREATED"),
            *([("copied_at", "COPIED")] if copied else []),
            ("point_type", "TYPE"),
            ("consistency", "CONSISTENCY"),
            ("status", "STATUS"),
        ]

    @staticmethod
    def _start_columns() -> list[tuple[str, str]]:
        return [
            ("restore_session_id", "SESSION ID"),
            ("status", "STATUS"),
            ("restore_point_id", "POINT ID"),
            ("source_vm_name", "SOURCE VM"),
            ("target_inventory_name", "TARGET INVENTORY"),
            ("target_host_name", "TARGET HOST"),
            ("datastore_name", "DATASTORE"),
            ("new_name", "NEW NAME"),
        ]

    @staticmethod
    def _decorate_restore_point(item: dict[str, Any]) -> dict[str, Any]:
        decorated = dict(item)
        decorated.setdefault("backup_id", item.get("chain_id"))
        decorated.setdefault("taken_at", item.get("created_at"))
        inventory = decorated.get("inventory") if isinstance(decorated.get("inventory"), dict) else {}
        repository = decorated.get("repository") if isinstance(decorated.get("repository"), dict) else {}
        decorated.setdefault("inventory_id", inventory.get("id"))
        decorated.setdefault("inventory_name", inventory.get("name"))
        decorated.setdefault("repository_id", repository.get("id"))
        decorated.setdefault("repository_name", repository.get("name"))
        return decorated

    def list(self, args: argparse.Namespace) -> int:
        deps = CommandDependencies(args)
        payload = deps.context.api_client.get("api/v1/restore/points", params=deps.restore.build_restore_list_params(args))
        items = payload.get("items") if isinstance(payload, dict) else None
        if isinstance(items, list):
            payload = {**payload, "items": [self._decorate_restore_point(item) for item in items]}
        deps.context.print_output(payload, self._point_columns(items))
        return 0

    def point_list(self, args: argparse.Namespace) -> int:
        deps = CommandDependencies(args)
        payload = deps.context.api_client.get(f"api/v1/restore/vms/{args.vm_id}/points")
        items = payload.get("items") if isinstance(payload, dict) else None
        if isinstance(items, list):
            payload = {**payload, "items": [self._decorate_restore_point(item) for item in items]}
        deps.context.print_output(payload, self._point_columns(items))
        return 0

    @staticmethod
    def _context_columns() -> list[tuple[str, str]]:
        return [
            ("kind", "KIND"),
            ("source", "SOURCE"),
            ("target", "DEFAULT TARGET"),
        ]

    @staticmethod
    def _source_datastore(path: str) -> str:
        if path.startswith("["):
            return path.partition("]")[0].lstrip("[").strip()
        local = re.match(r"^([A-Za-z]:)", path)
        if local:
            return local.group(1).upper()
        share = re.match(r"^(\\\\[^\\]+\\[^\\]+)", path)
        return share.group(1) if share else ""

    @staticmethod
    def _target_columns() -> list[tuple[str, str]]:
        return [
            ("kind", "TARGET"),
            ("name", "NAME"),
            ("status", "STATUS"),
            ("hosts", "HOSTS"),
            ("free", "FREE"),
            ("capacity", "CAPACITY"),
        ]

    @staticmethod
    def _target_rows(payload: dict[str, Any]) -> list[dict[str, Any]]:
        targets = payload.get("targets") if isinstance(payload.get("targets"), dict) else {}
        rows: list[dict[str, Any]] = []
        for host in targets.get("hosts", []):
            if isinstance(host, dict):
                rows.append({"kind": "host", "name": str(host.get("name") or host.get("id") or ""), "status": str(host.get("status") or "")})
        for network in targets.get("networks", []):
            if isinstance(network, dict):
                rows.append(
                    {
                        "kind": "network",
                        "name": str(network.get("name") or ""),
                        "hosts": ", ".join(str(item) for item in network.get("host_ids") or []),
                    }
                )
        for datastore in targets.get("datastores", []):
            if isinstance(datastore, dict):
                rows.append(
                    {
                        "kind": "datastore",
                        "name": str(datastore.get("name") or ""),
                        "hosts": ", ".join(str(item) for item in datastore.get("host_ids") or []),
                        "free": human_size(datastore.get("free_bytes")) if datastore.get("free_bytes") is not None else "",
                        "capacity": human_size(datastore.get("capacity_bytes")) if datastore.get("capacity_bytes") is not None else "",
                    }
                )
        return rows

    @staticmethod
    def _mappable_rows(payload: dict[str, Any]) -> list[dict[str, Any]]:
        source_vm = payload.get("source_vm") if isinstance(payload.get("source_vm"), dict) else {}
        targets = payload.get("targets") if isinstance(payload.get("targets"), dict) else {}
        defaults = payload.get("defaults") if isinstance(payload.get("defaults"), dict) else {}
        datastore_names = {
            str(item.get("id") or ""): str(item.get("name") or "")
            for item in targets.get("datastores", [])
            if isinstance(item, dict)
        }
        network_names = {
            str(item.get("id") or ""): str(item.get("name") or "")
            for item in targets.get("networks", [])
            if isinstance(item, dict)
        }
        rows: list[dict[str, Any]] = []
        for mapping in defaults.get("datastore_mappings", []):
            if not isinstance(mapping, dict):
                continue
            rows.append(
                {
                    "kind": "datastore",
                    "source": str(mapping.get("source_datastore") or ""),
                    "target": datastore_names.get(str(mapping.get("target_datastore_id") or ""), ""),
                }
            )
        default_datastore = datastore_names.get(str(defaults.get("target_datastore_id") or ""), "")
        datastore_targets = {
            str(mapping.get("source_datastore") or ""): datastore_names.get(str(mapping.get("target_datastore_id") or ""), "")
            for mapping in defaults.get("datastore_mappings", [])
            if isinstance(mapping, dict)
        }
        for disk in source_vm.get("disks", []):
            if not isinstance(disk, dict):
                continue
            source_datastore = RestoreCommands._source_datastore(str(disk.get("datastore_path") or ""))
            rows.append(
                {
                    "kind": "disk",
                    "source": str(disk.get("label") or disk.get("id") or ""),
                    "target": datastore_targets.get(source_datastore) or default_datastore,
                }
            )
        nics = {str(nic.get("id") or ""): nic for nic in source_vm.get("nics", []) if isinstance(nic, dict)}
        for mapping in defaults.get("network_mappings", []):
            if not isinstance(mapping, dict):
                continue
            nic = nics.get(str(mapping.get("source_nic_id") or "")) or {}
            rows.append(
                {
                    "kind": "network",
                    "source": str(nic.get("source_network") or ""),
                    "target": network_names.get(str(mapping.get("target_network_id") or ""), ""),
                }
            )
        for mapping in defaults.get("network_mappings", []):
            if not isinstance(mapping, dict):
                continue
            nic = nics.get(str(mapping.get("source_nic_id") or "")) or {}
            if not nic:
                continue
            rows.append(
                {
                    "kind": "adapter",
                    "source": str(nic.get("label") or nic.get("id") or ""),
                    "target": network_names.get(str(mapping.get("target_network_id") or ""), ""),
                }
            )
        return rows

    def context(self, args: argparse.Namespace) -> int:
        deps = CommandDependencies(args)
        params = {"restore_point_id": args.restore_point}
        target = self._target_inventory_id(deps, args)
        if target:
            params["target_inventory_id"] = target
        payload = deps.context.api_client.get("api/v1/restore/context", params=params)
        if str(getattr(args, "output", "table")) == "table":
            deps.context.print_output({"items": self._mappable_rows(payload)}, self._context_columns())
            targets = self._target_rows(payload)
            if targets:
                print()
                deps.context.print_output({"items": targets}, self._target_columns())
            self._print_conversion(payload)
        else:
            deps.context.print_output(payload)
        return 0

    @staticmethod
    def _target_inventory_id(deps: CommandDependencies, args: argparse.Namespace) -> str | None:
        name, record_id = getattr(args, "target_inventory", None), getattr(args, "target_inventory_id", None)
        if name and record_id:
            raise ValueError("Use only one of --target-inventory or --target-inventory-id")
        if not name:
            return record_id
        items = deps.context.api_client.get("api/v1/inventories").get("items") or []
        found = [item for item in items if str(item.get("name") or "").lower() == name.strip().lower()]
        if not found:
            raise ValueError(f"No inventory is named {name!r}")
        return str(found[0]["id"])

    @staticmethod
    def _print_conversion(payload: dict[str, Any]) -> None:
        conversion = payload.get("conversion")
        if not conversion:
            others = (payload.get("targets") or {}).get("other_platform_inventories") or []
            if others:
                names = ", ".join(f"{item.get('name')} ({item.get('type')})" for item in others)
                print(f"\nOn another platform, with restore start --convert: {names}")
            return
        print(f"\nRestore from {conversion['source_platform']} to {conversion['target_platform']}, with restore start --convert")
        for key, title in (("disk_controllers", "--disk-controller"), ("adapter_models", "--adapter-model")):
            print(f"  {title}: {', '.join(item['id'] for item in conversion.get(key) or []) or '-'}")
        print(f"  --nic-vlan: {'possible' if conversion.get('supports_adapter_vlans') else 'no, the network has the VLAN'}")
        problem = (payload.get("capabilities") or {}).get("preserve_mac_unavailable_reason")
        print(f"  --preserve-mac: {problem or 'possible'}")
        for item in conversion.get("refusals") or []:
            print(f"  Refused: {item['text']}")

    @staticmethod
    def _report(deps: CommandDependencies, payload: dict[str, Any]) -> dict[str, Any]:
        """The report once the server has read the guest. Each request waits for that, but not longer than it may take."""
        told = False
        while True:
            report = deps.context.api_client.post("api/v1/restore/preflight", json=payload)
            inspection = (report.get("guest") or {}).get("inspection") or {}
            if inspection.get("state") != "running":
                return report
            if not told:
                print(f"Reading the guest from the restore point, session {inspection.get('session_id')}", file=sys.stderr)
                told = True
            time.sleep(REPORT_POLL_SECONDS)

    def _show_report(self, deps: CommandDependencies, args: argparse.Namespace, payload: dict[str, Any]) -> int:
        report = self._report(deps, payload)
        if str(getattr(args, "output", "table")) == "table":
            print("\n".join(report_lines(report)))
        else:
            deps.context.print_output(report)
        return 0 if report.get("allowed") else INVALID_STATE

    def _confirm_conversion(self, deps: CommandDependencies, payload: dict[str, Any], *, accepted: bool) -> None:
        report = self._report(deps, payload)
        if accepted and report.get("allowed"):
            return
        # The report goes beside the output, which holds the started session.
        print("\n".join(report_lines(report)), file=sys.stderr)
        if not report.get("allowed"):
            reasons = "; ".join(item["text"] for item in report.get("refusals") or [])
            raise CliStructuredError(
                code="conversion_refused", message=f"The restore is refused: {reasons}", exit_code=INVALID_STATE
            )
        if not report.get("needs_confirmation"):
            return
        if not sys.stdin.isatty():
            raise CliStructuredError(
                code="confirmation_required",
                message="The report has warnings, and there is no terminal to ask in: add --yes to accept them",
                exit_code=INVALID_USAGE,
            )
        try:
            print("\nStart the restore with these warnings? [y/N] ", end="", file=sys.stderr, flush=True)
            answer = input()
        except EOFError:
            answer = ""
        if answer.strip().lower() not in ("y", "yes"):
            raise CliStructuredError(code="cancelled", message="Nothing was restored", exit_code=INVALID_USAGE)

    def start(self, args: argparse.Namespace) -> int:
        deps = CommandDependencies(args)
        payload = deps.restore.build_start_payload(args)
        if "conversion" in payload:
            if getattr(args, "dry_run", False):
                return self._show_report(deps, args, payload)
            self._confirm_conversion(deps, payload, accepted=bool(getattr(args, "yes", False)))
            payload["conversion"]["accept_warnings"] = True
        result = deps.context.api_client.post("api/v1/restore/start", json=payload)
        session_id = result.get("restore_session_id") if isinstance(result, dict) else None
        if getattr(args, "wait", False) and session_id:
            result = watch_session(deps.context.api_client, str(session_id))
            deps.context.print_output(result)
            if not session_watch_succeeded(result):
                return INVALID_STATE
        else:
            deps.context.print_output(result, self._start_columns())
        return 0
