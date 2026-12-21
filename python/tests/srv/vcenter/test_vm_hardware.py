# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import types
import unittest
from unittest.mock import patch

from pyVmomi import vim

from python.srv.plugins.vcenter import (
    vcenter_hardware,
    vcenter_inplace,
    vcenter_replica,
)
from python.srv.plugins.vcenter.vcenter import VCenterNode
from python.srv.plugins.vcenter.vcenter_restore import (
    _report_hardware,
    _report_network_adapters,
)

D = vim.vm.device
_Datastore = type("FakeDatastore", (vim.Datastore,), {"name": "ds-01"})
GUEST = "windows2022srvNext_64Guest"


class _KeyManager(vim.encryption.CryptoManagerKmip):
    provider: object = None

    def GetDefaultKmsCluster(self, entity: object = None, defaultsToParent: bool = False) -> object:
        return self.provider


def _content(provider: str | None = "key-provider-1") -> object:
    manager = _KeyManager("CryptoManager")
    manager.provider = vim.encryption.KeyProviderId(id=provider) if provider else None
    return types.SimpleNamespace(cryptoManager=manager)


class _Browser:
    def __init__(self, cards: list[object] | None) -> None:
        self.cards = cards
        self.queries = 0

    def QueryConfigOptionEx(self, spec: object) -> object:
        self.queries += 1
        if self.cards is None:
            raise vim.fault.InvalidArgument()
        descriptor = types.SimpleNamespace(id=GUEST, supportedEthernetCard=self.cards)
        return types.SimpleNamespace(guestOSDescriptor=[descriptor])


WINDOWS_CARDS = [D.VirtualE1000e, D.VirtualSriovEthernetCard, D.VirtualVmxnet3]


def _nic(kind: type, key: int, mac: str, address_type: str = "assigned") -> object:
    return kind(
        key=key,
        macAddress=mac,
        addressType=address_type,
        deviceInfo=vim.Description(label=f"Network adapter {key - 3999}", summary="VM Network"),
        backing=D.VirtualEthernetCard.NetworkBackingInfo(deviceName="VM Network"),
        connectable=D.VirtualDevice.ConnectInfo(startConnected=True),
    )


def _source_vm(devices: list[object], *, cores: int = 2, auto: bool | None = None) -> object:
    hardware = types.SimpleNamespace(device=devices, numCoresPerSocket=cores)
    if auto is not None:
        hardware.autoCoresPerSocket = auto
    return types.SimpleNamespace(
        summary=types.SimpleNamespace(
            config=types.SimpleNamespace(name="win-01", guestFullName="Windows Server 2025", numCpu=4, memorySizeMB=4096),
            runtime=types.SimpleNamespace(powerState="poweredOff", host=types.SimpleNamespace(name="esx-01.local")),
        ),
        config=types.SimpleNamespace(instanceUuid="uuid-1", guestId=GUEST, firmware="efi", hardware=hardware, bootOptions=None),
    )


class _VmFolder:
    def __init__(self) -> None:
        self.configs: list[object] = []
        self.tpm_counts: list[int] = []

    def CreateVM_Task(self, *, config: object, pool: object, host: object) -> object:
        self.configs.append(config)
        self.tpm_counts.append(len(_devices(config, D.VirtualTPM)))
        return object()


def _shell_node(*, cards: list[object] | None = WINDOWS_CARDS, provider: str | None = "key-provider-1", service: str = "VirtualCenter"):
    node = VCenterNode("vc.local", "administrator", "secret")
    folder = _VmFolder()
    browser = _Browser(cards)
    host = types.SimpleNamespace(
        name="esx-01.local",
        datastore=[_Datastore("datastore-1")],
        parent=types.SimpleNamespace(resourcePool=object(), environmentBrowser=browser),
    )
    created = types.SimpleNamespace(_moId="vm-restore-001", config=types.SimpleNamespace(firmware="efi"))
    node._get_host = lambda host_name: host  # type: ignore[method-assign]
    node._get_vm = lambda vm_name: None  # type: ignore[method-assign]
    node._get_datacenter = lambda obj: types.SimpleNamespace(vmFolder=folder)  # type: ignore[method-assign]
    node._wait_for_task = lambda task, **_limits: created  # type: ignore[method-assign]
    node._find_network = lambda datacenter, host, name: vim.Network("network-7")  # type: ignore[method-assign]
    node.si = types.SimpleNamespace(RetrieveContent=lambda: _content(provider))
    node.get_service_type = lambda: service  # type: ignore[method-assign]
    return node, folder, browser


def _adapter(label: str, model: str | None = None, mac: str | None = None) -> dict[str, object]:
    adapter: dict[str, object] = {"label": label, "network": "VM Network", "connected": True}
    if model is not None:
        adapter["model"] = model
    if mac is not None:
        adapter["mac"] = mac
    return adapter


def _create(node: VCenterNode, metadata: dict[str, object], **options: object) -> dict[str, object]:
    return node.create_vm_shell(
        vm_name="win-01-restored",
        host_name="esx-01.local",
        datastore_name="ds-01",
        config_metadata={"firmware": "efi", "guest_id": GUEST, "num_cpu": 4, "memory_mb": 4096, **metadata},
        disk_layout=[],
        **options,
    )


def _devices(config: object, kind: type) -> list[object]:
    return [change.device for change in config.deviceChange if isinstance(change.device, kind)]


def _codes(result: dict[str, object]) -> list[str]:
    return [note["code"] for note in result["hardware_notes"]]


class HardwareRulesTests(unittest.TestCase):
    def test_every_adapter_class_is_named_by_its_own_model(self) -> None:
        for kind, name in (
            (D.VirtualVmxnet3Vrdma, "vmxnet3vrdma"),
            (D.VirtualVmxnet3, "vmxnet3"),
            (D.VirtualVmxnet2, "vmxnet2"),
            (D.VirtualVmxnet, "vmxnet"),
            (D.VirtualE1000e, "e1000e"),
            (D.VirtualE1000, "e1000"),
            (D.VirtualPCNet32, "pcnet32"),
            (D.VirtualSriovEthernetCard, "sriov"),
        ):
            with self.subTest(name=name):
                self.assertEqual(vcenter_hardware.nic_model(kind()), name)
                self.assertIsInstance(vcenter_hardware.new_nic(name), kind)
        self.assertIsNone(vcenter_hardware.nic_model(D.VirtualDisk()))

    def test_the_guest_os_list_of_adapters_is_read_from_the_target(self) -> None:
        self.assertEqual(vcenter_hardware.guest_nic_models(_Browser(WINDOWS_CARDS), GUEST), {"e1000e", "sriov", "vmxnet3"})
        self.assertIsNone(vcenter_hardware.guest_nic_models(_Browser(None), GUEST))
        self.assertIsNone(vcenter_hardware.guest_nic_models(None, GUEST))

    def test_a_model_is_kept_unless_the_target_cannot_have_it(self) -> None:
        offered = {"e1000e", "sriov", "vmxnet3"}
        cases = [
            ({}, offered, "vmxnet3", None),
            ({"model": "e1000e"}, offered, "e1000e", None),
            ({"model": "e1000e"}, None, "e1000e", None),
            ({"model": "e1000"}, offered, "vmxnet3", "which the target does not offer for guest OS"),
            ({"model": "sriov"}, offered, "vmxnet3", "physical function of the target host"),
            ({"model": "vmxnet3vrdma"}, None, "vmxnet3", "RDMA set up on the target host"),
            ({"model": "token-ring"}, offered, "vmxnet3", "a model this server does not know"),
        ]
        for adapter, supported, model, note in cases:
            with self.subTest(adapter=adapter, supported=supported):
                planned, text = vcenter_hardware.plan_nic_model({"label": "Network adapter 1", **adapter}, supported, GUEST)
                self.assertEqual(planned, model)
                if note is None:
                    self.assertIsNone(text)
                else:
                    self.assertIn(note, text or "")
                    self.assertTrue((text or "").endswith("it is restored as VMXNET3"))

    def test_mac_addresses_are_normalized(self) -> None:
        self.assertEqual(vcenter_hardware.normalized_mac("00-50-56-AB-CD-EF"), "00:50:56:ab:cd:ef")
        for value in (None, "", "00:50:56:ab:cd", "zz:50:56:ab:cd:ef", "0050.56ab.cdef"):
            self.assertIsNone(vcenter_hardware.normalized_mac(value))

    def test_only_addresses_esxi_powers_on_are_kept_as_manual(self) -> None:
        for mac in ("00:50:56:00:00:01", "00:50:56:3f:ff:ff", "00:50:56:80:12:34", "00:50:56:bf:ff:ff", "00:1c:14:00:00:01", "52:54:00:12:34:56"):
            with self.subTest(mac=mac):
                self.assertIsNone(vcenter_hardware.manual_mac_problem(mac))
        for mac, reason in (
            ("00:50:56:40:00:01", "reserved for other use"),
            ("00:50:56:c0:00:01", "reserved for other use"),
            ("00:0c:29:12:34:56", "ESXi hands it out itself"),
            ("00:05:69:12:34:56", "older VMware range"),
        ):
            with self.subTest(mac=mac):
                self.assertIn(reason, vcenter_hardware.manual_mac_problem(mac) or "")

    def test_cores_per_socket_fall_back_to_one_when_they_do_not_divide_the_vcpus(self) -> None:
        self.assertEqual(vcenter_hardware.plan_cores_per_socket(4, 2), (2, None))
        self.assertEqual(vcenter_hardware.plan_cores_per_socket(4, None), (None, None))
        cores, note = vcenter_hardware.plan_cores_per_socket(6, 4)
        self.assertEqual(cores, 1)
        self.assertIn("does not divide its 6 vCPU", note or "")

    def test_a_vtpm_needs_efi_vcenter_and_a_default_key_provider(self) -> None:
        self.assertIsNone(vcenter_hardware.tpm_obstacle(_content(), object(), "efi", True))
        self.assertIn("EFI firmware", vcenter_hardware.tpm_obstacle(_content(), object(), "bios", True) or "")
        self.assertIn("ESXi host directly", vcenter_hardware.tpm_obstacle(_content(), object(), "efi", False) or "")
        self.assertIn("no default key provider", vcenter_hardware.tpm_obstacle(_content(None), object(), "efi", True) or "")
        self.assertIn(
            "no default key provider",
            vcenter_hardware.tpm_obstacle(types.SimpleNamespace(cryptoManager=None), object(), "efi", True) or "",
        )


class RecordedHardwareTests(unittest.TestCase):
    def metadata(self, vm: object) -> dict[str, object]:
        node = VCenterNode("vc.local", "administrator", "secret")
        node._get_vm = lambda vm_name: vm  # type: ignore[method-assign]
        return node.get_vm_restore_metadata("win-01")

    def test_the_backup_records_models_mac_addresses_cores_per_socket_and_the_vtpm(self) -> None:
        devices = [
            _nic(D.VirtualE1000e, 4000, "00:50:56:AB:00:01"),
            _nic(D.VirtualVmxnet3, 4001, "00:50:56:01:00:0a", "manual"),
            D.VirtualTPM(key=11000),
        ]

        metadata = self.metadata(_source_vm(devices, cores=2, auto=False))

        self.assertEqual(
            [(item["model"], item["mac"], item["address_type"]) for item in metadata["network_adapters"]],
            [("e1000e", "00:50:56:ab:00:01", "assigned"), ("vmxnet3", "00:50:56:01:00:0a", "manual")],
        )
        self.assertEqual((metadata["cores_per_socket"], metadata["auto_cores_per_socket"], metadata["tpm_enabled"]), (2, False, True))

    def test_a_host_without_automatic_cores_per_socket_records_none_of_it(self) -> None:
        metadata = self.metadata(_source_vm([_nic(D.VirtualVmxnet3, 4000, "00:0c:29:12:34:56", "generated")], cores=1))

        self.assertNotIn("auto_cores_per_socket", metadata)
        self.assertEqual((metadata["cores_per_socket"], metadata["tpm_enabled"]), (1, False))
        self.assertEqual(metadata["network_adapters"][0]["address_type"], "generated")


class NewVmShellTests(unittest.TestCase):
    def test_models_are_recreated_and_mac_addresses_are_new_by_default(self) -> None:
        node, folder, _browser = _shell_node()

        result = _create(
            node,
            {"network_adapters": [_adapter("Network adapter 1", "e1000e", "00:50:56:01:00:01"), _adapter("Network adapter 2", "vmxnet3", "00:50:56:01:00:02")]},
        )

        nics = _devices(folder.configs[0], D.VirtualEthernetCard)
        self.assertEqual([type(nic) for nic in nics], [D.VirtualE1000e, D.VirtualVmxnet3])
        self.assertEqual([nic.addressType for nic in nics], ["generated", "generated"])
        self.assertEqual([(item["model"], item["mac"]) for item in result["network_adapters"]], [("e1000e", None), ("vmxnet3", None)])
        self.assertEqual(result["hardware_notes"], [])

    def test_a_model_the_guest_os_cannot_have_falls_back_to_vmxnet3_with_a_warning(self) -> None:
        node, folder, _browser = _shell_node()

        result = _create(node, {"network_adapters": [_adapter("Network adapter 1", "e1000", "00:50:56:01:00:01")]})

        self.assertIsInstance(_devices(folder.configs[0], D.VirtualEthernetCard)[0], D.VirtualVmxnet3)
        self.assertEqual(_codes(result), ["nic_model_not_kept"])
        self.assertIn("The restore point records Network adapter 1 as E1000, which", result["hardware_notes"][0]["message"])

    def test_kept_mac_addresses_are_manual_and_one_esxi_refuses_gets_a_new_one(self) -> None:
        node, folder, _browser = _shell_node()

        result = _create(
            node,
            {"network_adapters": [_adapter("Network adapter 1", "vmxnet3", "00:50:56:01:00:01"), _adapter("Network adapter 2", "vmxnet3", "00:0c:29:00:00:02")]},
            keep_mac_addresses=True,
        )

        nics = _devices(folder.configs[0], D.VirtualEthernetCard)
        self.assertEqual([(nic.addressType, nic.macAddress) for nic in nics], [("manual", "00:50:56:01:00:01"), ("generated", None)])
        self.assertEqual([item["mac"] for item in result["network_adapters"]], ["00:50:56:01:00:01", None])
        self.assertEqual(_codes(result), ["mac_address_not_kept"])
        self.assertIn("Network adapter 2 gets a new MAC address", result["hardware_notes"][0]["message"])

    def test_cores_per_socket_are_set_unless_the_source_chose_them_automatically(self) -> None:
        for metadata, expected, codes in (
            ({"cores_per_socket": 2}, 2, []),
            ({"cores_per_socket": 2, "auto_cores_per_socket": True}, None, []),
            ({"cores_per_socket": 3}, 1, ["cores_per_socket_not_kept"]),
            ({}, None, []),
        ):
            with self.subTest(metadata=metadata):
                node, folder, _browser = _shell_node()
                result = _create(node, metadata)
                self.assertEqual(folder.configs[0].numCoresPerSocket, expected)
                self.assertEqual(result["cores_per_socket"], expected)
                self.assertEqual(_codes(result), codes)

    def test_a_vtpm_is_added_when_vcenter_has_a_default_key_provider(self) -> None:
        node, folder, _browser = _shell_node()

        result = _create(node, {"tpm_enabled": True})

        self.assertEqual(len(_devices(folder.configs[0], D.VirtualTPM)), 1)
        self.assertTrue(result["tpm_added"])
        self.assertEqual(_codes(result), ["vtpm_new"])
        self.assertIn("BitLocker asks for the recovery key", result["hardware_notes"][0]["message"])

    def test_a_vtpm_that_cannot_be_added_is_left_out_with_the_reason(self) -> None:
        for options, reason in (
            ({"provider": None}, "no default key provider"),
            ({"service": "HostAgent"}, "ESXi host directly"),
        ):
            with self.subTest(reason=reason):
                node, folder, _browser = _shell_node(**options)
                result = _create(node, {"tpm_enabled": True})
                self.assertEqual(_devices(folder.configs[0], D.VirtualTPM), [])
                self.assertFalse(result["tpm_added"])
                self.assertEqual(_codes(result), ["vtpm_not_restored"])
                self.assertIn(reason, result["hardware_notes"][0]["message"])

    def test_a_vm_vcenter_will_not_create_with_a_vtpm_is_created_without_one(self) -> None:
        node, folder, _browser = _shell_node()
        created = types.SimpleNamespace(_moId="vm-restore-001", config=types.SimpleNamespace(firmware="efi"))
        answers = [RuntimeError("Permission to perform this operation was denied"), created]

        def wait(task: object, **_limits) -> object:
            answer = answers.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return answer

        node._wait_for_task = wait  # type: ignore[method-assign]
        with self.assertLogs("python.srv.plugins.vcenter.vcenter", "WARNING"):
            result = _create(node, {"tpm_enabled": True})

        self.assertEqual(folder.tpm_counts, [1, 0])
        self.assertFalse(result["tpm_added"])
        self.assertEqual(_codes(result), ["vtpm_not_restored"])
        self.assertIn("vCenter did not create the VM with one (Permission to perform", result["hardware_notes"][0]["message"])

    def test_a_vm_left_by_a_failed_creation_is_not_created_again(self) -> None:
        node, folder, _browser = _shell_node()
        node._wait_for_task = lambda task, **_limits: (_ for _ in ()).throw(RuntimeError("busy"))  # type: ignore[method-assign]
        lookups = iter([None, object()])
        node._get_vm = lambda vm_name: next(lookups)  # type: ignore[method-assign]

        with self.assertRaises(RuntimeError) as caught:
            _create(node, {"tpm_enabled": True})

        self.assertEqual(len(folder.configs), 1)
        self.assertEqual(getattr(caught.exception, "created_vm_name", None), "win-01-restored")

    def test_a_shell_made_without_a_vtpm_says_nothing_about_it(self) -> None:
        node, folder, _browser = _shell_node()

        result = _create(node, {"tpm_enabled": True}, add_tpm=False)

        self.assertEqual((_devices(folder.configs[0], D.VirtualTPM), result["hardware_notes"]), ([], []))

    def test_an_older_point_is_restored_as_before(self) -> None:
        node, folder, browser = _shell_node()

        result = _create(node, {"network_adapters": [_adapter("Network adapter 1")]}, keep_mac_addresses=True)

        config = folder.configs[0]
        [nic] = _devices(config, D.VirtualEthernetCard)
        self.assertEqual((type(nic), nic.addressType), (D.VirtualVmxnet3, "generated"))
        self.assertIsNone(config.numCoresPerSocket)
        self.assertEqual(_devices(config, D.VirtualTPM), [])
        self.assertEqual((result["hardware_notes"], browser.queries), ([], 0))
        self.assertEqual(result["network_adapters"][0]["model"], None)


class SessionLogTests(unittest.TestCase):
    def events(self, vm_config: dict[str, object], created: dict[str, object], **options: object) -> list[dict[str, object]]:
        events: list[dict[str, object]] = []
        _report_hardware(events.append, vm_config, created, **options)
        return events

    def test_an_older_point_says_what_it_does_not_record(self) -> None:
        old = {"num_cpu": 2, "network_adapters": [{"label": "Network adapter 1", "network": "VM Network"}]}

        [event] = self.events(old, {})
        self.assertIn("does not record the network adapter models (they are restored as VMXNET3); the MAC addresses", event["message"])
        self.assertIn("whether the VM had a vTPM (it is restored without one)", event["message"])

        [event] = self.events(old, {"hardware_notes": [{"code": "x", "message": "ignored in place"}]}, in_place=True)
        self.assertIn("the cores per socket (the VM keeps its own)", event["message"])

    def test_hardware_notes_are_session_warnings(self) -> None:
        recorded = {
            "num_cpu": 4,
            "cores_per_socket": 2,
            "tpm_enabled": True,
            "cdrom_drives": [],
            "network_adapters": [{"label": "a", "model": "vmxnet3", "mac": "00:50:56:01:00:01"}],
        }
        created = {"cores_per_socket": 2, "hardware_notes": [{"code": "vtpm_new", "message": vcenter_hardware.TPM_ADDED}]}

        with self.assertLogs("python.srv.plugins.vcenter.vcenter_restore", "WARNING"):
            events = self.events(recorded, created)

        self.assertEqual(events[0]["message"], "4 vCPU at 2 cores per socket, as it was backed up")
        self.assertEqual(events[1]["warning"], {"code": "vtpm_new", "message": vcenter_hardware.TPM_ADDED})

    def test_each_adapter_line_names_its_model_and_kept_mac_address(self) -> None:
        events: list[dict[str, object]] = []
        _report_network_adapters(
            events.append,
            [
                {"label": "Network adapter 1", "network": "VM Network", "attached": True, "connected": True, "model": "e1000e", "mac": "00:50:56:01:00:01"},
                {"label": "Network adapter 2", "network": "VM Network", "attached": True, "connected": True, "model": None, "mac": None},
            ],
            "esx-01.local",
        )

        messages = [event["message"] for event in events]
        self.assertIn("Network adapter 1 restored as E1000E on network VM Network, MAC address 00:50:56:01:00:01 kept", messages)
        self.assertIn("Network adapter 2 restored on network VM Network", messages)


def _cdrom(key: int, controller_key: int, unit: int, guest_control: bool = False) -> object:
    return D.VirtualCdrom(
        key=key,
        controllerKey=controller_key,
        unitNumber=unit,
        deviceInfo=vim.Description(label=f"CD/DVD drive {key - 15999}", summary="Remote device"),
        connectable=D.VirtualDevice.ConnectInfo(allowGuestControl=guest_control),
    )


def _settings_vm() -> object:
    nic = _nic(D.VirtualVmxnet3, 4000, "00:50:56:01:00:01")
    nic.connectable.allowGuestControl = False
    devices = [
        D.VirtualAHCIController(key=15000, busNumber=0),
        D.VirtualIDEController(key=200, busNumber=0),
        _cdrom(16000, 15000, 0),
        _cdrom(16001, 200, 1, guest_control=True),
        D.VirtualVideoCard(key=500, videoRamSizeInKB=8192, numDisplays=1, useAutoDetect=False, enable3DSupport=False, use3dRenderer="automatic", graphicsMemorySizeInKB=262144),
        nic,
    ]
    vm = _source_vm(devices)
    vm.config.maxMksConnections = -1
    vm.config.latencySensitivity = vim.LatencySensitivity(level="normal")
    vm.config.cpuHotAddEnabled = False
    vm.config.cpuHotRemoveEnabled = False
    vm.config.memoryHotAddEnabled = True
    return vm


def _answer_with(node: VCenterNode, answers: list[object]) -> None:
    def wait(task: object, **_limits) -> object:
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    node._wait_for_task = wait  # type: ignore[method-assign]


SETTINGS = {
    "cdrom_drives": [
        {"label": "CD/DVD drive 1", "controller_type": "sata", "controller_bus": 0, "unit_number": 0, "allow_guest_control": False},
        {"label": "CD/DVD drive 2", "controller_type": "ide", "controller_bus": 0, "unit_number": 1, "allow_guest_control": True},
    ],
    "video_card": {"ram_kb": 8192, "displays": 1, "auto_detect": False, "enable_3d": False, "renderer_3d": "automatic", "graphics_memory_kb": 262144},
    "max_mks_connections": -1,
    "latency_sensitivity": "normal",
    "cpu_hot_add": False,
    "cpu_hot_remove": False,
    "memory_hot_add": True,
}


class VmSettingsTests(unittest.TestCase):
    def test_the_backup_records_cd_dvd_drives_video_card_and_vm_settings(self) -> None:
        node = VCenterNode("vc.local", "administrator", "secret")
        node._get_vm = lambda vm_name: _settings_vm()  # type: ignore[method-assign]

        metadata = node.get_vm_restore_metadata("win-01")

        self.assertEqual({key: metadata[key] for key in SETTINGS}, SETTINGS)
        self.assertFalse(metadata["network_adapters"][0]["allow_guest_control"])

    def test_a_vm_without_cd_dvd_drives_or_settings_records_them_as_empty(self) -> None:
        settings = vcenter_hardware.recorded_vm_settings(types.SimpleNamespace(hardware=types.SimpleNamespace(device=[])))

        self.assertEqual(settings["cdrom_drives"], [])
        self.assertIsNone(settings["video_card"])
        self.assertEqual([settings[name] for name in ("max_mks_connections", "latency_sensitivity", "memory_hot_add")], [None, None, None])

    def test_the_new_vm_gets_the_recorded_drives_video_card_and_settings(self) -> None:
        node, folder, _browser = _shell_node()
        adapter = {**_adapter("Network adapter 1", "vmxnet3"), "allow_guest_control": False}

        result = _create(node, {**SETTINGS, "network_adapters": [adapter]})

        config = folder.configs[0]
        sata, ide = _devices(config, D.VirtualCdrom)
        [controller] = _devices(config, D.VirtualAHCIController)
        self.assertEqual((sata.controllerKey, sata.unitNumber, sata.connectable.allowGuestControl), (controller.key, 0, False))
        self.assertEqual((ide.controllerKey, ide.unitNumber, ide.connectable.allowGuestControl), (200, 1, True))
        self.assertFalse(sata.connectable.startConnected)
        self.assertIsInstance(sata.backing, D.VirtualCdrom.RemotePassthroughBackingInfo)
        [video] = _devices(config, D.VirtualVideoCard)
        self.assertEqual((video.key, video.videoRamSizeInKB, video.graphicsMemorySizeInKB), (500, 8192, 262144))
        self.assertEqual((config.maxMksConnections, config.latencySensitivity.level), (-1, "normal"))
        self.assertEqual((config.cpuHotAddEnabled, config.cpuHotRemoveEnabled, config.memoryHotAddEnabled), (False, False, True))
        self.assertFalse(_devices(config, D.VirtualEthernetCard)[0].connectable.allowGuestControl)
        self.assertEqual(result["cdrom_drives"], [{"label": "CD/DVD drive 1", "controller": "SATA 0:0"}, {"label": "CD/DVD drive 2", "controller": "IDE 0:1"}])
        self.assertEqual(result["hardware_notes"], [])

    def test_a_drive_shares_the_controller_of_a_disk_but_not_its_slot(self) -> None:
        keys = {("sata", 0): -101}
        drives = [
            {"label": "CD/DVD drive 1", "controller_type": "sata", "controller_bus": 0, "unit_number": 1},
            {"label": "CD/DVD drive 2", "controller_type": "sata", "controller_bus": 0, "unit_number": 0},
        ]

        specs, planned, notes = vcenter_hardware.plan_cdrom_drives(drives, keys, {("sata", 0, 0)})

        self.assertEqual([type(spec.device) for spec in specs], [D.VirtualCdrom])
        self.assertEqual(specs[0].device.controllerKey, -101)
        self.assertEqual(planned, [{"label": "CD/DVD drive 1", "controller": "SATA 0:1"}])
        self.assertEqual(notes, ["CD/DVD drive 2 was at SATA 0:0, where the restored VM has a disk: the VM has no such drive"])

    def test_a_drive_a_restore_cannot_place_is_a_note(self) -> None:
        drives = [
            {"label": "CD/DVD drive 1", "controller_type": "VirtualNVMEController", "controller_bus": 0, "unit_number": 0},
            {"label": "CD/DVD drive 2", "controller_type": "ide", "controller_bus": 2, "unit_number": 0},
            {"label": "CD/DVD drive 3", "controller_type": "sata", "controller_bus": 0, "unit_number": None},
        ]

        specs, planned, notes = vcenter_hardware.plan_cdrom_drives(drives, {}, set())

        self.assertEqual((specs, planned), ([], []))
        self.assertEqual(len(notes), 3)
        self.assertIn("VirtualNVMEController controller, which a restore does not recreate", notes[0])
        self.assertIn("recorded at IDE 2:0, which a VM cannot have", notes[1])

    def test_a_latency_sensitivity_that_needs_reservations_is_left_at_the_default(self) -> None:
        node, folder, _browser = _shell_node()

        result = _create(node, {"latency_sensitivity": "high", "memory_hot_add": True})

        self.assertIsNone(folder.configs[0].latencySensitivity)
        self.assertTrue(folder.configs[0].memoryHotAddEnabled)
        self.assertEqual(_codes(result), ["latency_sensitivity_not_kept"])
        self.assertIn("latency sensitivity was high; the restored VM has the default (normal)", result["hardware_notes"][0]["message"])

    def test_a_vm_vcenter_will_not_create_with_the_settings_is_created_with_its_defaults(self) -> None:
        node, folder, _browser = _shell_node()
        created = types.SimpleNamespace(_moId="vm-restore-001", config=types.SimpleNamespace(firmware="efi"))
        _answer_with(node, [RuntimeError("Invalid configuration for device '5'"), created])

        with self.assertLogs("python.srv.plugins.vcenter.vcenter", "WARNING"):
            result = _create(node, SETTINGS)

        first, second = folder.configs
        self.assertIs(first, second)
        self.assertEqual(_devices(second, D.VirtualCdrom) + _devices(second, D.VirtualVideoCard), [])
        self.assertIsNone(second.maxMksConnections)
        self.assertIsNone(second.memoryHotAddEnabled)
        self.assertEqual(result["cdrom_drives"], [])
        self.assertEqual(_codes(result), ["vm_settings_not_kept"])
        self.assertIn("(Invalid configuration for device '5'): the VM has vCenter's defaults", result["hardware_notes"][0]["message"])

    def test_the_settings_are_given_up_before_the_vtpm(self) -> None:
        for refusals, tpm_counts, codes in (
            (1, [1, 1], ["vm_settings_not_kept", "vtpm_new"]),
            (2, [1, 1, 0], ["vtpm_not_restored"]),
            (3, [1, 1, 0, 0], ["vtpm_not_restored", "vm_settings_not_kept"]),
        ):
            with self.subTest(refusals=refusals):
                node, folder, _browser = _shell_node()
                created = types.SimpleNamespace(_moId="vm-restore-001", config=types.SimpleNamespace(firmware="efi"))
                _answer_with(node, [RuntimeError("refused")] * refusals + [created])
                with self.assertLogs("python.srv.plugins.vcenter.vcenter", "WARNING"):
                    result = _create(node, {**SETTINGS, "tpm_enabled": True})
                self.assertEqual(folder.tpm_counts, tpm_counts)
                self.assertEqual(_codes(result), codes)
                self.assertEqual(bool(result["cdrom_drives"]), "vm_settings_not_kept" not in codes)

    def test_the_last_refusal_fails_the_restore(self) -> None:
        node, folder, _browser = _shell_node()
        node._wait_for_task = lambda task, **_limits: (_ for _ in ()).throw(RuntimeError("busy"))  # type: ignore[method-assign]

        with self.assertLogs("python.srv.plugins.vcenter.vcenter", "WARNING"), self.assertRaises(RuntimeError):
            _create(node, SETTINGS)

        self.assertEqual(len(folder.configs), 2)

    def test_the_session_names_each_drive_and_what_an_older_point_lacks(self) -> None:
        recorded = {"num_cpu": 2, "cores_per_socket": 1, "tpm_enabled": False, **SETTINGS}
        events: list[dict[str, object]] = []
        _report_hardware(events.append, recorded, {"cdrom_drives": [{"label": "CD/DVD drive 1", "controller": "SATA 0:0"}]})

        self.assertEqual([event["message"] for event in events][-1], "CD/DVD drive 1 on SATA 0:0, empty: the backup holds no media")
        self.assertFalse(any("does not record" in str(event["message"]) for event in events))

        older = {"num_cpu": 2, "cores_per_socket": 1, "tpm_enabled": False}
        for in_place, ending in ((False, "(the VM gets vCenter's defaults)"), (True, "(the VM keeps its own)")):
            events = []
            _report_hardware(events.append, older, {}, in_place=in_place)
            self.assertIn(f"CPU and memory hot plug and the adapters' guest control {ending}", events[0]["message"])


class _ConfigVm:
    def __init__(self, devices: list[object], firmware: str = "efi") -> None:
        self._moId = "vm-104"
        self.name = "app-01"
        self.config = types.SimpleNamespace(hardware=types.SimpleNamespace(device=devices), firmware=firmware, guestId=GUEST)
        self.runtime = types.SimpleNamespace(host=types.SimpleNamespace(parent=object()))
        self.environmentBrowser = _Browser(WINDOWS_CARDS)
        self.specs: list[object] = []

    def ReconfigVM_Task(self, spec: object) -> object:
        self.specs.append(spec)
        return object()


class InPlaceTests(unittest.TestCase):
    def run_config(self, current: dict, wanted: dict) -> tuple[list[str], list[str], list[dict]]:
        applied: list[dict] = []
        vm = _ConfigVm(getattr(self, "vm_devices", []))
        node = types.SimpleNamespace(host="vc.example.test", apply_boot_order=lambda *args, **kwargs: [], _get_vm_by_moref=lambda vm_id: vm, _wait_for_task=lambda task, **_limits: task)
        with (
            patch.object(vcenter_replica, "read_config", return_value=current),
            patch.object(vcenter_replica, "networks", return_value={"VM Network"}),
            patch.object(vcenter_replica, "apply_config", side_effect=lambda node, state, hardware, **plan: applied.append({"hardware": hardware, **plan}) or []),
        ):
            messages, warnings = vcenter_inplace.settle_config(node, "vm-104", "app-01", wanted, "p1")
        return messages, warnings, applied

    def test_cores_per_socket_go_back_to_the_point(self) -> None:
        current = {"num_cpu": 4, "cores_per_socket": 1, "memory_mb": 2048, "firmware": "efi", "network_adapters": []}

        messages, warnings, applied = self.run_config(current, {**current, "cores_per_socket": 2})
        self.assertEqual((applied[0]["hardware"], messages, warnings), ({"cores_per_socket": 2}, ["2 cores per socket (was 1)"], []))

        for wanted in ({**current, "cores_per_socket": 2, "auto_cores_per_socket": True}, {**current, "cores_per_socket": None}):
            self.assertEqual(self.run_config(current, wanted), ([], [], []))

    def test_an_added_adapter_gets_its_model_and_the_kept_mac_address(self) -> None:
        current = {"num_cpu": 2, "memory_mb": 2048, "firmware": "efi", "network_adapters": []}
        wanted = {
            **current,
            "keep_mac_addresses": True,
            "network_adapters": [
                _adapter("Network adapter 1", "e1000e", "00:50:56:01:00:01"),
                _adapter("Network adapter 2", "e1000", "00:50:56:c0:00:02"),
            ],
        }

        messages, warnings, applied = self.run_config(current, wanted)

        self.assertEqual([(item["model"], item["manual_mac"]) for item in applied[0]["add"]], [("e1000e", "00:50:56:01:00:01"), ("vmxnet3", None)])
        self.assertEqual(
            messages,
            ["Network adapter 1 added as E1000E on VM Network, MAC address 00:50:56:01:00:01", "Network adapter 2 added as VMXNET3 on VM Network"],
        )
        self.assertEqual(len(warnings), 2)
        self.assertIn("which the target does not offer", warnings[0])
        self.assertIn("Network adapter 2 gets a new MAC address", warnings[1])

    def test_a_mac_address_another_adapter_has_is_not_given_twice(self) -> None:
        current = {"num_cpu": 2, "memory_mb": 2048, "firmware": "efi", "network_adapters": [{"id": "4000", "label": "Network adapter 7", "network": "VM Network", "connected": True}]}
        wanted = {
            **current,
            "keep_mac_addresses": True,
            "network_adapters": [_adapter("Network adapter 7", "vmxnet3", "00:50:56:01:00:07"), _adapter("Network adapter 8", "vmxnet3", "00:50:56:01:00:01")],
        }
        self.vm_devices = [_nic(D.VirtualVmxnet3, 4000, "00:50:56:01:00:01")]

        _messages, warnings, applied = self.run_config(current, wanted)

        self.assertIsNone(applied[0]["add"][0]["manual_mac"])
        self.assertEqual(warnings, ["Network adapter 8 gets a new MAC address: another adapter of app-01 already has 00:50:56:01:00:01"])

    def test_without_the_option_an_added_adapter_gets_a_new_mac_address(self) -> None:
        current = {"num_cpu": 2, "memory_mb": 2048, "firmware": "efi", "network_adapters": []}

        _messages, _warnings, applied = self.run_config(current, {**current, "network_adapters": [_adapter("Network adapter 1", "vmxnet3", "00:50:56:01:00:01")]})

        self.assertIsNone(applied[0]["add"][0]["manual_mac"])

    def tpm_node(self, vm: _ConfigVm, *, provider: str | None = "key-provider-1", fail: Exception | None = None) -> object:
        def wait(task: object, **_limits) -> object:
            if fail is not None:
                raise fail
            return task

        return types.SimpleNamespace(
            _get_vm_by_moref=lambda vm_id: vm,
            si=types.SimpleNamespace(RetrieveContent=lambda: _content(provider)),
            get_service_type=lambda: "VirtualCenter",
            _wait_for_task=wait,
        )

    def test_a_missing_vtpm_is_added_after_the_disks_are_switched(self) -> None:
        vm = _ConfigVm([])

        messages, notes = vcenter_inplace.add_missing_tpm(self.tpm_node(vm), "vm-104", "app-01", {"tpm_enabled": True})

        self.assertEqual((messages, notes), (["a vTPM added"], [vcenter_hardware.TPM_ADDED]))
        self.assertIsInstance(vm.specs[0].deviceChange[0].device, D.VirtualTPM)

    def test_a_vtpm_is_left_alone_when_it_is_there_or_not_wanted(self) -> None:
        for vm, wanted in ((_ConfigVm([D.VirtualTPM(key=11000)]), {"tpm_enabled": True}), (_ConfigVm([]), {"tpm_enabled": False}), (_ConfigVm([]), {})):
            self.assertEqual(vcenter_inplace.add_missing_tpm(self.tpm_node(vm), "vm-104", "app-01", wanted), ([], []))
            self.assertEqual(vm.specs, [])

    def test_a_vtpm_that_cannot_be_added_is_a_note(self) -> None:
        vm = _ConfigVm([], firmware="bios")
        messages, notes = vcenter_inplace.add_missing_tpm(self.tpm_node(vm), "vm-104", "app-01", {"tpm_enabled": True})
        self.assertEqual(messages, [])
        self.assertIn("app-01 has none and gets none: a vTPM needs EFI firmware", notes[0])

        vm = _ConfigVm([])
        node = self.tpm_node(vm)
        node.si = types.SimpleNamespace(RetrieveContent=lambda: (_ for _ in ()).throw(ConnectionResetError("reset by peer")))
        with self.assertLogs(vcenter_inplace.logger, "WARNING"):
            messages, notes = vcenter_inplace.add_missing_tpm(node, "vm-104", "app-01", {"tpm_enabled": True})
        self.assertEqual((messages, vm.specs), ([], []))
        self.assertIn("adding one failed (reset by peer)", notes[0])

        vm = _ConfigVm([])
        failure = vim.fault.InvalidState(msg="snapshots")
        with self.assertLogs(vcenter_inplace.logger, "WARNING"):
            messages, notes = vcenter_inplace.add_missing_tpm(self.tpm_node(vm, fail=failure), "vm-104", "app-01", {"tpm_enabled": True})
        self.assertEqual(messages, [])
        self.assertIn("adding one failed", notes[0])


class ReplicaTests(unittest.TestCase):
    def test_a_replica_gets_cores_per_socket_and_added_adapters_their_model(self) -> None:
        vm = _ConfigVm([])
        vm.config.hardware.numCPU = 4
        backing = vim.vm.device.VirtualEthernetCard.NetworkBackingInfo(deviceName="dr-lan", network=vim.Network("network-1"))
        node = types.SimpleNamespace(
            host="vc.example.test",
            _get_vm_by_moref=lambda vm_id: vm,
            _wait_for_task=lambda task, **_limits: task,
        )
        item = {"label": "Network adapter 1", "network": "dr-lan", "source_network": "lan", "connected": True, "vlan_id": 0, "legacy": False}
        with (
            patch.object(vcenter_replica, "_host_and_datacenter", return_value=(object(), object())),
            patch.object(vcenter_replica, "_backing", return_value=backing),
            self.assertLogs(vcenter_replica.logger, "WARNING") as logs,
        ):
            vcenter_replica.apply_config(
                node,
                {"vm_id": "vm-104", "name": "app-01-replica"},
                {"cores_per_socket": 2},
                remove=[],
                change=[],
                add=[{**item, "model": "e1000e"}, {**item, "label": "Network adapter 2", "model": "sriov"}],
            )

        spec = vm.specs[0]
        self.assertEqual(spec.numCoresPerSocket, 2)
        nics = [change.device for change in spec.deviceChange]
        self.assertEqual([type(nic) for nic in nics], [D.VirtualE1000e, D.VirtualVmxnet3])
        self.assertEqual([nic.addressType for nic in nics], ["generated", "generated"])
        self.assertIn("records Network adapter 2 as SR-IOV", logs.output[0])

    def test_a_replica_without_the_source_vtpm_is_named_once(self) -> None:
        self.assertEqual(vcenter_replica.unsynced({"tpm_enabled": False}, {"tpm_enabled": True}), ["it has no vTPM (the source VM has one)"])
        self.assertEqual(vcenter_replica.unsynced({"tpm_enabled": False}, {"tpm_enabled": False}), [])
        self.assertEqual(vcenter_replica.unsynced({"tpm_enabled": False}, {}), [])


if __name__ == "__main__":
    unittest.main()
