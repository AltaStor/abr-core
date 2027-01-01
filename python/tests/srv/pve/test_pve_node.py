# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import unittest
from unittest.mock import patch

import httpx

from python.srv.plugins.pve import pve
from python.srv.plugins.pve.pve import (
    PveAccess,
    PveError,
    PveNode,
    access_from_record,
    agent_enabled,
    guest_address,
    in_ha,
    parse_property_string,
    parse_size,
    vm_disks,
    vm_network_adapters,
)
from python.srv.plugins.pve.pve_api import PveApiError
from python.tests.srv.pve.fake_api import FakePve

# The test cluster's VM 9002, with a CD-ROM, an empty drive, a disk left out of backups and an unused disk added.
CONFIG_9002 = {
    "name": "uefi-vm",
    "bios": "ovmf",
    "machine": "q35",
    "ostype": "l26",
    "digest": "2365dec717aef5b6",
    "efidisk0": "local-lvm:vm-9002-disk-0,efitype=4m,pre-enrolled-keys=1,size=528K",
    "scsi0": "local-lvm:vm-9002-disk-1,iothread=1,size=5G",
    "scsi1": "local-dir:9002/vm-9002-disk-0.qcow2,size=4G",
    "scsi10": "/dev/disk/by-id/ata-SSD-1,backup=0,size=100G",
    "virtio0": "local-lvm:vm-9002-disk-3,size=1G",
    "tpmstate0": "local-lvm:vm-9002-disk-2,size=4M,version=v2.0",
    "ide2": "local:iso/debian-13.iso,media=cdrom,size=700M",
    "sata0": "none,media=cdrom",
    "unused0": "local-lvm:vm-9002-disk-9",
    "net0": "virtio=BC:24:11:3A:42:7E,bridge=vmbr0,link_down=1",
    "net1": "e1000=bc:24:11:00:00:01,bridge=internal,tag=20,firewall=1",
}


class ConfigurationTests(unittest.TestCase):
    def test_a_property_string_has_a_value_without_a_key(self):
        self.assertEqual(
            parse_property_string("local-dir:9002/vm-9002-disk-0.qcow2,size=4G", "file"),
            {"file": "local-dir:9002/vm-9002-disk-0.qcow2", "size": "4G"},
        )
        self.assertEqual(
            parse_property_string("virtio=BC:24:11:3A:42:7E,bridge=vmbr0"),
            {"virtio": "BC:24:11:3A:42:7E", "bridge": "vmbr0"},
        )

    def test_sizes_are_binary_units(self):
        self.assertEqual(
            [parse_size(text) for text in ("528K", "4M", "5G", "1T", "1.5G", "512", "", None, "big")],
            [528 << 10, 4 << 20, 5 << 30, 1 << 40, 3 << 29, 512, 0, 0, 0],
        )

    def test_the_disks_are_what_vzdump_reads_in_drive_order(self):
        disks = vm_disks("9002", CONFIG_9002)
        self.assertEqual(
            [disk["name"] for disk in disks], ["scsi0", "scsi1", "scsi10", "virtio0", "efidisk0", "tpmstate0"]
        )
        by_name = {disk["name"]: disk for disk in disks}
        self.assertEqual(
            {
                key: by_name["scsi1"][key]
                for key in (
                    "external_id",
                    "drive_id",
                    "datastore_path",
                    "storage",
                    "format",
                    "capacity_bytes",
                    "backup",
                )
            },
            {
                "external_id": "9002:scsi1",
                "drive_id": "drive-scsi1",
                "datastore_path": "local-dir:9002/vm-9002-disk-0.qcow2",
                "storage": "local-dir",
                "format": "qcow2",
                "capacity_bytes": 4 << 30,
                "backup": True,
            },
        )
        self.assertEqual((by_name["efidisk0"]["capacity_bytes"], by_name["efidisk0"]["format"]), (528 << 10, "raw"))
        self.assertEqual((by_name["scsi10"]["storage"], by_name["scsi10"]["backup"]), ("", False))

    def test_network_adapters_keep_model_mac_bridge_vlan_and_link(self):
        adapters = vm_network_adapters("9002", CONFIG_9002)
        self.assertEqual(
            [
                (nic["name"], nic["model"], nic["mac"], nic["network"], nic["vlan"], nic["connected"], nic["firewall"])
                for nic in adapters
            ],
            [
                ("net0", "virtio", "BC:24:11:3A:42:7E", "vmbr0", None, False, False),
                ("net1", "e1000", "BC:24:11:00:00:01", "internal", 20, True, True),
            ],
        )


def _record(**pve) -> dict:
    return {
        "id": "inv-1",
        "kind": "proxmox-ve",
        "metadata": {
            "host": "pve1.example.com",
            "port": 8006,
            "token": "secret",
            "cluster_name": "cluster1",
            "pve": {
                "token_id": "abr@pve!altastor-inv1",
                "ssh_key": "key",
                "certificates": ["CA"],
                "nodes": [
                    {"name": "node1", "address": "pve1.example.com", "host_keys": ["ssh-ed25519 AAAA1"]},
                    {"name": "node2", "address": "pve2.example.com", "host_keys": ["ssh-ed25519 AAAA2"]},
                ],
                **pve,
            },
        },
    }


class AccessTests(unittest.TestCase):
    def test_the_api_tries_the_given_address_then_every_node(self):
        access = access_from_record(_record())
        self.assertEqual(access.api_addresses, ["pve1.example.com", "pve2.example.com"])
        self.assertEqual(access.node("NODE2")["address"], "pve2.example.com")

    def test_a_node_abr_core_does_not_know_is_named_with_the_rescan_that_adds_it(self):
        with self.assertRaisesRegex(PveError, "Node node3 is not one AltaStor knows.*run inventory rescan"):
            access_from_record(_record()).node("node3")

    def test_an_inventory_without_token_or_key_has_to_be_set_up_again(self):
        record = _record()
        del record["metadata"]["pve"]["ssh_key"]
        with self.assertRaisesRegex(PveError, "has not been set up.*inventory edit with the root password"):
            access_from_record(record)


def _cluster(node2_online: bool = True) -> FakePve:
    node2 = "online" if node2_online else "offline"
    resources = [
        {"type": "node", "node": "node1", "status": "online", "maxcpu": 8, "maxmem": 16 << 30},
        {"type": "node", "node": "node2", "status": node2, "maxcpu": 6, "maxmem": 8 << 30},
        {
            "type": "storage",
            "node": "node1",
            "storage": "local-lvm",
            "content": "images,rootdir",
            "plugintype": "lvmthin",
            "maxdisk": 100 << 30,
            "disk": 30 << 30,
            "shared": 0,
            "status": "available",
        },
        {
            "type": "storage",
            "node": "node1",
            "storage": "local",
            "content": "iso,vztmpl,backup",
            "plugintype": "dir",
            "maxdisk": 50 << 30,
            "disk": 1 << 30,
            "shared": 0,
            "status": "available",
        },
        {
            "type": "storage",
            "node": "node1",
            "storage": "abr",
            "content": "backup",
            "plugintype": "abr",
            "status": "available",
        },
        {
            "type": "storage",
            "node": "node2",
            "storage": "local-zfs",
            "content": "images",
            "plugintype": "zfspool",
            "maxdisk": 200 << 30,
            "disk": 50 << 30,
            "shared": 0,
            "status": "available",
        },
        {
            "type": "qemu",
            "vmid": 9004,
            "name": "mig-vm",
            "node": "node2",
            "status": "running",
            "maxcpu": 1,
            "maxmem": 256 << 20,
        },
        {
            "type": "qemu",
            "vmid": 9002,
            "name": "uefi-vm",
            "node": "node1",
            "status": "running",
            "maxcpu": 1,
            "maxmem": 512 << 20,
            "tags": "prod;db",
        },
        {"type": "lxc", "vmid": 300, "name": "ct", "node": "node1", "status": "running"},
    ]
    status = [
        {"type": "cluster", "name": "cluster1", "nodes": 2, "quorate": 1},
        {"type": "node", "name": "node1", "ip": "pve1.example.com", "online": 1, "local": 1},
        {"type": "node", "name": "node2", "ip": "pve2.example.com", "online": int(node2_online), "local": 0},
    ]
    routes = {
        ("GET", "/cluster/status"): {"data": status},
        ("GET", "/cluster/resources"): {"data": resources},
        ("GET", "/nodes/node1/version"): {"data": {"version": "9.2.26"}},
        ("GET", "/nodes/node1/status"): {"data": {"cpuinfo": {"model": "Intel(R) Xeon(R) Silver 4210R CPU @ 2.40GHz"}}},
        ("GET", "/nodes/node2/status"): {"data": {"cpuinfo": {"model": "AMD EPYC 7302P 16-Core Processor"}}},
        ("GET", "/nodes/node2/version"): {"data": {"version": "9.2.26"}},
        ("GET", "/nodes/node1/network"): {"data": [{"iface": "vmbr1"}, {"iface": "vmbr0"}]},
        ("GET", "/nodes/node2/network"): {"data": [{"iface": "vmbr0"}]},
        ("GET", "/nodes/node1/qemu/9002/config"): {"data": CONFIG_9002},
        ("GET", "/nodes/node1/qemu/9002/status/current"): {"data": {"status": "running"}},
        ("GET", "/nodes/node2/qemu/9004/status/current"): (
            {"data": {"status": "running"}}
            if node2_online
            else httpx.Response(595, json={"data": None}, extensions={"reason_phrase": b"No route to host"})
        ),
        ("GET", "/nodes/node2/qemu/9004/config"): (
            {
                "data": {
                    "name": "mig-vm",
                    "scsi0": "local-zfs:vm-9004-disk-0,size=2G",
                    "net0": "virtio=BC:24:11:00:00:04,bridge=vmbr0",
                }
            }
            if node2_online
            else httpx.Response(595, json={"data": None}, extensions={"reason_phrase": b"No route to host"})
        ),
    }
    return FakePve(routes)


class NodeTests(unittest.TestCase):
    def node(self, fake: FakePve) -> PveNode:
        node = PveNode(PveAccess(host="pve1", token_id="abr@pve!abr", token_secret="s", ssh_key="k"), api=fake.api())
        self.addCleanup(node.disconnect)
        return node

    def test_the_identity_is_the_cluster_and_its_nodes(self):
        node = self.node(_cluster())
        self.assertEqual(
            node.identity(),
            {"cluster": "cluster1", "computer": "node1", "nodes": ["node1", "node2"]},
        )
        self.assertEqual(node.get_service_type(), "cluster")

    def test_vms_by_name_are_read_from_each_online_node_whatever_the_resource_list_has_yet(self):
        fake = _cluster(node2_online=False)
        fake.routes[("GET", "/cluster/status")] = {
            "data": [
                {"type": "cluster", "name": "cluster1"},
                {"type": "node", "name": "node1", "online": 1},
                {"type": "node", "name": "node2", "online": 0},
            ]
        }
        fake.routes[("GET", "/nodes/node1/qemu")] = {
            "data": [
                {"vmid": 9002, "name": "uefi-vm"},
                {"vmid": 131, "name": "Taken-VM"},
                {"vmid": 104, "name": "taken-vm", "template": 1},
            ]
        }
        fake.routes[("GET", "/cluster/resources")] = {
            "data": [
                {"type": "qemu", "vmid": 9002, "name": "uefi-vm", "node": "node1"},
                {"type": "qemu", "vmid": 131, "node": "node1"},
                {"type": "qemu", "vmid": 9004, "name": "taken-vm", "node": "node2"},
                {"type": "lxc", "vmid": 200, "name": "taken-vm", "node": "node1"},
            ]
        }
        node = self.node(fake)
        self.assertEqual(
            node.vms_named("taken-VM"),
            [{"vmid": "104", "node": "node1"}, {"vmid": "131", "node": "node1"}, {"vmid": "9004", "node": "node2"}],
        )
        self.assertEqual(node.vms_named("free-vm"), [])
        self.assertNotIn("/api2/json/nodes/node2/qemu", [r.url.path for r in fake.requests])

    def test_a_node_that_cannot_list_its_vms_is_answered_for_by_the_resource_list(self):
        fake = _cluster()
        fake.routes[("GET", "/cluster/status")] = {
            "data": [{"type": "node", "name": "node1", "online": 1}, {"type": "node", "name": "node2", "online": 1}]
        }
        fake.routes[("GET", "/nodes/node1/qemu")] = {"data": [{"vmid": 9002, "name": "uefi-vm"}]}
        fake.routes[("GET", "/nodes/node2/qemu")] = httpx.Response(
            595, json={"data": None}, extensions={"reason_phrase": b"no route to host"}
        )
        fake.routes[("GET", "/cluster/resources")] = {
            "data": [
                {"type": "qemu", "vmid": 9002, "name": "uefi-vm", "node": "node1"},
                {"type": "qemu", "vmid": 9004, "name": "mig-vm", "node": "node2"},
            ]
        }
        with self.assertLogs("python.srv.plugins.pve.pve", "WARNING") as logs:
            self.assertEqual(self.node(fake).vms_named("mig-vm"), [{"vmid": "9004", "node": "node2"}])
        self.assertIn("Could not list the VMs of node node2", logs.output[0])

    def test_hosts_offer_the_storages_that_hold_vm_disks(self):
        hosts = self.node(_cluster()).list_hosts()
        first = hosts[0]
        self.assertEqual(
            (first["name"], first["address"], first["version"], first["status"]),
            ("node1", "pve1.example.com", "9.2.26", "connected"),
        )
        self.assertEqual(first["datastores"], ["local-lvm"])
        self.assertEqual(
            first["datastore_capacity"]["local-lvm"],
            {
                "capacity_bytes": 100 << 30,
                "free_bytes": 70 << 30,
                "shared": False,
                "type": "lvmthin",
                "content": ["images", "rootdir"],
                "active": True,
            },
        )
        self.assertEqual(first["networks"], ["vmbr0", "vmbr1"])
        self.assertTrue(first["backup_storage_active"])
        self.assertFalse(hosts[1]["backup_storage_active"])

    def test_hosts_name_their_cpu_model(self):
        hosts = self.node(_cluster()).list_hosts()
        self.assertEqual(
            [host["cpu_model"] for host in hosts],
            ["Intel(R) Xeon(R) Silver 4210R CPU @ 2.40GHz", "AMD EPYC 7302P 16-Core Processor"],
        )

    def test_a_vm_has_the_address_its_guest_agent_reports(self):
        fake = _cluster()
        config = {**CONFIG_9002, "agent": "1,fstrim_cloned_disks=1"}
        fake.routes[("GET", "/nodes/node1/qemu/9002/config")] = {"data": config}
        fake.routes[("GET", "/nodes/node1/qemu/9002/agent/network-get-interfaces")] = {
            "data": {
                "result": [
                    {"name": "lo", "ip-addresses": [{"ip-address-type": "ipv4", "ip-address": "127.0.0.1"}]},
                    {
                        "name": "ens18",
                        "ip-addresses": [
                            {"ip-address-type": "ipv6", "ip-address": "fe80::be24:11ff:fe3a:427e"},
                            {"ip-address-type": "ipv6", "ip-address": "2001:db8::181"},
                            {"ip-address-type": "ipv4", "ip-address": "192.168.12.181"},
                        ],
                    },
                ]
            }
        }
        vms = self.node(fake).get_inventory()["virtual_machines"]
        self.assertEqual([vm["ip_address"] for vm in vms], ["192.168.12.181", None])
        # VM 9004 does not turn the agent on: it is not asked.
        self.assertNotIn(
            "/api2/json/nodes/node2/qemu/9004/agent/network-get-interfaces", [r.url.path for r in fake.requests]
        )

    def test_a_token_without_the_agent_privilege_leaves_the_address_empty_and_says_why_once(self):
        fake = _cluster()
        for vm_id, node in (("9002", "node1"), ("9004", "node2")):
            path = f"/nodes/{node}/qemu/{vm_id}/config"
            config = fake.routes[("GET", path)]["data"]
            fake.routes[("GET", path)] = {"data": {**config, "agent": "1"}}
            fake.routes[("GET", f"/nodes/{node}/qemu/{vm_id}/agent/network-get-interfaces")] = httpx.Response(
                403, json={"data": None}, extensions={"reason_phrase": b"Permission check failed"}
            )
        with self.assertLogs("python.srv.plugins.pve.pve", "INFO") as logs:
            vms = self.node(fake).get_inventory()["virtual_machines"]
        self.assertEqual([vm["ip_address"] for vm in vms], [None, None])
        self.assertEqual(len([line for line in logs.output if "VM.GuestAgent.Audit" in line]), 1)

    def test_the_agent_counts_as_on_only_when_the_configuration_says_so(self):
        self.assertEqual(
            [agent_enabled({"agent": value}) for value in ("1", "enabled=1,type=virtio", "0", "enabled=0", "")],
            [True, True, False, False, False],
        )
        self.assertFalse(agent_enabled({}))

    def test_the_address_is_the_first_ipv4_else_ipv6_never_loopback_or_link_local(self):
        self.assertEqual(
            guest_address([{"ip-addresses": [{"ip-address": "fe80::1%ens18"}, {"ip-address": "2001:db8::5"}]}]),
            "2001:db8::5",
        )
        self.assertIsNone(guest_address([{"ip-addresses": [{"ip-address": "169.254.0.9"}, {"ip-address": "::1"}]}]))
        self.assertIsNone(guest_address({"error": "agent not running"}))

    def test_a_node_that_is_down_is_listed_as_unavailable_without_asking_it(self):
        fake = _cluster(node2_online=False)
        hosts = self.node(fake).list_hosts()
        self.assertEqual((hosts[1]["status"], hosts[1]["version"], hosts[1]["networks"]), ("unavailable", "", []))
        self.assertNotIn("/api2/json/nodes/node2/version", [request.url.path for request in fake.requests])

    def test_the_inventory_has_the_vms_with_their_disks_and_adapters(self):
        inventory = self.node(_cluster()).get_inventory()
        vms = inventory["virtual_machines"]
        self.assertEqual([vm["vm_id"] for vm in vms], ["9002", "9004"])
        self.assertEqual(
            {
                key: vms[0][key]
                for key in (
                    "name",
                    "power_state",
                    "num_cpu",
                    "memory_mb",
                    "firmware",
                    "guest_os",
                    "host",
                    "tags",
                    "config_digest",
                    "config_read",
                )
            },
            {
                "name": "uefi-vm",
                "power_state": "running",
                "num_cpu": 1,
                "memory_mb": 512,
                "firmware": "efi",
                "guest_os": "Linux 2.6 - 6.x kernel",
                "host": "node1",
                "tags": ["prod", "db"],
                "config_digest": "2365dec717aef5b6",
                "config_read": True,
            },
        )
        self.assertEqual(len([disk for disk in inventory["disks"] if disk["vm_id"] == "9002"]), 6)
        self.assertEqual(
            [nic["external_id"] for nic in inventory["network_adapters"]], ["9002:net0", "9002:net1", "9004:net0"]
        )

    def _content(self, rows):
        fake = _cluster()
        if rows is not None:
            fake.routes[("GET", "/nodes/node1/storage/local-lvm/content")] = {"data": rows}
        return fake

    def test_a_vm_reports_its_cdrom_drives_and_unused_volumes_apart_from_its_disks(self):
        fake = self._content(
            [
                {"volid": "local-lvm:vm-9002-disk-9", "size": 2 << 30, "vmid": 9002},
                {"volid": "local-lvm:vm-9002-disk-1", "size": 5 << 30, "vmid": 9002},
            ]
        )

        inventory = self.node(fake).get_inventory()

        vm = next(vm for vm in inventory["virtual_machines"] if vm["vm_id"] == "9002")
        self.assertEqual(
            vm["cdrom_drives"],
            [
                {"name": "sata0", "media": "none", "storage": ""},
                {"name": "ide2", "media": "local:iso/debian-13.iso", "storage": "local"},
            ],
        )
        self.assertEqual(
            vm["unused_volumes"],
            [{"name": "unused0", "path": "local-lvm:vm-9002-disk-9", "storage": "local-lvm", "capacity_bytes": 2 << 30}],
        )
        names = {disk["name"] for disk in inventory["disks"] if disk["vm_id"] == "9002"}
        self.assertFalse(names & {"ide2", "sata0", "unused0"})
        content = [request for request in fake.requests if request.url.path.endswith("/content")]
        self.assertEqual(
            [(request.url.path, request.url.params.get("vmid")) for request in content],
            [("/api2/json/nodes/node1/storage/local-lvm/content", "9002")],
        )
        other = next(vm for vm in inventory["virtual_machines"] if vm["vm_id"] == "9004")
        self.assertEqual(other["unused_volumes"], [])

    def test_the_data_a_volume_holds_is_what_its_storage_says_is_used_up_to_its_size(self):
        fake = self._content(
            [
                {"volid": "local-lvm:vm-9002-disk-0", "size": 5 << 30, "used": 1 << 30},
                {"volid": "local-lvm:vm-9002-disk-1", "size": 5 << 30, "used": 6 << 30},
                {"volid": "local-lvm:vm-9002-disk-2", "size": 5 << 30, "used": 0},
                {"volid": "local-lvm:vm-9002-disk-3", "size": 5 << 30},
                {"volid": "local-lvm:vm-9002-disk-9", "size": 2 << 30, "used": 1 << 20},
            ]
        )
        wanted = [f"local-lvm:vm-9002-disk-{number}" for number in range(4)]

        held = self.node(fake).volume_data_bytes("node1", "9002", wanted)

        self.assertEqual(held, {"local-lvm:vm-9002-disk-0": 1 << 30, "local-lvm:vm-9002-disk-1": 5 << 30})
        with self.assertLogs("python.srv.plugins.pve.pve", "WARNING"):
            self.assertEqual(self.node(self._content(None)).volume_data_bytes("node1", "9002", wanted), {})

    def test_an_unused_volume_the_token_may_not_see_is_reported_without_a_size(self):
        quiet = self.node(self._content([{"volid": "local-lvm:vm-9002-disk-1", "size": 5 << 30}])).get_inventory()
        with self.assertLogs("python.srv.plugins.pve.pve", "WARNING") as logs:
            refused = self.node(self._content(None)).get_inventory()

        for inventory in (quiet, refused):
            vm = next(vm for vm in inventory["virtual_machines"] if vm["vm_id"] == "9002")
            self.assertEqual((vm["name"], vm["unused_volumes"][0]["capacity_bytes"]), ("uefi-vm", None))
        self.assertIn("Could not list the volumes of VM 9002 on storage local-lvm", "\n".join(logs.output))

    def _sizeless(self, rows, asked=None):
        fake = self._content(rows)
        config = {
            **CONFIG_9002,
            "scsi0": "local-lvm:vm-9002-disk-1,iothread=1",
            "virtio0": "local-lvm:vm-9001-disk-3",
            "scsi10": "/dev/disk/by-id/ata-SSD-1,backup=0",
        }
        fake.routes[("GET", "/nodes/node1/qemu/9002/config")] = {"data": config}
        for volume, size in (asked or {}).items():
            fake.routes[("GET", f"/nodes/node1/storage/local-lvm/content/{volume}")] = {"data": {"size": size}}
        return fake

    def _disk_sizes(self, inventory):
        return {
            disk["name"]: (disk["capacity_bytes"], disk["capacity_gb"]) for disk in inventory["disks"] if disk["vm_id"] == "9002"
        }

    def test_a_disk_without_a_size_in_its_line_takes_the_size_its_storage_tells(self):
        fake = self._sizeless([{"volid": "local-lvm:vm-9002-disk-1", "size": 5 << 30}], {"local-lvm:vm-9001-disk-3": 1 << 30})

        sizes = self._disk_sizes(self.node(fake).get_inventory())

        self.assertEqual((sizes["scsi0"], sizes["virtio0"], sizes["scsi10"]), ((5 << 30, 5.0), (1 << 30, 1.0), (0, 0.0)))
        content = [request.url.path for request in fake.requests if "/content" in request.url.path]
        self.assertEqual(
            content,
            [
                "/api2/json/nodes/node1/storage/local-lvm/content",
                "/api2/json/nodes/node1/storage/local-lvm/content/local-lvm:vm-9001-disk-3",
            ],
        )

    def test_a_disk_whose_size_no_storage_tells_stays_unsized_and_the_rest_is_listed(self):
        fake = self._sizeless(None)
        with self.assertLogs("python.srv.plugins.pve.pve", "WARNING") as logs:
            inventory = self.node(fake).get_inventory()

        sizes = self._disk_sizes(inventory)
        self.assertEqual((sizes["scsi0"], sizes["virtio0"], sizes["scsi1"]), ((0, 0.0), (0, 0.0), (4 << 30, 4.0)))
        self.assertEqual([vm["vm_id"] for vm in inventory["virtual_machines"]], ["9002", "9004"])
        self.assertIn("Could not read the size of volume local-lvm:vm-9001-disk-3 on node node1", "\n".join(logs.output))
        asked = [request.url.path.rsplit("/", 1)[-1] for request in fake.requests if "/content/" in request.url.path]
        self.assertEqual(asked, ["local-lvm:vm-9001-disk-3"])

    def _permissions(self, answer):
        fake = _cluster()
        fake.routes[("GET", "/access/permissions")] = answer
        return self.node(fake), fake

    def test_a_bridge_the_token_may_not_use_is_told_apart_from_one_it_may(self):
        path = "/sdn/zones/localnetwork/vmbr2"
        refused, fake = self._permissions({"data": {path: {}}})
        allowed, _ = self._permissions({"data": {path: {"SDN.Use": 1, "SDN.Audit": 1}}})

        self.assertEqual(refused.bridge_use_refused("vmbr2"), ("abr@pve", path))
        self.assertIsNone(allowed.bridge_use_refused("vmbr2"))
        asked = [request for request in fake.requests if request.url.path.endswith("/access/permissions")]
        self.assertEqual([request.url.params.get("path") for request in asked], [path])

    def test_unreadable_permissions_leave_the_bridge_as_missing(self):
        node, _ = self._permissions(None)

        with self.assertLogs("python.srv.plugins.pve.pve", "WARNING"):
            self.assertIsNone(node.bridge_use_refused("vmbr2"))

    def test_a_vm_tells_its_guest_agent_setting_and_pool(self):
        fake = _cluster()
        listed = next(item for item in fake.routes[("GET", "/cluster/resources")]["data"] if item.get("vmid") == 9002)
        listed["pool"] = "databases"
        fake.routes[("GET", "/nodes/node1/qemu/9002/config")] = {"data": {**CONFIG_9002, "agent": "enabled=1,type=virtio"}}

        vms = {vm["vm_id"]: vm for vm in self.node(fake).get_inventory()["virtual_machines"]}

        self.assertEqual((vms["9002"]["guest_agent"], vms["9002"]["pool"]), (True, "databases"))
        self.assertEqual((vms["9004"]["guest_agent"], vms["9004"]["pool"]), (False, ""))

    def test_a_vm_is_named_by_its_configuration_not_by_the_status_pvestatd_last_sent(self):
        fake = _cluster()
        stale = next(item for item in fake.routes[("GET", "/cluster/resources")]["data"] if item.get("vmid") == 9002)
        stale["name"] = "VM 9002"

        vms = self.node(fake).get_inventory()["virtual_machines"]

        self.assertEqual([vm["name"] for vm in vms], ["uefi-vm", "mig-vm"])

    def test_cpu_count_and_memory_come_from_the_configuration_not_the_lagging_status(self):
        fake = _cluster()
        stale = next(item for item in fake.routes[("GET", "/cluster/resources")]["data"] if item.get("vmid") == 9002)
        stale.update({"maxcpu": 2, "maxmem": 1024 << 20})
        route = fake.routes[("GET", "/nodes/node1/qemu/9002/config")]
        route["data"] = {**route["data"], "cores": 3, "sockets": 2, "memory": "1536"}

        vm = next(vm for vm in self.node(fake).get_inventory()["virtual_machines"] if vm["vm_id"] == "9002")

        self.assertEqual((vm["num_cpu"], vm["memory_mb"]), (6, 1536))

    def test_the_power_state_is_the_one_the_vms_node_tells_not_the_lagging_status(self):
        fake = _cluster()
        route = fake.routes[("GET", "/nodes/node1/qemu/9002/config")]
        route["data"] = {**route["data"], "agent": "1"}
        fake.routes[("GET", "/nodes/node1/qemu/9002/status/current")] = {"data": {"status": "stopped"}}

        vm = next(vm for vm in self.node(fake).get_inventory()["virtual_machines"] if vm["vm_id"] == "9002")

        self.assertEqual((vm["power_state"], vm["ip_address"]), ("stopped", None))
        self.assertNotIn("/api2/json/nodes/node1/qemu/9002/agent/network-get-interfaces", [r.url.path for r in fake.requests])

    def test_a_template_is_the_one_the_configuration_marks_not_the_lagging_status(self):
        fake = _cluster()
        stale = next(item for item in fake.routes[("GET", "/cluster/resources")]["data"] if item.get("vmid") == 9002)
        route = fake.routes[("GET", "/nodes/node1/qemu/9002/config")]
        plain = dict(route["data"])
        for listed, configured, expected in ((0, {"template": 1}, True), (1, {}, False)):
            with self.subTest(listed=listed, configured=configured):
                stale["template"] = listed
                route["data"] = {**plain, **configured}

                vm = next(vm for vm in self.node(fake).get_inventory()["virtual_machines"] if vm["vm_id"] == "9002")

                self.assertIs(vm["template"], expected)

    def test_a_vm_whose_state_cannot_be_read_keeps_the_state_the_cluster_gives(self):
        fake = _cluster()
        fake.routes[("GET", "/nodes/node1/qemu/9002/status/current")] = httpx.Response(
            500, json={"data": None}, extensions={"reason_phrase": b"Internal error"}
        )

        with self.assertLogs("python.srv.plugins.pve.pve", "WARNING") as logs:
            vm = next(vm for vm in self.node(fake).get_inventory()["virtual_machines"] if vm["vm_id"] == "9002")

        self.assertEqual(vm["power_state"], "running")
        self.assertIn("Could not read the state of VM 9002 on node node1", logs.output[0])

    def test_memory_given_as_a_property_string_counts_its_current_size(self):
        fake = _cluster()
        route = fake.routes[("GET", "/nodes/node1/qemu/9002/config")]
        route["data"] = {**route["data"], "memory": "current=2048"}

        vm = next(vm for vm in self.node(fake).get_inventory()["virtual_machines"] if vm["vm_id"] == "9002")

        self.assertEqual(vm["memory_mb"], 2048)

    def test_a_vcpus_limit_is_the_cpu_count_and_a_missing_memory_is_pves_default(self):
        fake = _cluster()
        route = fake.routes[("GET", "/nodes/node1/qemu/9002/config")]
        route["data"] = {**{key: value for key, value in route["data"].items() if key != "memory"}, "cores": 4, "vcpus": 2}

        vm = next(vm for vm in self.node(fake).get_inventory()["virtual_machines"] if vm["vm_id"] == "9002")

        self.assertEqual((vm["num_cpu"], vm["memory_mb"]), (2, 512))

    def test_a_vm_whose_configuration_cannot_be_read_keeps_the_status_figures(self):
        vm = next(vm for vm in self.node(_cluster(node2_online=False)).get_inventory()["virtual_machines"] if vm["vm_id"] == "9004")

        self.assertEqual((vm["num_cpu"], vm["memory_mb"]), (1, 256))

    def test_restore_metadata_is_named_by_the_configuration_too(self):
        fake = _cluster()
        next(item for item in fake.routes[("GET", "/cluster/resources")]["data"] if item.get("vmid") == 9002)["name"] = "VM 9002"

        self.assertEqual(self.node(fake).get_vm_restore_metadata("9002")["name"], "uefi-vm")

    def test_a_vm_whose_configuration_cannot_be_read_keeps_the_name_the_cluster_gives(self):
        fake = _cluster(node2_online=False)
        next(item for item in fake.routes[("GET", "/cluster/resources")]["data"] if item.get("vmid") == 9004)["name"] = "mig-vm-2"

        with self.assertLogs("python.srv.plugins.pve.pve", "WARNING"):
            vms = self.node(fake).get_inventory()["virtual_machines"]

        self.assertEqual(vms[1]["name"], "mig-vm-2")

    def test_a_vm_on_a_node_that_is_down_is_listed_without_its_disks(self):
        with self.assertLogs("python.srv.plugins.pve.pve", "WARNING"):
            inventory = self.node(_cluster(node2_online=False)).get_inventory()
        vm = inventory["virtual_machines"][1]
        self.assertEqual((vm["vm_id"], vm["config_read"], vm["host"]), ("9004", False, "node2"))
        self.assertFalse([disk for disk in inventory["disks"] if disk["vm_id"] == "9004"])

    def test_a_vm_is_found_where_it_runs_now(self):
        fake = _cluster()
        node = self.node(fake)
        self.assertEqual(node.locate_vm("9004")["node"], "node2")
        with self.assertRaisesRegex(PveError, "VM 9999 is not in the PVE cluster any more"):
            node.locate_vm("9999")
        self.assertEqual(fake.requests[-1].url.params["type"], "vm")

    def test_restore_metadata_tells_the_vms_node_hardware_and_adapters_as_every_platform_does(self):
        metadata = self.node(_cluster()).get_vm_restore_metadata("9002")
        self.assertEqual(
            {key: metadata[key] for key in ("vm_id", "name", "source_host", "firmware", "num_cpu", "memory_mb")},
            {
                "vm_id": "9002",
                "name": "uefi-vm",
                "source_host": "node1",
                "firmware": "efi",
                "num_cpu": 1,
                "memory_mb": 512,
            },
        )
        self.assertEqual(
            [
                (nic["label"], nic["network"], nic["mac_address"], nic["connected"])
                for nic in metadata["network_adapters"]
            ],
            [("net0", "vmbr0", "BC:24:11:3A:42:7E", False), ("net1", "internal", "BC:24:11:00:00:01", True)],
        )
        self.assertEqual(metadata["config"]["digest"], "2365dec717aef5b6")
        self.assertEqual([disk["drive"] for disk in metadata["disks"]][:2], ["scsi0", "scsi1"])

    def test_restore_metadata_has_the_guests_interfaces_that_belong_to_an_adapter(self):
        fake = _cluster()
        fake.routes[("GET", "/nodes/node1/qemu/9002/config")] = {"data": {**CONFIG_9002, "agent": "1"}}
        address = {"ip-address": "192.0.2.10", "prefix": 24}
        fake.routes[("GET", "/nodes/node1/qemu/9002/agent/network-get-interfaces")] = {
            "data": {
                "result": [
                    {"name": "lo", "hardware-address": "00:00:00:00:00:00", "ip-addresses": [{"ip-address": "127.0.0.1", "prefix": 8}]},
                    {"name": "ens18", "hardware-address": "bc:24:11:3a:42:7e"},
                    # A bridge on top of the adapter's interface has its MAC address, and the address of the guest.
                    {"name": "br0", "hardware-address": "bc:24:11:3a:42:7e", "ip-addresses": [address]},
                    {"name": "docker0", "hardware-address": "02:42:ac:11:00:02", "ip-addresses": [{"ip-address": "172.17.0.1", "prefix": 16}]},
                ]
            }
        }

        network = self.node(fake).get_vm_restore_metadata("9002")["guest_network"]

        self.assertEqual(
            [(item["adapter"], item["name"], item["addresses"]) for item in network["interfaces"]],
            [("net0", "ens18", []), ("net0", "br0", [{"address": "192.0.2.10", "prefix": 24}])],
        )
        self.assertEqual((network["interfaces"][1]["dhcp"], network["interfaces"][1]["gateways"], network["missing"]), (None, None, None))

    def test_a_guest_that_reports_no_network_says_why(self):
        def refused(status: int, reason: bytes) -> httpx.Response:
            return httpx.Response(status, json={"data": None}, extensions={"reason_phrase": reason})

        on, off = {**CONFIG_9002, "agent": "1"}, CONFIG_9002
        nothing = {"data": {"result": []}}
        for missing, config, state, answer, asked in (
            ("vm_not_running", on, "stopped", nothing, False),
            ("agent_off", off, "running", nothing, False),
            ("not_permitted", on, "running", refused(403, b"Permission check failed"), True),
            ("no_answer", on, "running", refused(500, b"QEMU guest agent is not running"), True),
            ("no_answer", on, "running", {"data": None}, True),
            ("nothing_reported", on, "running", nothing, True),
        ):
            with self.subTest(missing):
                fake = _cluster()
                fake.routes[("GET", "/nodes/node1/qemu/9002/agent/network-get-interfaces")] = answer
                report = self.node(fake).reported_guest_network("node1", "9002", config, state)
                self.assertEqual(report, {"interfaces": [], "dns_servers": None, "missing": missing})
                self.assertEqual(bool(fake.requests), asked)

    def test_a_vm_is_highly_available_when_the_ha_manager_looks_after_it(self):
        states = ({"hastate": "started"}, {"hastate": "stopped"}, {"hastate": "ignored"}, {"hastate": ""}, {})
        self.assertEqual([in_ha(state) for state in states], [True, True, False, False, False])



GIB = 1 << 30


def _room_api(vm_node: str | None = "pve2", unused: bool = True) -> FakePve:
    resources = [{"type": "qemu", "vmid": 103, "node": vm_node, "name": "app-01"}] if vm_node else []
    storages = [
        {"storage": "lvm", "type": "lvm", "total": 10 * GIB, "used": 9 * GIB, "avail": 1 * GIB, "active": 1},
        {"storage": "dir", "type": "dir", "total": 100 * GIB, "used": 40 * GIB, "avail": 55 * GIB, "active": 1},
        {"storage": "thin", "type": "lvmthin", "avail": 3 * GIB, "active": 1},
        {"storage": "nfs", "type": "nfs", "active": 0},
    ]
    config = {
        "scsi0": "lvm:vm-103-disk-0,size=3G",
        "scsi1": "thin:vm-103-disk-1,size=8G",
        "scsi2": "/dev/disk/by-id/ata-PHYS,size=100G",
        "ide2": "none,media=cdrom",
        **({"unused0": "lvm:vm-103-disk-9"} if unused else {}),
    }
    routes = {
        ("GET", "/cluster/resources"): resources,
        ("GET", "/nodes/pve1/storage"): storages,
        ("GET", "/nodes/pve2/storage"): storages,
        ("GET", "/nodes/pve2/qemu/103/config"): config,
    }
    return FakePve({key: {"data": value} for key, value in routes.items()})


class StorageRoomTests(unittest.TestCase):
    def room(self, fake: FakePve, vm_id: str | None):
        access = PveAccess(host="pve1", token_id="abr@pve!abr", token_secret="s", ssh_key="k")
        with patch.object(pve, "access_from_record", return_value=access), patch.object(
            pve, "PveApi", lambda *args, **kwargs: fake.api()
        ):
            return pve.storage_room({"id": "inv"}, "pve1", vm_id)

    def test_the_cluster_is_asked_for_vms_by_name_with_the_short_read_timeout(self):
        fake = FakePve(
            {
                ("GET", "/cluster/status"): {"data": [{"type": "node", "name": "pve1", "online": 1}]},
                ("GET", "/nodes/pve1/qemu"): {"data": [{"vmid": 104, "name": "web"}]},
                ("GET", "/cluster/resources"): {"data": []},
            }
        )
        made: list[dict] = []
        access = PveAccess(host="pve1", token_id="abr@pve!abr", token_secret="s", ssh_key="k")

        def api(*args, **kwargs):
            made.append(kwargs)
            return fake.api()

        with patch.object(pve, "access_from_record", return_value=access), patch.object(pve, "PveApi", api):
            self.assertEqual(pve.cluster_vms_named({"id": "inv"}, "WEB"), [{"vmid": "104", "node": "pve1"}])

        self.assertEqual(made[0]["read_timeout"], pve.ROOM_READ_TIMEOUT_SECONDS)

    def test_free_room_has_the_meaning_of_the_scan_figure(self):
        _, room, drives = self.room(_room_api(), None)

        self.assertEqual(room["lvm"], {"free": 1 * GIB, "type": "lvm"})
        self.assertEqual(room["dir"]["free"], 60 * GIB)
        self.assertEqual(room["thin"]["free"], 3 * GIB)
        self.assertNotIn("nfs", room)
        self.assertEqual(drives, {})

    def test_a_new_vm_is_measured_on_the_node_it_goes_to(self):
        fake = _room_api()

        node, _, _ = self.room(fake, None)

        self.assertEqual(node, "pve1")
        self.assertEqual([request.url.path for request in fake.requests], ["/api2/json/nodes/pve1/storage"])

    def test_a_vm_moved_since_the_backup_is_measured_on_the_node_it_runs_on_now_with_its_own_disks(self):
        node, room, drives = self.room(_room_api("pve2", unused=False), "103")

        self.assertEqual(node, "pve2")
        self.assertEqual(drives, {"scsi0": "lvm", "scsi1": "thin", "scsi2": ""})
        self.assertEqual(room["lvm"]["own"], 3 * GIB)
        self.assertEqual(room["thin"]["own"], 8 * GIB)
        self.assertEqual(room["dir"]["own"], 0)

    def test_a_storage_holding_a_volume_of_the_vm_without_a_size_has_no_known_own_room(self):
        _, room, _ = self.room(_room_api("pve2"), "103")

        self.assertIsNone(room["lvm"]["own"])
        self.assertEqual(room["thin"]["own"], 8 * GIB)

    def test_a_cloud_init_drive_of_the_vm_leaves_its_storage_unknown_too(self):
        fake = _room_api("pve2", unused=False)
        fake.routes[("GET", "/nodes/pve2/qemu/103/config")]["data"]["ide2"] = "thin:vm-103-cloudinit,media=cdrom"

        _, room, _ = self.room(fake, "103")

        self.assertIsNone(room["thin"]["own"])
        self.assertEqual(room["lvm"]["own"], 3 * GIB)

    def test_each_own_volume_counts_up_to_the_largest_extent_it_may_take(self):
        fake = _room_api("pve2", unused=False)
        config = fake.routes[("GET", "/nodes/pve2/qemu/103/config")]["data"]
        config["scsi0"] = "lvm:vm-103-disk-0,size=3073M"
        config["efidisk0"] = "lvm:vm-103-disk-2,efitype=4m,size=528K"

        _, room, _ = self.room(fake, "103")

        self.assertEqual(room["lvm"]["own"], 3 * GIB + 256 * 1024 * 1024)

    def test_a_drive_left_out_of_backups_or_of_another_vm_frees_nothing(self):
        fake = _room_api("pve2", unused=False)
        config = fake.routes[("GET", "/nodes/pve2/qemu/103/config")]["data"]
        config["scsi3"] = "lvm:vm-103-disk-5,backup=0,size=50G"
        config["scsi4"] = "lvm:vm-200-disk-0,size=20G"

        _, room, drives = self.room(fake, "103")

        self.assertEqual(room["lvm"]["own"], 3 * GIB)
        self.assertEqual((drives["scsi3"], drives["scsi4"]), ("lvm", "lvm"))

    def test_an_inactive_storage_is_left_to_the_storage_check(self):
        fake = _room_api()
        fake.routes[("GET", "/nodes/pve1/storage")]["data"].append(
            {"storage": "off", "type": "lvm", "total": 0, "used": 0, "active": 0}
        )

        _, room, _ = self.room(fake, None)

        self.assertNotIn("off", room)

    def test_a_vm_with_snapshots_leaves_every_storage_unknown(self):
        fake = _room_api("pve2", unused=False)
        fake.routes[("GET", "/nodes/pve2/qemu/103/config")]["data"]["parent"] = "before-upgrade"

        _, room, drives = self.room(fake, "103")

        self.assertIsNone(room["lvm"]["own"])
        self.assertIsNone(room["thin"]["own"])
        self.assertEqual(drives["scsi0"], "lvm")

    def test_a_vm_the_cluster_no_longer_has_is_measured_on_the_backup_node(self):
        node, room, drives = self.room(_room_api(None), "103")

        self.assertEqual((node, drives), ("pve1", {}))
        self.assertNotIn("own", room["lvm"])

    def test_an_unreachable_cluster_is_not_taken_for_a_missing_vm(self):
        fake = _room_api()
        fake.down = {"pve1"}

        with self.assertRaises(PveApiError):
            self.room(fake, "103")


ROOM = {
    "lvm": {"free": GIB // 2, "type": "lvm", "own": 3 * GIB},
    "thin": {"free": GIB // 2, "type": "lvmthin", "own": 6 * GIB},
}


class RoomShortfallTests(unittest.TestCase):
    def shortfalls(self, drives, disks, in_place=True):
        return pve.room_shortfalls(drives, disks, ROOM, in_place=in_place)

    def test_a_thick_storage_needs_the_full_disks_less_what_the_vm_frees_there(self):
        disks = {"scsi0": {"capacity_bytes": 3 * GIB, "data_bytes": GIB}, "scsi1": {"capacity_bytes": GIB}}

        short = self.shortfalls({"scsi0": "lvm", "scsi1": "lvm"}, disks)

        self.assertEqual(
            short,
            [{"storage": "lvm", "required_bytes": 4 * GIB, "free_bytes": GIB // 2, "freed_bytes": 3 * GIB}],
        )
        self.assertEqual(self.shortfalls({"scsi0": "lvm"}, disks), [])

    def test_a_storage_whose_own_room_is_unknown_is_not_refused_in_place(self):
        room = {"lvm": {"free": 0, "type": "lvm", "own": None}}

        self.assertEqual(pve.room_shortfalls({"scsi0": "lvm"}, {"scsi0": {"capacity_bytes": GIB}}, room, in_place=True), [])
        self.assertEqual(
            len(pve.room_shortfalls({"scsi0": "lvm"}, {"scsi0": {"capacity_bytes": GIB}}, room, in_place=False)), 1
        )

    def test_in_place_without_the_vms_configuration_nothing_is_refused(self):
        room = {"lvm": {"free": 0, "type": "lvm"}}

        self.assertEqual(pve.room_shortfalls({"scsi0": "lvm"}, {"scsi0": {"capacity_bytes": GIB}}, room, in_place=True), [])

    def test_a_new_vm_frees_nothing(self):
        short = self.shortfalls({"scsi0": "lvm"}, {"scsi0": {"capacity_bytes": GIB}}, in_place=False)

        self.assertEqual(short[0]["freed_bytes"], 0)

    def test_a_thin_storage_is_never_refused_however_little_room_it_shows(self):
        disks = {"scsi0": {"capacity_bytes": 40 * GIB, "data_bytes": 8 * GIB}}

        self.assertEqual(self.shortfalls({"scsi0": "thin"}, disks), [])
        self.assertEqual(self.shortfalls({"scsi0": "thin"}, disks, in_place=False), [])

    def test_a_physical_disk_an_unknown_storage_and_an_unknown_drive_take_no_room(self):
        disks = {"scsi0": {"capacity_bytes": 100 * GIB}}

        self.assertEqual(self.shortfalls({"scsi0": ""}, disks), [])
        self.assertEqual(self.shortfalls({"scsi0": "nfs"}, disks), [])
        self.assertEqual(self.shortfalls({"scsi9": "lvm"}, disks), [])

    def test_the_refusal_names_the_storage_the_node_and_every_figure(self):
        disks = {"scsi0": {"capacity_bytes": 4 * GIB}}

        self.assertEqual(
            pve.shortfall_text(self.shortfalls({"scsi0": "lvm"}, disks)[0], "n1"),
            "Datastore 'lvm' on node n1 does not have enough free space for the disks that land on it: 4.00 GiB "
            "required, 0.50 GiB free and 3.00 GiB that Proxmox VE frees when it removes the VM's own volumes there "
            "before it writes the restored ones",
        )
        self.assertEqual(
            pve.shortfall_text(self.shortfalls({"scsi0": "lvm"}, disks, False)[0], "n1"),
            "Datastore 'lvm' on node n1 does not have enough free space for the disks that land on it: 4.00 GiB "
            "required, 0.50 GiB free",
        )


if __name__ == "__main__":
    unittest.main()
