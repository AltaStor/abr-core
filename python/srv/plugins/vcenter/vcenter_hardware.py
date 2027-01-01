# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

from typing import Any

from pyVmomi import vim, vmodl

from .. import guest_network

DEFAULT_NIC_MODEL = "vmxnet3"

NIC_MODELS: tuple[tuple[str, Any, str], ...] = (
    ("vmxnet3vrdma", vim.vm.device.VirtualVmxnet3Vrdma, "PVRDMA"),
    ("vmxnet3", vim.vm.device.VirtualVmxnet3, "VMXNET3"),
    ("vmxnet2", vim.vm.device.VirtualVmxnet2, "VMXNET2"),
    ("vmxnet", vim.vm.device.VirtualVmxnet, "VMXNET"),
    ("e1000e", vim.vm.device.VirtualE1000e, "E1000E"),
    ("e1000", vim.vm.device.VirtualE1000, "E1000"),
    ("pcnet32", vim.vm.device.VirtualPCNet32, "PCNet32"),
    ("sriov", vim.vm.device.VirtualSriovEthernetCard, "SR-IOV"),
)

NEEDS_TARGET_SETUP = {
    "sriov": "an SR-IOV adapter needs a physical function of the target host, which a restore does not choose",
    "vmxnet3vrdma": "a PVRDMA adapter needs RDMA set up on the target host and network, which a restore does not do",
}

MAC_ADDRESS_TYPES = ("manual", "generated", "assigned")
VMWARE_OUI = "00:50:56"
VMWARE_MANUAL_RANGES = ((0x00, 0x3F), (0x80, 0xBF))
RESERVED_OUIS = {
    "00:0c:29": "ESXi hands it out itself",
    "00:05:69": "it belongs to an older VMware range",
}


def nic_model(device: Any) -> str | None:
    for name, kind, _label in NIC_MODELS:
        if isinstance(device, kind):
            return name
    return None


def nic_model_label(model: Any) -> str:
    for name, _kind, label in NIC_MODELS:
        if name == model:
            return label
    return str(model or DEFAULT_NIC_MODEL)


def _nic_class(model: str) -> Any:
    return next(kind for name, kind, _label in NIC_MODELS if name == model)


def guest_nic_models(environment_browser: Any, guest_id: str, hardware_version: str | None = None) -> set[str] | None:
    try:
        spec = vim.EnvironmentBrowser.ConfigOptionQuerySpec(guestId=[guest_id], **({"key": hardware_version} if hardware_version else {}))
        option = environment_browser.QueryConfigOptionEx(spec)
    except (vmodl.MethodFault, AttributeError, OSError):
        return None
    for descriptor in getattr(option, "guestOSDescriptor", None) or []:
        if str(getattr(descriptor, "id", "")) != guest_id:
            continue
        cards = [getattr(card, "_wsdlName", str(card)) for card in getattr(descriptor, "supportedEthernetCard", None) or []]
        return {name for name, kind, _label in NIC_MODELS if kind._wsdlName in cards}
    return None


def plan_nic_model(adapter: dict[str, Any], supported: set[str] | None, guest_id: str) -> tuple[str, str | None]:
    recorded = str(adapter.get("model") or "").strip().lower()
    if not recorded:
        return DEFAULT_NIC_MODEL, None
    label = str(adapter.get("label") or "Network adapter")
    known = {name for name, _kind, _label in NIC_MODELS}
    if recorded not in known:
        return DEFAULT_NIC_MODEL, f"The restore point records {label} as {recorded}, a model this server does not know; it is restored as VMXNET3"
    if recorded in NEEDS_TARGET_SETUP:
        return DEFAULT_NIC_MODEL, f"The restore point records {label} as {nic_model_label(recorded)}, but {NEEDS_TARGET_SETUP[recorded]}; it is restored as VMXNET3"
    if supported is not None and recorded not in supported and recorded != DEFAULT_NIC_MODEL:
        return DEFAULT_NIC_MODEL, (
            f"The restore point records {label} as {nic_model_label(recorded)}, which the target does not offer for guest OS {guest_id}; "
            "it is restored as VMXNET3"
        )
    return recorded, None


def new_nic(model: str) -> Any:
    return _nic_class(model)()


def reported_guest_network(vm: Any) -> dict[str, Any]:
    """The guest's network as VMware Tools report it, under the labels of the VM's adapters.

    Tools in a Windows guest tell whether an address came from a DHCP server and the DNS servers of each interface.
    Those in a Linux guest tell neither, only the DNS servers of the whole guest.
    """
    runtime = getattr(getattr(vm, "summary", None), "runtime", None)
    if str(getattr(runtime, "powerState", "")) != "poweredOn":
        return guest_network.report([], guest_network.VM_NOT_RUNNING)
    try:
        guest = getattr(vm, "guest", None)
        nics = list(getattr(guest, "net", None) or [])
        stacks = list(getattr(guest, "ipStack", None) or [])
        tools_running = getattr(guest, "toolsRunningStatus", None) == "guestToolsRunning"
    except (vmodl.MethodFault, OSError):
        return guest_network.report([], guest_network.NO_ANSWER)
    devices = getattr(getattr(getattr(vm, "config", None), "hardware", None), "device", None) or []
    cards = {device.key: device for device in devices if isinstance(device, vim.vm.device.VirtualEthernetCard)}
    gateways: dict[str, list[str]] = {}
    dns_servers: list[str] = []
    for stack in stacks:
        dns_servers += getattr(getattr(stack, "dnsConfig", None), "ipAddress", None) or []
        for route in getattr(getattr(stack, "ipRouteConfig", None), "ipRoute", None) or []:
            gateway = getattr(route, "gateway", None)
            if route.prefixLength == 0 and getattr(gateway, "ipAddress", None):
                # A route names its interface by its place in the list of interfaces.
                gateways.setdefault(str(gateway.device), []).append(gateway.ipAddress)
    found = []
    for position, nic in enumerate(nics):
        card = cards.get(getattr(nic, "deviceConfigId", None))
        if card is None:
            continue
        ip_config, dns = getattr(nic, "ipConfig", None), getattr(nic, "dnsConfig", None)
        ipv4 = getattr(getattr(ip_config, "dhcp", None), "ipv4", None)
        found.append(
            guest_network.interface(
                adapter=str(getattr(card.deviceInfo, "label", "") or ""),
                mac=getattr(card, "macAddress", None),
                dhcp=bool(ipv4.enable) if ipv4 is not None else None,
                addresses=[(item.ipAddress, item.prefixLength) for item in getattr(ip_config, "ipAddress", None) or []],
                gateways=gateways.get(str(position), []) if stacks else None,
                dns_servers=list(dns.ipAddress or []) if dns is not None else None,
            )
        )
    return guest_network.report(
        found, None if tools_running else guest_network.TOOLS_NOT_RUNNING, dns_servers=dns_servers if stacks else None
    )


def normalized_mac(value: Any) -> str | None:
    text = str(value or "").strip().lower().replace("-", ":")
    parts = text.split(":")
    if len(parts) != 6 or not all(len(part) == 2 and all(ch in "0123456789abcdef" for ch in part) for part in parts):
        return None
    return text


def manual_mac_problem(mac: str) -> str | None:
    oui = mac[:8]
    if oui in RESERVED_OUIS:
        return f"ESXi does not power on a VM with {mac} as a manual address, since {RESERVED_OUIS[oui]}"
    if oui != VMWARE_OUI:
        return None
    fourth = int(mac.split(":")[3], 16)
    if any(low <= fourth <= high for low, high in VMWARE_MANUAL_RANGES):
        return None
    return (
        f"ESXi does not power on a VM with {mac} as a manual address, since it lies in a VMware range reserved for "
        "other use (00:50:56:40-7F and 00:50:56:C0-FF)"
    )


def plan_cores_per_socket(num_cpu: Any, cores_per_socket: Any) -> tuple[int | None, str | None]:
    try:
        cpus, cores = int(num_cpu or 0), int(cores_per_socket or 0)
    except (TypeError, ValueError):
        return None, None
    if cores <= 0 or cpus <= 0:
        return None, None
    if cpus % cores:
        return 1, (
            f"the restore point records {cores} cores per socket, which does not divide its {cpus} vCPU; "
            "the VM gets one core per socket"
        )
    return cores, None


def new_tpm_spec() -> Any:
    return vim.vm.device.VirtualDeviceSpec(
        operation=vim.vm.device.VirtualDeviceSpec.Operation.add,
        device=vim.vm.device.VirtualTPM(key=-900),
    )


def has_tpm(devices: Any) -> bool:
    return any(isinstance(device, vim.vm.device.VirtualTPM) for device in devices or [])


def default_key_provider(content: Any, entity: Any) -> str | None:
    manager = getattr(content, "cryptoManager", None)
    if not isinstance(manager, vim.encryption.CryptoManagerKmip):
        return None
    try:
        provider = manager.GetDefaultKmsCluster(entity=entity, defaultsToParent=True)
    except (vmodl.MethodFault, OSError):
        return None
    return str(getattr(provider, "id", "") or "") or None


def tpm_obstacle(content: Any, entity: Any, firmware: Any, is_virtual_center: bool) -> str | None:
    if str(firmware or "").strip().lower() != "efi":
        return "a vTPM needs EFI firmware and the VM is restored with BIOS firmware"
    if not is_virtual_center:
        return "a vTPM needs a key provider of vCenter, and this restore goes to an ESXi host directly"
    if default_key_provider(content, entity) is None:
        return "a vTPM needs a key provider, and vCenter has no default key provider for the target host"
    return None


TPM_ADDED = (
    "The VM gets a new, empty vTPM: the contents of the source VM's vTPM are not in the backup, so BitLocker asks for "
    "the recovery key at the first start, and keys sealed in the old vTPM are lost"
)


KEPT_LATENCY_LEVELS = ("low", "normal")
HOT_PLUG_SETTINGS = (("cpu_hot_add", "cpuHotAddEnabled"), ("cpu_hot_remove", "cpuHotRemoveEnabled"), ("memory_hot_add", "memoryHotAddEnabled"))
VIDEO_CARD_FIELDS = (
    ("ram_kb", "videoRamSizeInKB"),
    ("displays", "numDisplays"),
    ("auto_detect", "useAutoDetect"),
    ("enable_3d", "enable3DSupport"),
    ("renderer_3d", "use3dRenderer"),
    ("graphics_memory_kb", "graphicsMemorySizeInKB"),
)
DEFAULT_VIDEO_CARD_KEY = 500
DEFAULT_IDE_KEYS = {0: 200, 1: 201}
CDROM_SLOTS = {"ide": (2, 2), "sata": (4, 30)}
VM_SETTINGS = "CD/DVD drives, video card, remote console limit, latency sensitivity and CPU and memory hot plug"


def _cdrom_controller_type(controller: Any) -> str | None:
    if isinstance(controller, vim.vm.device.VirtualSATAController):
        return "sata"
    if isinstance(controller, vim.vm.device.VirtualIDEController):
        return "ide"
    return type(controller).__name__.rsplit(".", 1)[-1] if controller is not None else None


def recorded_vm_settings(config: Any) -> dict[str, Any]:
    devices = list(getattr(getattr(config, "hardware", None), "device", None) or [])
    by_key = {getattr(device, "key", None): device for device in devices}
    drives = []
    for device in devices:
        if not isinstance(device, vim.vm.device.VirtualCdrom):
            continue
        controller = by_key.get(getattr(device, "controllerKey", None))
        drives.append(
            {
                "label": getattr(getattr(device, "deviceInfo", None), "label", None),
                "controller_type": _cdrom_controller_type(controller),
                "controller_bus": getattr(controller, "busNumber", None),
                "unit_number": getattr(device, "unitNumber", None),
                "allow_guest_control": bool(getattr(getattr(device, "connectable", None), "allowGuestControl", True)),
            }
        )
    video = next((device for device in devices if isinstance(device, vim.vm.device.VirtualVideoCard)), None)
    latency = getattr(getattr(config, "latencySensitivity", None), "level", None)
    settings: dict[str, Any] = {
        "cdrom_drives": drives,
        "video_card": {name: getattr(video, attribute, None) for name, attribute in VIDEO_CARD_FIELDS} if video else None,
        "max_mks_connections": getattr(config, "maxMksConnections", None),
        "latency_sensitivity": str(latency) if latency else None,
    }
    for name, attribute in HOT_PLUG_SETTINGS:
        value = getattr(config, attribute, None)
        settings[name] = bool(value) if value is not None else None
    return settings


def _slot_number(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def plan_cdrom_drives(
    drives: Any, controller_keys: dict[tuple[str, int], int], taken: set[tuple[str, int, int]]
) -> tuple[list[Any], list[dict[str, Any]], list[str]]:
    specs: list[Any] = []
    planned: list[dict[str, Any]] = []
    notes: list[str] = []
    for index, drive in enumerate(drive for drive in drives or [] if isinstance(drive, dict)):
        label = str(drive.get("label") or f"CD/DVD drive {index + 1}")
        kind, bus, unit = drive.get("controller_type"), drive.get("controller_bus"), drive.get("unit_number")
        if kind not in CDROM_SLOTS:
            notes.append(f"{label} was on a {kind or 'unknown'} controller, which a restore does not recreate for a CD/DVD drive: the VM has no such drive")
            continue
        buses, units = CDROM_SLOTS[kind]
        name = "IDE" if kind == "ide" else "SATA"
        if not (_slot_number(bus) and _slot_number(unit) and bus < buses and unit < units):
            notes.append(f"{label} was recorded at {name} {bus}:{unit}, which a VM cannot have: the VM has no such drive")
            continue
        if (kind, bus, unit) in taken:
            notes.append(f"{label} was at {name} {bus}:{unit}, where the restored VM has a disk: the VM has no such drive")
            continue
        if kind == "ide":
            controller_keys.setdefault((kind, bus), DEFAULT_IDE_KEYS[bus])
        if (kind, bus) not in controller_keys:
            controller = vim.vm.device.VirtualAHCIController(key=-400 - bus, busNumber=bus)
            specs.append(vim.vm.device.VirtualDeviceSpec(operation=vim.vm.device.VirtualDeviceSpec.Operation.add, device=controller))
            controller_keys[(kind, bus)] = controller.key
        taken.add((kind, bus, unit))
        drive_device = vim.vm.device.VirtualCdrom(
            key=-500 - index,
            controllerKey=controller_keys[(kind, bus)],
            unitNumber=unit,
            backing=vim.vm.device.VirtualCdrom.RemotePassthroughBackingInfo(deviceName="", exclusive=False),
            connectable=vim.vm.device.VirtualDevice.ConnectInfo(
                startConnected=False, connected=False, allowGuestControl=bool(drive.get("allow_guest_control", True))
            ),
        )
        specs.append(vim.vm.device.VirtualDeviceSpec(operation=vim.vm.device.VirtualDeviceSpec.Operation.add, device=drive_device))
        planned.append({"label": label, "controller": f"{name} {bus}:{unit}"})
    return specs, planned, notes


def video_card_spec(video: Any) -> Any:
    if not isinstance(video, dict):
        return None
    card = vim.vm.device.VirtualVideoCard(key=DEFAULT_VIDEO_CARD_KEY)
    for name, attribute in VIDEO_CARD_FIELDS:
        if video.get(name) is not None:
            setattr(card, attribute, video[name])
    return vim.vm.device.VirtualDeviceSpec(operation=vim.vm.device.VirtualDeviceSpec.Operation.add, device=card)


def apply_vm_settings(spec: Any, recorded: dict[str, Any]) -> list[str]:
    notes = []
    mks = recorded.get("max_mks_connections")
    if isinstance(mks, int) and not isinstance(mks, bool):
        spec.maxMksConnections = mks
    level = str(recorded.get("latency_sensitivity") or "")
    if level in KEPT_LATENCY_LEVELS:
        spec.latencySensitivity = vim.LatencySensitivity(level=level)
    elif level:
        notes.append(
            f"The source VM's latency sensitivity was {level}; the restored VM has the default (normal), since a restore "
            "sets no CPU or memory reservations, which that level needs"
        )
    for name, attribute in HOT_PLUG_SETTINGS:
        if isinstance(recorded.get(name), bool):
            setattr(spec, attribute, recorded[name])
    return notes
