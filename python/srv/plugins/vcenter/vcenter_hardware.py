# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

from typing import Any

from pyVmomi import vim, vmodl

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
