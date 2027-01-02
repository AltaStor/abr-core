# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

from typing import Any

from ..cli_context import CliContext
from ..parsing.secret_arguments import ENCRYPTION_KEY_ENV_VAR, resolve_secret


class RestoreService:
    def __init__(self, context: CliContext) -> None:
        self.context = context

    @staticmethod
    def _coalesce_string(*values: Any) -> str | None:
        for value in values:
            if isinstance(value, str):
                normalized = value.strip()
                if normalized:
                    return normalized
        return None

    def build_restore_list_params(self, args: Any) -> dict[str, str] | None:
        params = {
            key: value
            for key, value in {
                "vm": self._coalesce_string(getattr(args, "vm", None)),
                "backup": self._coalesce_string(getattr(args, "backup", None)),
                "inventory": self._coalesce_string(getattr(args, "inventory", None)),
                "job": self._coalesce_string(getattr(args, "job", None)),
            }.items()
            if value is not None
        }
        return params or None

    def build_start_payload(self, args: Any) -> dict[str, Any]:
        explicit_restore_point = self._coalesce_string(getattr(args, "restore_point", None), getattr(args, "point_id", None))
        backup_id = self._coalesce_string(getattr(args, "backup", None))
        vm_selector = self._coalesce_string(getattr(args, "vm", None))
        new_name_raw = getattr(args, "new_name", None)
        legacy_name_raw = getattr(args, "name", None)
        new_name = self._coalesce_string(new_name_raw, legacy_name_raw)
        target_inventory = self._coalesce_string(getattr(args, "target_inventory", None))
        target_inventory_id = self._coalesce_string(getattr(args, "target_inventory_id", None))
        target_host = self._coalesce_string(getattr(args, "target_host", None))
        target_datastore = self._coalesce_string(getattr(args, "datastore", None), getattr(args, "target_datastore", None))
        repo_name = self._coalesce_string(getattr(args, "repo", None))
        repo_id = self._coalesce_string(getattr(args, "repo_id", None))
        network_map = getattr(args, "network_map", None) or []
        datastore_map = getattr(args, "datastore_map", None) or []
        disk_datastore_map = getattr(args, "disk_datastore", None) or []
        nic_network_map = getattr(args, "nic_network", None) or []

        if (new_name_raw is not None or legacy_name_raw is not None) and new_name is None:
            raise ValueError("restore start requires a non-empty --new-name")
        if getattr(args, "restore_point", None) and getattr(args, "point_id", None):
            raise ValueError("Use only one of --restore-point or --point-id")
        if explicit_restore_point and backup_id:
            raise ValueError("Use either --restore-point/--point-id or --backup, not both")
        if not explicit_restore_point and not backup_id:
            raise ValueError("restore start requires --restore-point/--point-id or --backup")
        if explicit_restore_point is None and vm_selector is None and backup_id is not None:
            # Backup chain restore uses the latest restore point in the selected chain by default.
            pass
        if explicit_restore_point is None and backup_id is None and vm_selector is not None:
            raise ValueError("restore start requires --backup when --vm is used without --restore-point")

        in_place = bool(getattr(args, "in_place", False))
        force = bool(getattr(args, "force", False))

        conversion = self._conversion(args)
        if conversion is not None and in_place:
            raise ValueError("--convert makes a new VM on the other platform, so it cannot be combined with --in-place")
        keep_mac = True if getattr(args, "preserve_mac", False) else False if getattr(args, "new_mac", False) else None

        if force and not in_place:
            raise ValueError("--force is only used with --in-place restore; pass --in-place to request it")

        disconnect_nics = bool(getattr(args, "disconnect_nics", False))

        if in_place:
            if not force:
                raise ValueError("--in-place restore requires --force to authorize overwriting the source VM")
            if disconnect_nics:
                raise ValueError("--disconnect-nics is for a restore as a new VM, not for --in-place")
            if getattr(args, "cluster_role", None) is not None:
                raise ValueError(
                    "--cluster-role and --no-cluster-role are for a restore as a new VM, not for --in-place"
                )
            conflicting = [
                flag
                for flag, value in (
                    ("--target-inventory/--target-inventory-id", target_inventory or target_inventory_id),
                    ("--target-host", target_host),
                    ("--datastore/--target-datastore", target_datastore),
                    ("--new-name/--name", new_name),
                )
                if value
            ]
            if conflicting:
                raise ValueError(
                    "--in-place restore cannot be combined with "
                    + ", ".join(conflicting)
                    + " -- in-place restore always uses the source VM's own host, datastore, and name"
                )
        else:
            uses_legacy_in_place = bool(explicit_restore_point) and not any(
                [
                    target_inventory,
                    target_inventory_id,
                    target_host,
                    target_datastore,
                    new_name,
                    repo_name,
                    repo_id,
                ]
            )
            uses_legacy_backup_copy = bool(explicit_restore_point) and not new_name and bool(
                (target_inventory or target_inventory_id) and target_host and target_datastore and (repo_name or repo_id)
            )

            if not uses_legacy_in_place and not uses_legacy_backup_copy:
                if not (target_inventory or target_inventory_id):
                    raise ValueError("restore start requires --target-inventory or --target-inventory-id")
                if not target_host:
                    raise ValueError("restore start requires --target-host")
                if not target_datastore:
                    raise ValueError("restore start requires --datastore or --target-datastore")
                if not new_name:
                    raise ValueError("restore start requires --new-name")

        payload: dict[str, Any] = {
            "point_id": explicit_restore_point,
            "backup": backup_id,
            "vm": vm_selector,
            "name": new_name,
            "restore_mode": "in_place" if in_place else None,
            "target_inventory": target_inventory,
            "target_inventory_id": target_inventory_id,
            "target_host": target_host,
            "target_datastore": target_datastore,
            "network_map": list(network_map),
            "datastore_map": list(datastore_map),
            "disk_datastore_map": list(disk_datastore_map),
            "nic_network_map": list(nic_network_map),
            "repo": repo_name,
            "repo_id": repo_id,
            "power_on": bool(getattr(args, "power_on", False)),
            "preserve_mac_addresses": keep_mac,
            "disk_provisioning": getattr(args, "disk_provisioning", None),
            "preserve_firmware": getattr(args, "preserve_firmware", None),
            "connect_nics": False if disconnect_nics else None,
            "cluster_role": getattr(args, "cluster_role", None),
            "encryption_key": str(
                resolve_secret(getattr(args, "encryption_key", None), env_var=ENCRYPTION_KEY_ENV_VAR, prompt="Encryption key")
                or ""
            ).strip()
            or None,
            "force": force,
            "conversion": conversion,
        }
        return {key: value for key, value in payload.items() if value not in (None, [], "")}

    @staticmethod
    def _conversion(args: Any) -> dict[str, Any] | None:
        """The choices of a restore to another platform. None without --convert."""
        mode = getattr(args, "convert", None)
        choices = {
            "network": ("--guest-network", getattr(args, "guest_network", None)),
            "remove_tools": ("--keep-old-tools", False if getattr(args, "keep_old_tools", False) else None),
            "install_tools": ("--no-new-tools", False if getattr(args, "no_new_tools", False) else None),
            "wait_for_first_boot": ("--wait-first-boot", True if getattr(args, "wait_first_boot", False) else None),
            "disk_controller": ("--disk-controller", getattr(args, "disk_controller", None)),
            "adapter_model": ("--adapter-model", getattr(args, "adapter_model", None)),
            "adapter_vlans": ("--nic-vlan", list(getattr(args, "nic_vlan", None) or []) or None),
        }
        given = {name: value for name, (_, value) in choices.items() if value is not None}
        if mode is None:
            unused = [choices[name][0] for name in given]
            unused += [option for option, name in (("--dry-run", "dry_run"), ("--yes", "yes")) if getattr(args, name, False)]
            if unused:
                raise ValueError(f"{', '.join(unused)}: only for a restore to another platform, with --convert")
            return None
        return {"mode": mode.replace("-", "_"), **given}
