# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""The catalog that the tests of restores to another platform share, and the guests their restore points hold."""

from __future__ import annotations

import json
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from unittest.mock import patch

from python.srv.convert import support
from python.srv.core.mongo_db_wrapper import BACKUPS, HYPERVISORS, JOBS, REPOSITORIES, RESOURCES_BY_HV, TASKS
from python.srv.services import conversion_worker, flr_sessions, guest_inspection, restore_chains
from python.srv.services.api_errors import ApiError
from python.srv.services.engine import point_records, repository_admin, restore_start
from python.tests.srv.rbac.rbac_case import RbacApiCase

from .test_vm_description import manifest

CATALOGS = (BACKUPS, HYPERVISORS, JOBS, REPOSITORIES, RESOURCES_BY_HV, TASKS)
TIB = 1 << 40
HOSTS = {
    # platform: host, datastore, networks
    "mock": ("mock-host", "mock-store", ["Lab", "Backup"]),
    "proxmox-ve": ("pve-1", "local-lvm", ["vmbr0", "vmbr1"]),
    "vsphere": ("esx-1", "datastore1", ["VM Network", "internal"]),
}
SOURCES = {
    # platform: recorded manifest, networks of its adapters
    "vsphere": ("vsphere-windows", ["VM Network", "internal"]),
    "proxmox-ve": ("pve-guest-agent", ["vmbr0"]),
}


def inspected(**system: Any) -> dict[str, Any]:
    """The answer of a worker that found one guest, a Windows Server 2025 unless system says otherwise."""
    windows = {
        "family": "windows",
        "distribution": "windows",
        "name": "Windows Server 2025 Standard",
        "version": "10.0",
        "build": 26100,
        "variant": "server",
        "architecture": "x86_64",
        "hostname": "web-01",
        "root": "/dev/sda3",
        "hibernated": False,
        "kernels": [],
    }
    found = {"systems": [{**windows, **system}], "encrypted": [], "damaged": [], "replayed": []}
    refusals = [problem._asdict() for problem in support.refusals(found)]
    return {**found, "refusals": refusals, "warnings": [], "kvm": True, "seconds": 5.2}


def debian(*modules: str) -> dict[str, Any]:
    return inspected(
        family="linux",
        distribution="debian",
        name="Debian GNU/Linux 13 (trixie)",
        version="13",
        build=0,
        variant="",
        kernels=[{"version": "6.12.10-amd64", "modules": list(modules)}],
    )


class CrossPlatformCase(RbacApiCase):
    """A catalog with one inventory of each platform and restore points made on them. The worker that reads their guests
    finds what self.guest says."""

    def setUp(self) -> None:
        super().setUp()
        for catalog in CATALOGS:
            catalog.clear()
        self.addCleanup(lambda: [catalog.clear() for catalog in CATALOGS])
        self.folder = Path(tempfile.mkdtemp())
        self.repository = repository_admin.create_repository_record(
            {"name": "RepoA", "type": "local", "path": tempfile.mkdtemp()}
        )
        self.inventories = {platform: self.inventory(platform) for platform in HOSTS}
        self.guest = inspected()
        guest_inspection.forget()
        self.addCleanup(guest_inspection.forget)
        for target, name, stand_in in (
            (flr_sessions, "installed_problem", lambda _settings: None),
            (restore_chains, "disk_chains", lambda *_, **__: []),
            (restore_chains, "plugin_arguments", lambda *_, **__: []),
            (conversion_worker, "inspect", self.read_guest),
        ):
            replaced = patch.object(target, name, stand_in)
            replaced.start()
            self.addCleanup(replaced.stop)

    def read_guest(self, _session_id: str, _disks: list[dict[str, Any]], **_: Any) -> dict[str, Any]:
        """Stands in for the worker."""
        return self.guest

    def inventory(self, platform: str) -> dict[str, Any]:
        host, datastore, networks = HOSTS[platform]
        record = {
            "id": f"inv-{platform}",
            "name": f"{platform}-lab",
            "kind": "vcenter" if platform == "vsphere" else platform,
            "host": "192.0.2.1",
            "status": "online",
        }
        HYPERVISORS[record["id"]] = record
        RESOURCES_BY_HV[record["id"]] = {
            ("host", host): {
                "resource_type": "host",
                "external_id": host,
                "name": host,
                "payload": {
                    "datastores": [datastore],
                    "datastore_details": {datastore: {"free_bytes": 10 * TIB, "capacity_bytes": 20 * TIB}},
                    "networks": networks,
                },
                "discovered_at": datetime.now(timezone.utc).isoformat(),
            }
        }
        return record

    def point(self, platform: str) -> str:
        recorded = manifest(SOURCES[platform][0])
        point_id = f"rp-{platform}"
        path = self.folder / f"{point_id}.json"
        path.write_text(json.dumps(recorded), encoding="utf-8")
        BACKUPS[point_id] = point_records.normalize_backup_point(
            {
                "id": point_id,
                "chain_id": f"chain-{platform}",
                "vm_id": "vm-1",
                "vm_name": "web-01",
                "hypervisor_kind": recorded["hypervisor_kind"],
                "inventory_id": f"inv-{platform}",
                "inventory_name": f"{platform}-lab",
                "repository_id": self.repository["id"],
                "repository_name": self.repository["name"],
                "execution_type": "ActiveFull",
                "created_at": "2026-12-07T10:00:00+00:00",
                "artifact": {"manifest_path": str(path), "backup_root": str(self.folder)},
                "status": "available",
            }
        )
        return point_id

    def request(self, source: str, target: str, conversion: dict[str, Any] | None, **options: Any) -> dict[str, Any]:
        """A request that maps the networks of the VM in their order, unless options say otherwise."""
        host, datastore, networks = HOSTS[target]
        body = {
            "restore_point_id": self.point(source),
            "target_inventory_id": f"inv-{target}",
            "target_host": host,
            "target_datastore": datastore,
            "target_vm_name": "web-01-moved",
            "network_map": [f"{name}={network}" for name, network in zip(SOURCES[source][1], networks)],
            **options,
        }
        return body if conversion is None else {**body, "conversion": conversion}

    def refusal(self, body: dict[str, Any]) -> ApiError:
        with self.assertRaises(ApiError) as caught:
            restore_start.plan_restore_session(body, guest_inspection.complete)
        return caught.exception
