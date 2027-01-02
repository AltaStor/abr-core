# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

import functools
import re
import socket
import hashlib
import ipaddress
import logging
import ssl
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Dict, Iterator, List, NoReturn, Optional, TypeVar
from xml.sax.saxutils import escape

from pyVim.connect import Disconnect, SmartConnect
from pyVmomi import vim, vmodl
from ...core.credential_encryption import StoredCredentialUnreadable, is_encrypted, unreadable_credential_message
from ...core.server_defaults import env_int
from ..hypervisor import Hypervisor, QuiesceFailedError, guest_ip_address
from .host_silence import HostSilence
from .vcenter_disk_types import (
    VddkDiskType,
    classify_vmware_disk_eager_zeroed,
    classify_vmware_disk_type,
    describe_disk_placement,
    disk_controller_display_name,
    hostagent_disk_type_from_code,
)
from .vcenter_hardware import (
    MAC_ADDRESS_TYPES,
    TPM_ADDED,
    VM_SETTINGS,
    apply_vm_settings,
    guest_nic_models,
    has_tpm,
    manual_mac_problem,
    new_nic,
    new_tpm_spec,
    nic_model,
    normalized_mac,
    plan_cdrom_drives,
    plan_cores_per_socket,
    plan_nic_model,
    recorded_vm_settings,
    reported_guest_network,
    tpm_obstacle,
    video_card_spec,
)
from .vcenter_identity import FoundVm, inventory_ids, with_recorded_uuids

logger = logging.getLogger(__name__)

_T = TypeVar("_T")

ACCESS_LOCK_METHOD = "RelocateVM_Task"
ACCESS_LOCK_SOURCE = "abr-vmdk-tool"
CONSOLIDATION_RETRY_SECONDS = 5
TASK_POLL_SECONDS = 2
ANSWER_POLL_SECONDS = 1
SECTOR_BYTES = 512
STOPPED_TASK_GRACE_SECONDS = 20


def _keepalive_interval_seconds() -> int:
    return env_int("BACKUPSERVER_VCENTER_SESSION_KEEPALIVE_SECONDS")


def _connect_seconds() -> int:
    return env_int("BACKUPSERVER_VSPHERE_CONNECT_SECONDS")


def _unanswered_seconds() -> int:
    return env_int("BACKUPSERVER_VSPHERE_UNANSWERED_SECONDS")


def _answer_seconds() -> int:
    return env_int("BACKUPSERVER_VSPHERE_ANSWER_SECONDS")


def disk_task_seconds() -> int:
    """How long vCenter may take for a task that moves or erases disk data, which grows with the disks."""
    return env_int("BACKUPSERVER_VSPHERE_DISK_TASK_SECONDS")


def _format_limit(seconds: float) -> str:
    return f"{seconds / 3600:g} h" if seconds >= 3600 else f"{seconds:g} s"


def _task_name(task: Any) -> str:
    return str(getattr(task.info, "descriptionId", None) or getattr(task.info, "name", None) or "without a name")


def _answer_bound_socket(node: "VCenterNode") -> type[ssl.SSLSocket]:
    """The TLS connections of a node, on which no wait for the host is endless.

    The limits are on the connection because pyVmomi has none for the first request of a sign-in.
    """

    class AnswerBoundSocket(ssl.SSLSocket):
        def do_handshake(self, block: bool = False) -> None:
            option = getattr(socket, "TCP_USER_TIMEOUT", None)
            if option is not None:
                self.setsockopt(socket.IPPROTO_TCP, option, int(_unanswered_seconds() * 1000))
            limit = _connect_seconds()
            self.settimeout(limit)
            try:
                super().do_handshake(block)
            except TimeoutError as exc:
                node.give_up_request(limit, exc)
            self.settimeout(None)

        def recv_into(self, buffer: Any, nbytes: int | None = None, flags: int = 0) -> int:
            asked = time.monotonic()
            while True:
                self.settimeout(ANSWER_POLL_SECONDS)
                try:
                    received = super().recv_into(buffer, nbytes, flags)
                except TimeoutError as exc:
                    if exc.errno is not None:
                        # The kernel closed the connection: what was sent on it stayed unacknowledged
                        node.give_up_request(_unanswered_seconds(), exc)
                    node.check_unanswered(time.monotonic() - asked)
                else:
                    self.settimeout(None)
                    return received

    return AnswerBoundSocket


def _thumbprint_of(certificate: bytes | None) -> str:
    digest = hashlib.sha1(certificate).hexdigest().upper() if certificate else ""
    return ":".join(digest[i : i + 2] for i in range(0, len(digest), 2))


def _session_thumbprint(stub: Any) -> str:
    """The thumbprint of the certificate on the connection a session was opened over, which pyVmomi keeps in its pool."""
    for connection, _used in list(getattr(stub, "pool", None) or []):
        read_certificate = getattr(getattr(connection, "sock", None), "getpeercert", None)
        try:
            certificate = read_certificate(binary_form=True) if read_certificate else None
        except (OSError, ValueError):
            # The server has closed this connection since
            continue
        if certificate:
            return _thumbprint_of(certificate)
    return ""


def _retry_on_expired_session(method: Callable[..., _T]) -> Callable[..., _T]:
    """Re-login and retry once when vCenter has expired our API session.

    vCenter closes an API session that has made no calls for
    ``config.vmacore.soap.sessionTimeout`` (30 minutes out of the box). A
    backup spends nearly all of its wall clock inside the data mover, which
    talks to the host over its own VDDK connection -- so from this SOAP
    session's point of view a large-VM transfer is pure idle time. Every
    inventory lookup below opens with a vim.view.ViewManager container view,
    so an expired session surfaces there first: the vim.fault.NotAuthenticated
    ("The session is not authenticated") that failed snapshot removal at the
    end of a 94GB backup.

    Re-authenticating the existing SOAP stub rather than reconnecting keeps
    every managed object the caller already holds valid, so both the retry and
    whatever the caller does with its result run on a live session.
    """

    @functools.wraps(method)
    def wrapper(self: "VCenterNode", *args: Any, **kwargs: Any) -> _T:
        try:
            return method(self, *args, **kwargs)
        except vim.fault.NotAuthenticated:
            logger.warning(
                "vCenter session for %s expired before %s; re-authenticating and retrying.",
                self.host,
                method.__name__,
            )
            self.reauthenticate()
            return method(self, *args, **kwargs)

    return wrapper


def _normalize_vm_firmware(value: Any) -> str | None:
    normalized = str(value or "").strip().lower()
    if not normalized:
        return None
    if normalized in {"bios", "efi"}:
        return normalized
    return None


def _is_truthy_vmware_flag(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return bool(value)


def _is_virtual_disk_device(device: Any) -> bool:
    return isinstance(device, vim.vm.device.VirtualDisk) or type(device).__name__.endswith("Disk")


def _is_disk_controller_device(device: Any) -> bool:
    return isinstance(device, vim.vm.device.VirtualSCSIController) or (
        hasattr(device, "key") and hasattr(device, "busNumber")
    )


def _vmx_controller_prefix(controller: Any) -> str:
    """How the keys of a VMX file name the bus of a controller, as in sata0:1.ctkEnabled."""
    for cls, prefix in (
        (vim.vm.device.VirtualSATAController, "sata"),
        (vim.vm.device.VirtualNVMEController, "nvme"),
        (vim.vm.device.VirtualIDEController, "ide"),
    ):
        if isinstance(controller, cls):
            return prefix
    return "scsi"


_SCSI_CONTROLLER_TYPE_NAMES: dict[type, str] = {
    vim.vm.device.ParaVirtualSCSIController: "paravirtual",
    vim.vm.device.VirtualLsiLogicSASController: "lsilogicsas",
    vim.vm.device.VirtualLsiLogicController: "lsilogic",
    vim.vm.device.VirtualBusLogicController: "buslogic",
}
_SCSI_CONTROLLER_CLASS_BY_NAME: dict[str, type] = {
    name: cls for cls, name in _SCSI_CONTROLLER_TYPE_NAMES.items()
}
_DEFAULT_SCSI_CONTROLLER_TYPE = "paravirtual"


def _scsi_controller_type_name(device: Any) -> str | None:
    for cls, name in _SCSI_CONTROLLER_TYPE_NAMES.items():
        if isinstance(device, cls):
            return name
    return None


_PLACEHOLDER_DISK_UUIDS = {"n/a", "none", "null", "unknown", ""}


def _normalize_disk_uuid(value: Any) -> str | None:
    normalized = str(value or "").strip()
    return None if normalized.lower() in _PLACEHOLDER_DISK_UUIDS else normalized


def _scsi_controller_class_for_type(type_name: Any) -> type:
    normalized = str(type_name or "").strip().lower()
    return _SCSI_CONTROLLER_CLASS_BY_NAME.get(
        normalized, _SCSI_CONTROLLER_CLASS_BY_NAME[_DEFAULT_SCSI_CONTROLLER_TYPE]
    )


_DISK_CONTROLLER_TYPE_NAMES: dict[type, str] = {
    **_SCSI_CONTROLLER_TYPE_NAMES,
    vim.vm.device.VirtualAHCIController: "sata",
    vim.vm.device.VirtualNVMEController: "nvme",
    vim.vm.device.VirtualIDEController: "ide",
}
_DISK_CONTROLLER_CLASS_BY_NAME: dict[str, type] = {
    name: cls for cls, name in _DISK_CONTROLLER_TYPE_NAMES.items()
}
_DEFAULT_IDE_CONTROLLER_KEYS = {0: 200, 1: 201}
_RECORDED_SETTING_KEYS = ("cdrom_drives", "video_card", "max_mks_connections", "latency_sensitivity", "cpu_hot_add", "cpu_hot_remove", "memory_hot_add")
_SETTING_ATTRIBUTES = ("maxMksConnections", "latencySensitivity", "cpuHotAddEnabled", "cpuHotRemoveEnabled", "memoryHotAddEnabled")


def _disk_controller_type_name(device: Any) -> str | None:
    for cls, name in _DISK_CONTROLLER_TYPE_NAMES.items():
        if isinstance(device, cls):
            return name
    return None


def _disk_size_bytes(device: Any) -> int:
    """The exact size of a virtual disk: capacityInBytes, which vSphere fills in, else capacityInKB."""
    size = getattr(device, "capacityInBytes", None)
    if isinstance(size, int) and size > 0:
        return size
    return int(getattr(device, "capacityInKB", 0) or 0) * 1024


def _disk_placement(disk: Any, devices_by_key: dict[Any, Any]) -> dict[str, Any]:
    controller = devices_by_key.get(getattr(disk, "controllerKey", None))
    type_name = _disk_controller_type_name(controller)
    if type_name is None and controller is not None:
        type_name = type(controller).__name__
    return {
        "controller_type": type_name,
        "controller_bus": getattr(controller, "busNumber", None),
        "unit_number": getattr(disk, "unitNumber", None),
    }


def _boot_order_entries(config: Any) -> list[dict[str, Any]]:
    boot_options = getattr(config, "bootOptions", None)
    devices = list(getattr(getattr(config, "hardware", None), "device", None) or [])
    devices_by_key = {getattr(device, "key", None): device for device in devices}
    entries: list[dict[str, Any]] = []
    for bootable in getattr(boot_options, "bootOrder", None) or []:
        device = devices_by_key.get(getattr(bootable, "deviceKey", None))
        label = getattr(getattr(device, "deviceInfo", None), "label", None)
        if isinstance(bootable, vim.vm.BootOptions.BootableDiskDevice):
            entries.append(
                {
                    "type": "disk",
                    "label": label,
                    "uuid": getattr(getattr(device, "backing", None), "uuid", None),
                    **_disk_placement(device, devices_by_key),
                }
            )
        elif isinstance(bootable, vim.vm.BootOptions.BootableEthernetDevice):
            entries.append({"type": "network", "label": label})
        elif isinstance(bootable, vim.vm.BootOptions.BootableCdromDevice):
            entries.append({"type": "cdrom"})
        elif isinstance(bootable, vim.vm.BootOptions.BootableFloppyDevice):
            entries.append({"type": "floppy"})
    return entries


def _boot_entry_name(entry: dict[str, Any]) -> str:
    kind = entry.get("type")
    if kind == "cdrom":
        return "CD/DVD drive"
    if kind == "floppy":
        return "floppy drive"
    label = str(entry.get("label") or "a device the source VM no longer had")
    if kind == "disk" and entry.get("controller_type"):
        return f"{label} ({describe_disk_placement(entry)})"
    return label


def _is_slot_number(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _plan_disk_controllers(
    disk_placements: list[dict[str, Any]],
) -> tuple[list[tuple[str, int]], list[tuple[str, int, int]]]:
    controllers: list[tuple[str, int]] = []
    disk_slots: list[tuple[str, int, int]] = []
    bus_owner: dict[tuple[str, int], str] = {}
    slot_owner: dict[tuple[str, int, int], str] = {}
    for index, placement in enumerate(disk_placements, start=1):
        label = str(placement.get("label") or f"Hard disk {index}")
        type_name = str(placement.get("controller_type") or "").strip().lower()
        bus = placement.get("controller_bus")
        unit = placement.get("unit_number")
        if type_name not in _DISK_CONTROLLER_CLASS_BY_NAME:
            raise ValueError(
                f"{label} was on a {placement.get('controller_type') or 'unknown'} controller, "
                "which this restore cannot recreate."
            )
        display = disk_controller_display_name(type_name)
        if not _is_slot_number(bus) or not _is_slot_number(unit):
            raise ValueError(
                f"{label} was on a {display} controller, but the restore point records no valid "
                f"bus and slot for it ({bus}:{unit}), so that bus cannot be recreated."
            )
        if type_name == "ide" and bus not in _DEFAULT_IDE_CONTROLLER_KEYS:
            raise ValueError(
                f"{label} was on IDE bus {bus}, which cannot be recreated: a VM has IDE buses 0 and 1 only."
            )
        family = "scsi" if type_name in _SCSI_CONTROLLER_CLASS_BY_NAME else type_name
        owner = bus_owner.setdefault((family, bus), type_name)
        if owner != type_name:
            raise ValueError(
                f"{label} needs a {display} controller on SCSI bus {bus}, which another disk of the "
                f"restore point needs for a {disk_controller_display_name(owner)} controller."
            )
        slot = (family, bus, unit)
        if slot in slot_owner:
            raise ValueError(
                f"{label} and {slot_owner[slot]} are both recorded at {display} {bus}:{unit}."
            )
        slot_owner[slot] = label
        disk_slots.append((type_name, bus, unit))
        if (type_name, bus) not in controllers:
            controllers.append((type_name, bus))
    return controllers, disk_slots


def _disk_controller_specs(controllers: list[tuple[str, int]]) -> tuple[list[Any], dict[tuple[str, int], int]]:
    specs: list[Any] = []
    keys: dict[tuple[str, int], int] = {}
    for position, (type_name, bus) in enumerate(controllers, start=1):
        if type_name == "ide":
            keys[(type_name, bus)] = _DEFAULT_IDE_CONTROLLER_KEYS[bus]
            continue
        controller = _DISK_CONTROLLER_CLASS_BY_NAME[type_name]()
        controller.key = -100 - position
        controller.busNumber = bus
        if isinstance(controller, vim.vm.device.VirtualSCSIController):
            controller.sharedBus = vim.vm.device.VirtualSCSIController.Sharing.noSharing
        spec = vim.vm.device.VirtualDeviceSpec()
        spec.operation = vim.vm.device.VirtualDeviceSpec.Operation.add
        spec.device = controller
        specs.append(spec)
        keys[(type_name, bus)] = controller.key
    return specs, keys


def _distributed_portgroup_name(vm: Any, portgroup_key: str) -> str | None:
    """Name of the distributed port group ``portgroup_key`` among the VM's own networks.

    ``vm.network`` lists every network the VM is on, distributed port groups
    included. A port group's key is normally its MoRef id, so that is compared
    first and ``key`` (a property fetch) is read only when it differs.
    """
    try:
        for network in getattr(vm, "network", None) or []:
            if getattr(network, "_moId", None) == portgroup_key or getattr(network, "key", None) == portgroup_key:
                name = getattr(network, "name", None)
                if name:
                    return str(name)
    except Exception as exc:
        # The name only labels the NIC for a later restore; never fail a
        # backup or an inventory scan over it.
        logger.warning("Could not resolve distributed port group %s: %s", portgroup_key, exc)
    return None


class VmCreationFailed(RuntimeError):
    def __init__(self, message: str, *, vm_name: str, host_name: str, annotation: str) -> None:
        super().__init__(message)
        self.created_vm_name = vm_name
        self.created_host_name = host_name
        self.created_annotation = annotation


LEFT_VM_WAIT_SECONDS = 60
LEFT_VM_POLL_SECONDS = 5

_VM_NAMES_BEING_CREATED: set[tuple[str, str]] = set()
_VM_NAMES_LOCK = threading.Lock()


@contextmanager
def vm_name_being_created(server: str, vm_name: str) -> Iterator[None]:
    key = (str(server).lower(), vm_name.casefold())
    with _VM_NAMES_LOCK:
        if key in _VM_NAMES_BEING_CREATED:
            raise ValueError(
                f"VM '{vm_name}' is being created on {server} by another restore right now, so this restore does not "
                "create it a second time; choose another name, or wait for that restore and use its VM"
            )
        _VM_NAMES_BEING_CREATED.add(key)
    try:
        yield
    finally:
        with _VM_NAMES_LOCK:
            _VM_NAMES_BEING_CREATED.discard(key)


def _display_dns_name(value: Any) -> str | None:
    name = str(value or "").strip()
    return name or None if name.lower() not in {"localhost", "unknown"} else None


class _FetchedNetwork:
    def __init__(self, moid: str, key: Any, name: str) -> None:
        self._moId = moid
        self.key = key
        self.name = name


_INVENTORY_VM_PATHS = [
    "name",
    "summary.config",
    "summary.runtime",
    "summary.guest",
    "config.uuid",
    "config.instanceUuid",
    "config.firmware",
    "config.hardware.device",
    "network",
    "guest.net",
]


class _FetchedVm:
    def __init__(self, obj: Any, props: dict[str, Any], networks: dict[str, _FetchedNetwork]) -> None:
        self._moId = getattr(obj, "_moId", None)
        self.name = props.get("name")
        self.summary = SimpleNamespace(
            config=props.get("summary.config"),
            runtime=props.get("summary.runtime"),
            guest=props.get("summary.guest"),
        )
        self.config = None
        if any(path.startswith("config.") for path in props):
            self.config = SimpleNamespace(
                firmware=props.get("config.firmware"),
                hardware=SimpleNamespace(device=props.get("config.hardware.device") or []),
            )
        self.guest = SimpleNamespace(net=props.get("guest.net") or [])
        self.network = [
            networks.get(str(getattr(ref, "_moId", "")))
            or _FetchedNetwork(str(getattr(ref, "_moId", "")), None, None)
            for ref in (props.get("network") or [])
        ]


def _found_vm(obj: Any, props: dict[str, Any]) -> FoundVm:
    summary = props.get("summary.config")
    return FoundVm(
        moref=str(getattr(obj, "_moId", "") or ""),
        bios_uuid=str(getattr(summary, "uuid", "") or props.get("config.uuid") or ""),
        instance_uuid=str(getattr(summary, "instanceUuid", "") or props.get("config.instanceUuid") or ""),
        name=str(props.get("name") or ""),
    )


def _nic_network_name(vm: Any, device: Any) -> str | None:
    """Name of the network a NIC is on, as a restore will look it up.

    A standard port group names itself on the NIC's backing (``deviceName``).
    A distributed port group does not: the backing carries only the port group
    key and the switch UUID, and the NIC's ``deviceInfo.summary`` reads
    "DVSwitch: <switch uuid>" -- the same text for every port group on that
    switch. Recording the summary made NICs on different port groups of one
    switch look like one network, which a restore can neither find by name nor
    map apart. The summary is kept only as a last resort, for a port group the
    VM's own network list does not show.
    """
    backing = getattr(device, "backing", None)
    device_name = getattr(backing, "deviceName", None)
    if device_name:
        return str(device_name)
    portgroup_key = getattr(getattr(backing, "port", None), "portgroupKey", None)
    if not portgroup_key:
        return None
    resolved = _distributed_portgroup_name(vm, str(portgroup_key))
    if resolved:
        return resolved
    summary = getattr(getattr(device, "deviceInfo", None), "summary", None)
    return str(summary) if summary else None


def _fault_message(error: Any) -> str:
    """Best-effort human-readable text for a vCenter task/SOAP fault.

    ``TaskInfo.error`` is normally a ``LocalizedMethodFault`` with a
    ``localizedMessage``, but some faults (and the raw ``vim.fault.*``
    exceptions pyVmomi raises synchronously, e.g. HostNotConnected) only
    carry the plain ``msg`` field. Falling straight to ``str(error)`` in
    those cases dumps the object's full internal repr (dynamicType,
    dynamicProperty, faultCause, ...), which is what leaked into job error
    messages before this fallback chain existed.
    """
    return str(
        getattr(error, "localizedMessage", None)
        or getattr(error, "msg", None)
        or error
    )



_VM_STATE_PROBLEMS = {
    "orphaned": "no ESXi host has it in its inventory, so its disks cannot be read. Re-register it in vCenter, or remove it from the job",
    "inaccessible": "its files on the datastore cannot be reached, so its disks cannot be read. Make its datastore reachable again, or remove it from the job",
    "invalid": "vCenter cannot read its configuration, so its disks cannot be read. Re-register it in vCenter, or remove it from the job",
}


def vm_state_problem(vm_name: str, connection_state: Any) -> str | None:
    state = str(connection_state or "").lower()
    reason = _VM_STATE_PROBLEMS.get(state)
    return f"VM '{vm_name}' is {state} in vCenter: {reason}" if reason else None


def _reported_ip_address(vm: Any, summary: Any) -> str:
    guest = getattr(summary, "guest", None)
    address = guest_ip_address([getattr(guest, "ipAddress", None)])
    if address or getattr(guest, "toolsRunningStatus", None) != "guestToolsRunning":
        return address
    try:
        nics = getattr(vm.guest, "net", None) or []
    except vmodl.MethodFault:
        return ""
    return guest_ip_address([value for nic in nics for value in (getattr(nic, "ipAddress", None) or [])])


def _vcenter_disk_uuid(uuid: str) -> str:
    digits = uuid.replace("-", "").replace(" ", "")
    pairs = [digits[index:index + 2] for index in range(0, len(digits), 2)]
    return " ".join(pairs[:8]) + "-" + " ".join(pairs[8:])


class VCenterNode(Hypervisor):
    def __init__(
        self,
        host: str,
        user: str,
        password: str,
        port: int = 443,
        verify_ssl: bool = False,
        *,
        stop_check: Callable[[], None] | None = None,
        silence: HostSilence | None = None,
    ) -> None:
        self.host = host
        self.user = user
        self.password = password
        self.port = port
        self.verify_ssl = verify_ssl
        self.si: Optional[Any] = None
        # Guards the connection itself (re-login / reconnect), so the keepalive
        # thread below can never swap self.si out from under a caller.
        self._session_lock = threading.RLock()
        # Asked while this node waits for an answer or a task of vCenter; it raises when the session was told to stop
        self.stop_check = stop_check
        self.silence = silence or HostSilence()
        self._thumbprint = ""
        self._carried_alarms: dict[str, list[Any]] = {}
        # The VM this session means by a name, as (name, MoRef)
        self._session_vm: tuple[str, str] | None = None
        # The VM records of the last scan by ID, which an inventory scan keeps to
        self.known_vms: dict[str, dict[str, Any]] = {}

    def _retrieve_properties(self, object_types: Any, paths: list[str], root: Any = None) -> list[tuple]:
        types = list(object_types) if isinstance(object_types, (list, tuple)) else [object_types]
        content = self.si.RetrieveContent()
        container = content.viewManager.CreateContainerView(
            root if root is not None else content.rootFolder, types, True
        )
        try:
            collector = content.propertyCollector
            traversal = vmodl.query.PropertyCollector.TraversalSpec(
                name="viewToObject", type=vim.view.ContainerView, path="view", skip=False
            )
            object_spec = vmodl.query.PropertyCollector.ObjectSpec(
                obj=container, skip=True, selectSet=[traversal]
            )
            filter_spec = vmodl.query.PropertyCollector.FilterSpec(
                objectSet=[object_spec],
                propSet=[
                    vmodl.query.PropertyCollector.PropertySpec(type=object_type, pathSet=list(paths), all=False)
                    for object_type in types
                ],
            )
            options = vmodl.query.PropertyCollector.RetrieveOptions()
            found: list[tuple] = []
            batch = collector.RetrievePropertiesEx([filter_spec], options)
            while batch is not None:
                for entry in batch.objects or []:
                    found.append((entry.obj, {prop.name: prop.val for prop in (entry.propSet or [])}))
                token = getattr(batch, "token", None)
                batch = collector.ContinueRetrievePropertiesEx(token) if token else None
            return found
        finally:
            container.Destroy()

    def _named_objects(self, object_types: Any, root: Any = None) -> list[tuple]:
        return [
            (obj, props["name"])
            for obj, props in self._retrieve_properties(object_types, ["name"], root)
            if isinstance(props.get("name"), str)
        ]

    def _names_by_moid(self, object_types: Any, root: Any = None) -> dict[str, str]:
        return {str(getattr(obj, "_moId", "")): name for obj, name in self._named_objects(object_types, root)}

    def _fetched_networks(self) -> dict[str, Any]:
        keys = {
            str(getattr(obj, "_moId", "")): props.get("key")
            for obj, props in self._retrieve_properties(vim.dvs.DistributedVirtualPortgroup, ["key"])
        }
        return {
            moid: _FetchedNetwork(moid, keys.get(moid), name)
            for moid, name in self._names_by_moid(vim.Network).items()
        }

    @_retry_on_expired_session
    def _list_named_vms(self) -> List[tuple]:
        return [(vm, name) for vm, name in self._named_objects(vim.VirtualMachine) if not name.startswith("vCLS-")]

    def _list_vms(self) -> List[Any]:
        return [vm for vm, _name in self._list_named_vms()]

    def give_up_request(self, limit: float, cause: Exception | None = None) -> NoReturn:
        """Fails a request whose answer is lost: as a stop when the session was told to stop, else naming the host."""
        self.silence.noted = True
        if self.stop_check is not None:
            self.stop_check()
        raise TimeoutError(f"{self.host}:{self.port} did not answer within {limit:g}s") from cause

    def check_unanswered(self, waited: float) -> None:
        """Gives up a request that has waited too long. A stop request and an earlier lost answer shorten the wait."""
        limit = _answer_seconds()
        if self.silence.noted or self._told_to_stop():
            limit = min(limit, _unanswered_seconds())
        if waited >= limit:
            self.give_up_request(limit)

    def _told_to_stop(self) -> bool:
        if self.stop_check is None:
            return False
        try:
            self.stop_check()
        except Exception:
            return True
        return False

    def connect(self) -> None:
        if is_encrypted(self.password):
            raise StoredCredentialUnreadable(unreadable_credential_message(f"for vCenter {self.host}"))
        context = self._ssl_context()
        connect_seconds = _connect_seconds()
        try:
            socket.create_connection((self.host, int(self.port)), timeout=connect_seconds).close()
        except TimeoutError as exc:
            self.give_up_request(connect_seconds, exc)
        try:
            si = SmartConnect(
                host=self.host,
                port=self.port,
                user=self.user,
                pwd=self.password,
                sslContext=context,
                httpConnectionTimeout=connect_seconds,
            )
        except vim.fault.HostConnectFault as exc:
            # pyVmomi wraps what ended the second request of a sign-in in a fault of its own
            if self.stop_check is not None:
                self.stop_check()
            if isinstance(exc.__context__, TimeoutError):
                raise exc.__context__ from None
            raise
        self._thumbprint = _session_thumbprint(si._stub)
        self.si = si
        self.silence.noted = False
        logger.info("Connected to vCenter: %s:%s", self.host, self.port)

    def disconnect(self) -> None:
        with self._session_lock:
            if self.si:
                Disconnect(self.si)
                self.si = None
                logger.info("Disconnected from vCenter: %s:%s", self.host, self.port)

    def reauthenticate(self) -> None:
        """Get back to an authenticated session after vCenter expired ours.

        Prefers logging in again on the existing stub: RetrieveServiceContent
        needs no session, and a fresh Login on the same connection revives
        every MoRef the caller is still holding. Only if that fails (the
        connection itself is gone, not just the session) do we reconnect,
        which does invalidate previously fetched objects.
        """
        with self._session_lock:
            if self.si is not None:
                try:
                    self.si.RetrieveContent().sessionManager.Login(self.user, self.password, None)
                    logger.info("Re-authenticated vCenter session: %s:%s", self.host, self.port)
                    return
                except Exception as exc:
                    logger.warning(
                        "Re-login on the existing connection to %s failed (%s); reconnecting.",
                        self.host,
                        exc,
                    )
                    try:
                        Disconnect(self.si)
                    except Exception:
                        logger.debug(
                            "Ignoring failure to drop the stale vCenter connection to %s",
                            self.host,
                            exc_info=True,
                        )
                    self.si = None
            self.connect()

    def touch_session(self) -> None:
        """One cheap authenticated call, to reset vCenter's session idle timer."""
        with self._session_lock:
            if self.si is None:
                return
            try:
                self.si.CurrentTime()
            except vim.fault.NotAuthenticated:
                self.reauthenticate()
            self.silence.noted = False

    @contextmanager
    def session_keepalive(self, interval_seconds: float | None = None) -> Iterator[None]:
        """Hold this session open across a long operation that doesn't use it.

        A backup or restore hands the actual data transfer to abr-vmdk-tool,
        which uses its own VDDK connection; this SOAP session then sits idle
        for as long as the transfer takes. Past vCenter's session timeout
        (30 minutes by default) it is closed, and the next call the job makes
        -- collecting change IDs, removing the backup snapshot -- fails with
        vim.fault.NotAuthenticated. Pinging from a background thread keeps the
        session the job resumes on alive; _retry_on_expired_session is the
        fallback for when even that does not (vCenter restart, session evicted).
        """
        interval = interval_seconds if interval_seconds is not None else _keepalive_interval_seconds()
        stop = threading.Event()

        def _ping_until_stopped() -> None:
            while not stop.wait(interval):
                try:
                    self.touch_session()
                except Exception:
                    # Never fatal: a ping that cannot get through only costs
                    # the job the head start over _retry_on_expired_session,
                    # which still recovers the session on the next real call.
                    logger.warning(
                        "vCenter session keepalive ping to %s failed.", self.host, exc_info=True
                    )

        thread = threading.Thread(
            target=_ping_until_stopped,
            name=f"vcenter-keepalive-{self.host}",
            daemon=True,
        )
        thread.start()
        try:
            yield
        finally:
            stop.set()
            thread.join(timeout=30)

    def backup(
        self,
        task: dict[str, Any],
        progress_callback=None,
    ) -> dict[str, Any]:
        from .vcenter_backup import run_vcenter_backup

        return run_vcenter_backup(task, progress_callback=progress_callback)

    def restore(
        self,
        task: dict[str, Any],
        progress_callback=None,
    ) -> dict[str, Any]:
        from .vcenter_restore import run_vcenter_restore

        return run_vcenter_restore(task, progress_callback=progress_callback)

    def get_thumbprint(self) -> str:
        """The SHA-1 thumbprint of the certificate this session logged in over, which the data mover then insists on.

        The data mover logs in with the same account, so it must not trust a certificate this session has not. Empty
        when it cannot be told; the data mover then checks the certificate against the CA certificates itself.
        """
        if not self._thumbprint:
            try:
                self._thumbprint = _thumbprint_of(self._presented_certificate())
            except Exception as exc:
                logger.error("Unable to get the certificate of %s: %s", self.host, exc)
        return self._thumbprint

    def _ssl_context(self) -> ssl.SSLContext:
        context = ssl.create_default_context() if self.verify_ssl else ssl._create_unverified_context()
        context.sslsocket_class = _answer_bound_socket(self)
        return context

    def _presented_certificate(self) -> bytes | None:
        """Reads the certificate on a connection of its own, checked as the session's is."""
        with socket.create_connection((self.host, int(self.port)), timeout=_connect_seconds()) as connection:
            with self._ssl_context().wrap_socket(connection, server_hostname=self.host) as tls:
                return tls.getpeercert(binary_form=True)

    def get_service_type(self) -> str:
        if self.si is None:
            raise ValueError("Not connected")
        about = self.si.RetrieveContent().about
        return str(getattr(about, "apiType", "") or "")

    def get_backup_parameters(self, vm_name: str, snapshot_name: str) -> Dict[str, str]:
        vm = self._get_vm(vm_name)        
        if not vm:
            raise ValueError(f"VM '{vm_name}' not found.")

        vm_moref = vm._moId
        snapshot_list = vm.snapshot.rootSnapshotList if vm.snapshot else []
        target_snap = self._find_snapshot(snapshot_list, snapshot_name)
        
        if not target_snap:
            logger.error(
                "Snapshot '%s' is not reachable on VM '%s' (host=%s); cannot read backup parameters.",
                snapshot_name,
                vm_name,
                self.host,
            )
            raise ValueError(
                f"Snapshot '{snapshot_name}' is not reachable on VM '{vm_name}'; aborting backup."
            )

        ss_moref = target_snap.snapshot._moId

        logger.info(
            "Read backup parameters for VM '%s' from snapshot '%s' (vm_moref=%s, snapshot_moref=%s).",
            vm_name,
            snapshot_name,
            vm_moref,
            ss_moref,
        )

        return {
            "vm_moref": vm_moref,
            "snapshot_moref": ss_moref,
        }

    def _wait_for_task(self, task: Any, *, limit_seconds: float | None = None) -> Any:
        """Waits until vCenter has ended a task and returns its result, for at most limit_seconds.

        On a stop request (stop_check) vCenter is asked to cancel the task and gets a moment to end it. A task that
        succeeds all the same is returned as any other, so that the caller knows of what it made and can undo it.
        """
        limit = limit_seconds if limit_seconds is not None else env_int("BACKUPSERVER_VSPHERE_TASK_SECONDS")
        pending = (vim.TaskInfo.State.queued, vim.TaskInfo.State.running)
        deadline = time.monotonic() + limit
        stopped: Exception | None = None
        while task.info.state in pending:
            now = time.monotonic()
            if stopped is None and self.stop_check is not None:
                try:
                    self.stop_check()
                except Exception as exc:
                    stopped = exc
                    deadline = min(deadline, now + STOPPED_TASK_GRACE_SECONDS)
                    self._cancel_task(task)
            if now >= deadline:
                name = _task_name(task)
                if stopped is not None:
                    logger.warning("Stopped waiting for the vCenter task %s, which goes on in vCenter", name)
                    raise stopped
                raise RuntimeError(
                    f"vCenter did not finish its task {name} within {_format_limit(limit)}, so the wait for it ended; "
                    "it may still be running there"
                )
            time.sleep(TASK_POLL_SECONDS)

        if task.info.state == vim.TaskInfo.State.success:
            return task.info.result
        if stopped is not None:
            raise stopped

        error = task.info.error
        failure = RuntimeError(f"vCenter task failed: {_fault_message(error)}")
        if isinstance(error, vim.fault.RestrictedVersion):
            raise failure from error
        raise failure

    @staticmethod
    def _cancel_task(task: Any) -> None:
        if not getattr(task.info, "cancelable", False):
            return
        try:
            task.CancelTask()
        except Exception as exc:
            logger.info("vCenter did not take back its task %s: %s", _task_name(task), _fault_message(exc))

    @contextmanager
    def _uninterrupted(self) -> Iterator[None]:
        """Keeps stop requests from ending the wait for a task in the middle of steps that belong together."""
        check, self.stop_check = self.stop_check, None
        try:
            yield
        finally:
            self.stop_check = check

    @_retry_on_expired_session
    def _get_vm(self, vm_name: str) -> Optional[Any]:
        if self._session_vm is not None and self._session_vm[0] == vm_name:
            return self._vm_object(self._session_vm[1])
        for vm, name in self._named_objects(vim.VirtualMachine):
            if name == vm_name:
                return vm
        return None

    def _vm_object(self, moref: str) -> Optional[Any]:
        vm = vim.VirtualMachine(moref, self.si._stub)
        try:
            vm.name
        except vmodl.fault.ManagedObjectNotFound:
            return None
        return vm

    @_retry_on_expired_session
    def use_vm(self, vm_name: str, *, moref: str = "", instance_uuid: str = "", bios_uuid: str = "") -> str:
        """Settle which VM this session means by a name, and return its MoRef. Every later call with the name uses it.

        The VM is found by its MoRef, or by its instance UUID when it was registered again since the last scan.
        Only a record from before these were kept is looked up by its BIOS UUID, or else by the name."""
        vm = self._vm_object(moref) if moref else None
        if vm is not None and instance_uuid:
            reported = str(getattr(getattr(vm.summary, "config", None), "instanceUuid", "") or "")
            if reported and reported.lower() != instance_uuid.lower():
                vm = None
        if vm is None and instance_uuid:
            vm = self.si.RetrieveContent().searchIndex.FindByUuid(
                datacenter=None, uuid=instance_uuid, vmSearch=True, instanceUuid=True
            )
        if vm is None and (moref or instance_uuid):
            raise ValueError(
                f"VM '{vm_name}' is not on {self.host} any more: no VM there has its "
                f"{f'instance UUID {instance_uuid}' if instance_uuid else f'ID {moref}'}. If another VM has taken its place, "
                "run inventory rescan and choose that VM"
            )
        if vm is None:
            vm = self._vm_of_old_record(vm_name, bios_uuid)
        self._session_vm = (vm_name, str(vm._moId))
        return self._session_vm[1]

    def _vm_of_old_record(self, vm_name: str, bios_uuid: str) -> Any:
        index = self.si.RetrieveContent().searchIndex
        found = list(index.FindAllByUuid(datacenter=None, uuid=bios_uuid, vmSearch=True, instanceUuid=False) or []) if bios_uuid else []
        if len(found) != 1:
            named = [vm for vm, name in self._named_objects(vim.VirtualMachine) if name == vm_name]
            ids = {str(vm._moId) for vm in found}
            found = [vm for vm in named if str(vm._moId) in ids] if ids else named
        if not found:
            raise ValueError(f"VM '{vm_name}' not found on {self.host}.")
        if len(found) > 1:
            raise ValueError(
                f"{len(found)} VMs on {self.host} are named '{vm_name}', and the inventory does not tell yet which one is meant. "
                "Run inventory rescan and try again"
            )
        return found[0]

    @_retry_on_expired_session
    def _get_vm_by_moref(self, vm_moref: str) -> Optional[Any]:
        if not vm_moref:
            return None
        try:
            return self._vm_object(vm_moref)
        except vim.fault.NotAuthenticated:
            raise
        except vim.fault.NoPermission:
            return None

    @_retry_on_expired_session
    def _get_host(self, host_name: str) -> Optional[Any]:
        for host, name in self._named_objects(vim.HostSystem):
            if name == host_name:
                return host
        return None

    @_retry_on_expired_session
    def _get_datastore(self, datastore_name: str) -> Optional[Any]:
        for datastore, name in self._named_objects(vim.Datastore):
            if name == datastore_name:
                return datastore
        return None

    def _get_datacenter(self, entity: Any) -> Optional[Any]:
        current = entity
        while current is not None:
            if isinstance(current, vim.Datacenter):
                return current
            current = getattr(current, "parent", None)
        return None

    def _find_network(self, datacenter: Any, host: Any, network_name: str) -> Optional[Any]:
        for network in getattr(host, "network", []) or []:
            if getattr(network, "name", None) == network_name:
                return network

        for network, name in self._named_objects(
            [vim.Network, vim.dvs.DistributedVirtualPortgroup], root=datacenter.networkFolder
        ):
            if name == network_name:
                return network
        return None

    def _build_nic_spec(self, datacenter: Any, host: Any, adapter: dict[str, Any]) -> Optional[Any]:
        network_name = str(adapter.get("network") or "").strip()
        if not network_name:
            return None

        network_obj = self._find_network(datacenter, host, network_name)
        if network_obj is None:
            logger.warning("Network '%s' not found while preparing VM restore", network_name)
            return None

        nic_spec = vim.vm.device.VirtualDeviceSpec()
        nic_spec.operation = vim.vm.device.VirtualDeviceSpec.Operation.add

        nic = new_nic(str(adapter.get("create_model") or "vmxnet3"))
        nic.key = -1
        manual_mac = adapter.get("manual_mac")
        if manual_mac:
            nic.addressType = "manual"
            nic.macAddress = str(manual_mac)
        else:
            nic.addressType = "generated"
        nic.wakeOnLanEnabled = True
        nic.deviceInfo = vim.Description()
        nic.deviceInfo.label = str(adapter.get("label") or network_name)
        nic.deviceInfo.summary = network_name
        nic.connectable = vim.vm.device.VirtualDevice.ConnectInfo()
        nic.connectable.startConnected = bool(adapter.get("connected", True))
        nic.connectable.connected = bool(adapter.get("connected", True))
        nic.connectable.allowGuestControl = bool(adapter.get("allow_guest_control", True))

        if isinstance(network_obj, vim.dvs.DistributedVirtualPortgroup):
            port_connection = vim.dvs.PortConnection()
            port_connection.portgroupKey = network_obj.key
            dvs = network_obj.config.distributedVirtualSwitch
            port_connection.switchUuid = dvs.uuid
            backing = vim.vm.device.VirtualEthernetCard.DistributedVirtualPortBackingInfo()
            backing.port = port_connection
        else:
            backing = vim.vm.device.VirtualEthernetCard.NetworkBackingInfo()
            backing.deviceName = network_name
            backing.network = network_obj

        nic.backing = backing
        nic_spec.device = nic
        return nic_spec

    def _find_snapshot(self, snapshot_list: List[Any], name: str) -> Optional[Any]:
        for snapshot in snapshot_list:
            if snapshot.name == name:
                return snapshot
            found = self._find_snapshot(snapshot.childSnapshotList, name)
            if found:
                return found
        return None

    def _collect_disks(self, vm: Any) -> List[Dict[str, Any]]:
        def resolve_source_backing(backing: Any) -> Any:
            current = backing
            seen: set[int] = set()
            while current is not None:
                ident = id(current)
                if ident in seen:
                    break
                seen.add(ident)
                parent = getattr(current, "parent", None)
                parent_file = getattr(parent, "fileName", None) if parent is not None else None
                if not parent_file:
                    break
                current = parent
            return current

        disks = []
        devices_by_key = {getattr(device, "key", None): device for device in vm.config.hardware.device}
        for device in vm.config.hardware.device:
            if not isinstance(device, vim.vm.device.VirtualDisk):
                continue
            current_path = str(getattr(device.backing, "fileName", "") or "")
            source_backing = resolve_source_backing(device.backing)
            source_path = str(
                getattr(source_backing, "fileName", "") or getattr(device.backing, "fileName", "")
            )
            disk_type_code, disk_type_name = classify_vmware_disk_type(source_backing, source_path)
            disks.append(
                {
                    "disk_label": device.deviceInfo.label,
                    "capacity_bytes": _disk_size_bytes(device),
                    "capacity_gb": round(device.capacityInKB / (1024 ** 2), 2),
                    "datastore_path": source_path,
                    "current_datastore_path": current_path,
                    "uuid": getattr(device.backing, "uuid", None),
                    "disk_mode": str(getattr(device.backing, "diskMode", "") or ""),
                    "source_disk_type_code": disk_type_code,
                    "source_disk_type_name": disk_type_name,
                    "source_disk_eager_zeroed": classify_vmware_disk_eager_zeroed(
                        source_backing, disk_type_code
                    ),
                    **_disk_placement(device, devices_by_key),
                }
            )
        return disks

    # vCenter raises this GenericVmConfigFault when a VM's Change Block
    # Tracking metadata has become corrupted (stale/mismatched .ctk files),
    # independent of whether ensure_cbt_enabled() reports CBT as healthy.
    _CBT_CORRUPTION_FAULT = "Invalid change tracker error code"

    def ensure_vm_host_connected(self, vm_name: str) -> None:
        """Raise a clear error if the ESXi host currently running vm_name has
        dropped its connection to vCenter.

        A disconnected host (network blip, management agent restart, PSOD,
        etc.) can't service snapshot/reconfigure calls for the VMs it runs --
        vCenter rejects them synchronously with vim.fault.HostNotConnected,
        whose raw str() is an unreadable dump of the fault's internal
        fields. Checking connection state up front turns that into an
        actionable message before any CBT/snapshot work starts, rather than
        surfacing the raw fault mid-backup.
        """
        vm = self._get_vm(vm_name)
        if not vm:
            raise ValueError(f"VM '{vm_name}' not found on {self.host}.")

        problem = vm_state_problem(vm_name, getattr(getattr(vm, "runtime", None), "connectionState", ""))
        if problem:
            raise RuntimeError(problem)

        host = getattr(getattr(vm, "runtime", None), "host", None)
        if host is None:
            return

        connection_state = str(getattr(getattr(host, "runtime", None), "connectionState", "") or "").lower()
        if connection_state and connection_state != "connected":
            try:
                host_name = getattr(host, "name", None)
            except Exception:
                host_name = None
            raise RuntimeError(
                f"Cannot start backup for VM '{vm_name}': its ESXi host "
                f"'{host_name or 'unknown'}' is {connection_state} in vCenter, not connected. "
                "Reconnect the host in vCenter (or wait for it to reconnect) and retry the backup."
            )

    def vm_host_name(self, vm_name: str) -> Optional[str]:
        try:
            vm = self._get_vm(vm_name)
            host = getattr(getattr(vm, "runtime", None), "host", None) if vm else None
            return str(getattr(host, "name", "") or "") or None
        except Exception:
            return None

    @staticmethod
    def new_backup_snapshot_name() -> str:
        return f"FullBackup_{int(time.time())}"

    def create_backup_snapshot(self, vm_name: str, *, quiesce: bool = True, snapshot_name: str | None = None) -> str:
        vm = self._get_vm(vm_name)
        if not vm:
            raise ValueError(f"VM '{vm_name}' not found on {self.host}.")

        snapshot_name = snapshot_name or self.new_backup_snapshot_name()
        try:
            return self._create_snapshot(vm, vm_name, snapshot_name, quiesce=quiesce)
        except RuntimeError as exc:
            if self._CBT_CORRUPTION_FAULT not in str(exc):
                raise
            logger.warning(
                "VM '%s' hit a corrupted Change Block Tracking state ('%s'); "
                "resetting CBT and retrying the snapshot once.",
                vm_name,
                self._CBT_CORRUPTION_FAULT,
            )
            self._reset_change_tracking(vm, vm_name)
            try:
                return self._create_snapshot(vm, vm_name, snapshot_name, quiesce=quiesce)
            except RuntimeError as retry_exc:
                if self._CBT_CORRUPTION_FAULT not in str(retry_exc):
                    raise
                raise RuntimeError(
                    f"Snapshot creation for VM '{vm_name}' still fails with a "
                    "corrupted Change Block Tracking state after an automatic "
                    "CBT reset. This VM likely needs a power cycle to fully "
                    "clear its .ctk files (see VMware KB 2048201) before "
                    f"backups can succeed again. Original error: {retry_exc}"
                ) from retry_exc

    def _create_snapshot(self, vm: Any, vm_name: str, snapshot_name: str, *, quiesce: bool = True) -> str:
        logger.info(
            "Creating %s snapshot '%s' for VM '%s'...",
            "quiesced" if quiesce else "non-quiesced",
            snapshot_name,
            vm_name,
        )

        task = vm.CreateSnapshot_Task(
            name=snapshot_name,
            description="Snapshot for full backup.",
            memory=False,
            quiesce=quiesce,
        )
        try:
            self._wait_for_task(task)
        except RuntimeError as exc:
            info = getattr(task, "info", None)
            if quiesce and isinstance(getattr(info, "error", None), vim.fault.ApplicationQuiesceFault):
                raise QuiesceFailedError(vm_name, self._quiesce_failure_reason(vm, getattr(info, "startTime", None))) from exc
            raise
        logger.info("Snapshot '%s' created.", snapshot_name)
        return snapshot_name

    def _quiesce_failure_reason(self, vm: Any, since: Any) -> str | None:
        deadline = time.monotonic() + env_int("BACKUPSERVER_QUIESCE_REASON_WAIT_SECONDS")
        while True:
            try:
                spec = vim.event.EventFilterSpec(
                    entity=vim.event.EventFilterSpec.ByEntity(entity=vm, recursion="self"),
                    time=vim.event.EventFilterSpec.ByTime(beginTime=since) if since else None,
                    type=[vim.event.VmMessageEvent, vim.event.VmMessageWarningEvent, vim.event.VmMessageErrorEvent],
                )
                events = list(self.si.RetrieveContent().eventManager.QueryEvents(spec) or [])
            except Exception:
                logger.debug("Could not read the events that explain a failed quiesce", exc_info=True)
                return None
            for event in sorted(events, key=lambda item: getattr(item, "key", 0), reverse=True):
                message = " ".join(str(getattr(event, "message", "") or "").split())
                if "quiesc" in message.lower():
                    return message
            if time.monotonic() >= deadline:
                return None
            time.sleep(1)

    def wait_for_snapshot_creation(self, vm_name: str) -> None:
        vm = self._get_vm(vm_name)
        if not vm:
            return
        pending = (vim.TaskInfo.State.queued, vim.TaskInfo.State.running)
        deadline = time.monotonic() + env_int("BACKUPSERVER_SNAPSHOT_CREATION_WAIT_SECONDS")
        while True:
            infos = [task.info for task in list(getattr(vm, "recentTask", None) or [])]
            creating = [
                info
                for info in infos
                if getattr(info, "descriptionId", "") == "VirtualMachine.createSnapshot" and info.state in pending
            ]
            if not creating:
                return
            if time.monotonic() >= deadline:
                raise RuntimeError(f"vCenter is still creating a snapshot of VM '{vm_name}'")
            logger.info("Waiting for vCenter to finish creating a snapshot of VM '%s'.", vm_name)
            time.sleep(2)

    def snapshot_consistency(self, vm_name: str, snapshot_name: str) -> dict[str, str | None]:
        vm = self._get_vm(vm_name)
        if not vm:
            raise ValueError(f"VM '{vm_name}' not found on {self.host}.")
        tools_status = str(getattr(getattr(vm, "guest", None), "toolsStatus", "") or "") or None
        power_state = str(getattr(getattr(vm, "runtime", None), "powerState", "") or "") or None
        node = self._find_snapshot(vm.snapshot.rootSnapshotList if vm.snapshot else [], snapshot_name)
        if node is None:
            return {"consistency": None, "tools_status": tools_status, "power_state": power_state}
        return {
            "consistency": "quiesced" if bool(getattr(node, "quiesced", False)) else "crash_consistent",
            "tools_status": tools_status,
            "power_state": power_state,
        }

    def _reset_change_tracking(self, vm: Any, vm_name: str) -> None:
        """Recover from a corrupted CBT state without powering off the VM.

        Per VMware KB 2048201, toggling Change Block Tracking off then back
        on -- with a throwaway snapshot taken and removed while it's off --
        clears stale/mismatched .ctk files. The snapshot retried by the
        caller afterwards regenerates fresh, valid .ctk files under a new
        CBT generation.
        """
        with self._uninterrupted():
            logger.info("Disabling CBT for VM '%s' to clear corrupted tracker state.", vm_name)
            disable_task = vm.ReconfigVM_Task(spec=vim.vm.ConfigSpec(changeTrackingEnabled=False))
            self._wait_for_task(disable_task)

            flush_name = f"CBTReset_{int(time.time())}"
            flush_task = vm.CreateSnapshot_Task(
                name=flush_name,
                description="Temporary snapshot to reset Change Block Tracking.",
                memory=False,
                quiesce=False,
            )
            self._wait_for_task(flush_task)
            self.remove_snapshot(vm_name, flush_name)

            logger.info("Re-enabling CBT for VM '%s' after reset.", vm_name)
            self.ensure_cbt_enabled(vm_name)

    def ensure_cbt_enabled(self, vm_name: str) -> bool:
        vm = self._get_vm(vm_name)
        if not vm:
            raise ValueError(f"VM '{vm_name}' not found on {self.host}.")

        config = getattr(vm, "config", None)
        if config is None:
            raise ValueError(f"VM '{vm_name}' does not expose configuration details.")

        controllers_by_key: dict[int, Any] = {}
        for device in getattr(getattr(config, "hardware", None), "device", []) or []:
            if _is_disk_controller_device(device):
                controllers_by_key[int(device.key)] = device

        extra_config_values = {
            str(opt.key): getattr(opt, "value", None)
            for opt in (getattr(config, "extraConfig", None) or [])
        }
        global_cbt_enabled = bool(getattr(config, "changeTrackingEnabled", False))
        global_extra_enabled = _is_truthy_vmware_flag(extra_config_values.get("ctkEnabled"))
        extra_config: list[Any] = []
        missing_disk_keys: list[str] = []
        for device in getattr(getattr(config, "hardware", None), "device", []) or []:
            if not _is_virtual_disk_device(device):
                continue
            controller = controllers_by_key.get(int(device.controllerKey))
            bus_number = getattr(controller, "busNumber", None) if controller is not None else None
            unit_number = getattr(device, "unitNumber", None)
            if bus_number is None or unit_number is None:
                continue
            key = f"{_vmx_controller_prefix(controller)}{int(bus_number)}:{int(unit_number)}.ctkEnabled"
            if _is_truthy_vmware_flag(extra_config_values.get(key)):
                continue
            missing_disk_keys.append(key)
            extra_config.append(
                vim.option.OptionValue(
                    key=key,
                    value="true",
                )
            )

        if global_cbt_enabled and global_extra_enabled and not missing_disk_keys:
            logger.info("CBT is already enabled for VM '%s'.", vm_name)
            return False

        logger.info(
            "Enabling CBT for VM '%s' (global_enabled=%s, global_extra=%s, missing_disk_keys=%s).",
            vm_name,
            global_cbt_enabled,
            global_extra_enabled,
            missing_disk_keys,
        )
        config_spec = vim.vm.ConfigSpec(
            changeTrackingEnabled=True,
            extraConfig=[
                vim.option.OptionValue(key="ctkEnabled", value="true"),
                *extra_config,
            ],
        )
        task = vm.ReconfigVM_Task(spec=config_spec)
        self._wait_for_task(task)
        logger.info("CBT enabled for VM '%s'.", vm_name)
        return True

    def get_snapshot_change_ids(self, vm_name: str, snapshot_name: str) -> List[Dict[str, Any]]:
        vm = self._get_vm(vm_name)
        if not vm:
            raise ValueError(f"VM '{vm_name}' not found on {self.host}.")

        snapshot_list = vm.snapshot.rootSnapshotList if vm.snapshot else []
        target_snap = self._find_snapshot(snapshot_list, snapshot_name)
        if not target_snap:
            raise ValueError(f"Snapshot '{snapshot_name}' not found.")

        snapshot_ref = getattr(target_snap, "snapshot", None)
        snapshot_config = getattr(snapshot_ref, "config", None) or getattr(target_snap, "config", None)
        snapshot_hardware = getattr(snapshot_config, "hardware", None)
        if snapshot_hardware is None:
            raise ValueError(f"Snapshot '{snapshot_name}' does not expose hardware details.")

        change_ids: list[dict[str, Any]] = []
        for device in getattr(snapshot_hardware, "device", []) or []:
            if not isinstance(device, vim.vm.device.VirtualDisk):
                continue
            backing = getattr(device, "backing", None)
            change_ids.append(
                {
                    "disk_label": getattr(getattr(device, "deviceInfo", None), "label", ""),
                    "datastore_path": str(getattr(backing, "fileName", "") or ""),
                    "change_id": str(getattr(backing, "changeId", "") or ""),
                    "uuid": getattr(backing, "uuid", None),
                    "controller_key": getattr(device, "controllerKey", None),
                    "unit_number": getattr(device, "unitNumber", None),
                    "key": getattr(device, "key", None),
                    "capacity_bytes": _disk_size_bytes(device),
                }
            )
        return change_ids

    def _snapshot_disk(self, vm_name: str, snapshot_name: str, disk_key: int) -> tuple[Any, Any, int]:
        vm = self._get_vm(vm_name)
        if not vm:
            raise ValueError(f"VM '{vm_name}' not found on {self.host}.")

        snapshot_list = vm.snapshot.rootSnapshotList if vm.snapshot else []
        target_snap = self._find_snapshot(snapshot_list, snapshot_name)
        if not target_snap:
            raise ValueError(f"Snapshot '{snapshot_name}' not found.")

        snapshot_ref = getattr(target_snap, "snapshot", None)
        if snapshot_ref is None:
            raise ValueError(f"Snapshot '{snapshot_name}' does not expose a snapshot reference.")

        disk_capacity = 0
        for device in getattr(getattr(vm.config, "hardware", None), "device", []) or []:
            if isinstance(device, vim.vm.device.VirtualDisk) and int(getattr(device, "key", -1)) == int(disk_key):
                disk_capacity = _disk_size_bytes(device)
                break
        return vm, snapshot_ref, disk_capacity

    def check_change_id(self, vm_name: str, snapshot_name: str, disk_key: int, change_id: str) -> None:
        vm, snapshot_ref, disk_capacity = self._snapshot_disk(vm_name, snapshot_name, disk_key)
        vm.QueryChangedDiskAreas(
            snapshot=snapshot_ref,
            deviceKey=int(disk_key),
            startOffset=max(disk_capacity - SECTOR_BYTES, 0),
            changeId=change_id,
        )

    def query_changed_disk_areas(
        self,
        vm_name: str,
        snapshot_name: str,
        disk_key: int,
        change_id: str,
    ) -> List[Dict[str, int]]:
        vm, snapshot_ref, disk_capacity = self._snapshot_disk(vm_name, snapshot_name, disk_key)

        changed_areas: list[dict[str, int]] = []
        start_offset = 0
        while True:
            change_info = vm.QueryChangedDiskAreas(
                snapshot=snapshot_ref,
                deviceKey=int(disk_key),
                startOffset=start_offset,
                changeId=change_id,
            )
            for area in getattr(change_info, "changedArea", []) or []:
                changed_areas.append(
                    {
                        "offset": int(getattr(area, "start", 0) or 0),
                        "length": int(getattr(area, "length", 0) or 0),
                    }
                )

            covered_start = int(getattr(change_info, "startOffset", start_offset) or start_offset)
            covered_length = int(getattr(change_info, "length", 0) or 0)
            next_offset = covered_start + covered_length
            if covered_length <= 0 or next_offset <= start_offset:
                break
            if disk_capacity and next_offset >= disk_capacity:
                break
            start_offset = next_offset

        logger.info(
            "Collected %d changed area(s) for VM '%s' disk key %s from changeId %s.",
            len(changed_areas),
            vm_name,
            disk_key,
            change_id,
        )
        return changed_areas

    def get_vm_disks(self, vm_name: str) -> List[Dict[str, Any]]:
        vm = self._get_vm(vm_name)
        if not vm:
            raise ValueError(f"VM '{vm_name}' not found on {self.host}.")

        disks = self._collect_disks(vm)
        logger.info("Collected %d disk(s) for VM '%s'.", len(disks), vm_name)
        return disks

    def get_vm_restore_metadata(self, vm_name: str) -> Dict[str, Any]:
        vm = self._get_vm(vm_name)
        if not vm:
            raise ValueError(f"VM '{vm_name}' not found on {self.host}.")

        summary = vm.summary
        config = vm.config
        runtime = summary.runtime
        host = getattr(runtime, "host", None)
        firmware = _normalize_vm_firmware(getattr(config, "firmware", None))
        if firmware is None and getattr(config, "firmware", None) not in (None, ""):
            logger.warning(
                "VM '%s' reported unsupported firmware value %r; excluding it from restore metadata.",
                vm_name,
                getattr(config, "firmware", None),
            )

        adapters: list[dict[str, Any]] = []
        # Track the lowest-bus-number SCSI controller: create_vm_shell recreates
        # exactly one SCSI controller (busNumber 0) and attaches every disk to
        # it, so that is the one controller type worth preserving.
        scsi_controller_type: str | None = None
        scsi_controller_bus_number: int | None = None
        for device in config.hardware.device:
            if isinstance(device, vim.vm.device.VirtualEthernetCard):
                network_name = _nic_network_name(vm, device)
                address_type = str(getattr(device, "addressType", "") or "").strip().lower()
                adapters.append(
                    {
                        "label": getattr(device.deviceInfo, "label", "Network adapter"),
                        "network": str(network_name) if network_name is not None else "",
                        "connected": bool(getattr(device.connectable, "startConnected", True)),
                        "mac": normalized_mac(getattr(device, "macAddress", None)),
                        "address_type": address_type if address_type in MAC_ADDRESS_TYPES else None,
                        "model": nic_model(device),
                        "allow_guest_control": bool(getattr(device.connectable, "allowGuestControl", True)),
                    }
                )
                continue
            controller_type_name = _scsi_controller_type_name(device)
            if controller_type_name is not None:
                bus_number = getattr(device, "busNumber", None)
                if scsi_controller_bus_number is None or (
                    bus_number is not None and bus_number < scsi_controller_bus_number
                ):
                    scsi_controller_type = controller_type_name
                    scsi_controller_bus_number = bus_number

        boot_options = getattr(config, "bootOptions", None)
        raw_secure_boot = getattr(boot_options, "efiSecureBootEnabled", None)
        secure_boot_enabled = bool(raw_secure_boot) if raw_secure_boot is not None else None
        hardware = config.hardware
        auto_cores = getattr(hardware, "autoCoresPerSocket", None)

        return {
            "name": summary.config.name,
            "instance_uuid": getattr(config, "instanceUuid", None),
            "guest_id": getattr(config, "guestId", None) or "otherGuest64",
            "firmware": firmware,
            "secure_boot_enabled": secure_boot_enabled,
            "scsi_controller_type": scsi_controller_type,
            "guest_os": summary.config.guestFullName,
            "num_cpu": summary.config.numCpu,
            "cores_per_socket": int(getattr(hardware, "numCoresPerSocket", 0) or 0) or None,
            **({"auto_cores_per_socket": bool(auto_cores)} if auto_cores is not None else {}),
            "tpm_enabled": has_tpm(hardware.device),
            "memory_mb": summary.config.memorySizeMB,
            "power_state": str(summary.runtime.powerState),
            "source_host": getattr(host, "name", None),
            "notes": str(getattr(config, "annotation", None) or ""),
            "highly_available": bool(getattr(getattr(runtime, "dasVmProtection", None), "dasProtected", False)),
            "network_adapters": adapters,
            "guest_network": reported_guest_network(vm),
            "boot_order": _boot_order_entries(config),
            **recorded_vm_settings(config),
        }

    def list_hosts(self) -> list[dict[str, Any]]:
        hosts = self._retrieve_properties(
            vim.HostSystem, ["name", "datastore", "network", "parent", "config.network.dnsConfig.hostName"]
        )
        datastores = {
            str(getattr(obj, "_moId", "")): props
            for obj, props in self._retrieve_properties(vim.Datastore, ["name", "summary.capacity", "summary.freeSpace"])
        }
        network_names = self._names_by_moid(vim.Network)
        cluster_names = self._names_by_moid(vim.ClusterComputeResource)
        datacenter_by_host: dict[str, str] = {}
        for datacenter, datacenter_name in self._named_objects(vim.Datacenter):
            for host in self._names_by_moid(vim.HostSystem, root=datacenter):
                datacenter_by_host.setdefault(host, datacenter_name)
        items: list[dict[str, Any]] = []
        for host, props in hosts:
            host_datastores = [
                datastores.get(str(getattr(ref, "_moId", ""))) or {} for ref in (props.get("datastore") or [])
            ]
            datastore_names = sorted(str(ds["name"]) for ds in host_datastores if ds.get("name"))
            datastore_capacity: dict[str, dict[str, int | None]] = {}
            for ds in host_datastores:
                name = ds.get("name")
                if not name:
                    continue
                capacity = ds.get("summary.capacity")
                free = ds.get("summary.freeSpace")
                if capacity is None and free is None:
                    continue
                datastore_capacity[str(name)] = {
                    "capacity_bytes": int(capacity) if capacity is not None else None,
                    "free_bytes": int(free) if free is not None else None,
                }
            parent = props.get("parent")
            cluster = (
                cluster_names.get(str(getattr(parent, "_moId", ""))) or "cluster"
                if isinstance(parent, vim.ClusterComputeResource)
                else None
            )
            items.append(
                {
                    "name": props.get("name"),
                    "dns_name": _display_dns_name(props.get("config.network.dnsConfig.hostName")),
                    "datacenter": datacenter_by_host.get(str(getattr(host, "_moId", ""))),
                    "cluster": cluster,
                    "datastores": datastore_names,
                    "datastore_capacity": datastore_capacity,
                    "networks": sorted(
                        {
                            network_names[str(getattr(ref, "_moId", ""))]
                            for ref in (props.get("network") or [])
                            if network_names.get(str(getattr(ref, "_moId", "")))
                        }
                    ),
                }
            )
        items.sort(key=lambda item: item["name"])
        return items

    @staticmethod
    def _host_cluster(host: Any) -> Optional[Any]:
        """Return the ClusterComputeResource a host belongs to, else None.

        A host that is part of a cluster has a ``vim.ClusterComputeResource`` as
        its direct parent; a standalone host's parent is a plain
        ``vim.ComputeResource``.
        """
        parent = getattr(host, "parent", None)
        if isinstance(parent, vim.ClusterComputeResource):
            return parent
        return None

    @staticmethod
    def _host_network_names(host: Any) -> List[str]:
        """Port groups reachable from a host, across all of its virtual switches.

        A port group lives on one host's vSwitch (standard switches are per-host),
        so this is what scopes a restore's network mapping: without it the wizard
        offers every port group in the inventory, including ones the chosen host
        has no switch for. Returns [] when the host can't be queried — callers
        read an empty list as "scope unknown" and fall back to offering all.
        """
        try:
            return sorted(
                {
                    str(network.name)
                    for network in (getattr(host, "network", None) or [])
                    if getattr(network, "name", None)
                }
            )
        except Exception:  # unreachable host / bare MoRef — not worth failing discovery
            return []

    @staticmethod
    def _host_dns_name(host: Any) -> Optional[str]:
        """The host's configured DNS name, for display only.

        Hosts added to vCenter by address are named after their IP, which is all
        the inventory tree can otherwise show. Returns None when the name is
        absent or a placeholder, so callers fall back to vCenter's own name.
        """
        try:
            name = host.config.network.dnsConfig.hostName
        except Exception:  # unreachable host / bare MoRef — display is not worth failing on
            return None
        return _display_dns_name(name)

    @staticmethod
    def _cluster_label(cluster: Any) -> str:
        # ``name`` is a server-backed property; on a bare MoRef (or if the
        # session has gone away) reading it can raise -- fall back to a generic
        # label so callers always get a usable string.
        try:
            name = getattr(cluster, "name", None)
        except Exception:
            name = None
        return str(name) if name else "cluster"

    def compute_resource_name(self, host_name: str) -> str | None:
        host = self._get_host(host_name)
        parent = getattr(host, "parent", None) if host is not None else None
        return str(getattr(parent, "name", "") or "") or None

    def clustered_host_name(self) -> Optional[str]:
        """Return the name of the cluster the endpoint's host belongs to.

        Walks every ``HostSystem`` visible on this connection and returns the
        cluster name of the first one whose parent is a
        ``vim.ClusterComputeResource``; returns ``None`` if no host is part of a
        cluster. Callers that only want to reject *standalone ESXi hosts* added
        to a cluster should gate this on ``get_service_type() == "HostAgent"`` --
        a vCenter endpoint is the supported way to back up clustered hosts.
        """
        if self.si is None:
            raise ValueError("Not connected")
        content = self.si.RetrieveContent()
        container = content.viewManager.CreateContainerView(
            content.rootFolder, [vim.HostSystem], True
        )
        try:
            for host in container.view:
                cluster = self._host_cluster(host)
                if cluster is not None:
                    return self._cluster_label(cluster)
            return None
        finally:
            container.Destroy()

    def managed_host(self) -> dict[str, str]:
        if self.si is None:
            raise ValueError("Not connected")
        content = self.si.RetrieveContent()
        container = content.viewManager.CreateContainerView(content.rootFolder, [vim.HostSystem], True)
        try:
            for host in container.view:
                summary = getattr(host, "summary", None)
                hardware = getattr(summary, "hardware", None)
                return {
                    "management_server": str(getattr(summary, "managementServerIp", "") or ""),
                    "uuid": str(getattr(hardware, "uuid", "") or ""),
                }
            return {"management_server": "", "uuid": ""}
        finally:
            container.Destroy()

    def cluster_of_host(self, uuid: str, address: str) -> str | None:
        if self.si is None:
            raise ValueError("Not connected")
        index = self.si.RetrieveContent().searchIndex
        hosts = list(index.FindAllByUuid(None, uuid, False, False) or []) if uuid else []
        host = hosts[0] if len(hosts) == 1 else None
        if host is None and address:
            try:
                ipaddress.ip_address(address)
                host = index.FindByIp(None, address, False)
            except ValueError:
                host = index.FindByDnsName(None, address, False)
        if host is None:
            raise LookupError(f"it does not list ESXi host {address or uuid} to the account registered for it")
        cluster = self._host_cluster(host)
        return self._cluster_label(cluster) if cluster is not None else None

    def _datastore_folder_exists(self, datastore: Any, folder: str) -> bool:
        browser = getattr(datastore, "browser", None)
        if browser is None:
            return False
        spec = vim.host.DatastoreBrowser.SearchSpec(matchPattern=[folder], query=[vim.host.DatastoreBrowser.FolderQuery()])
        task = browser.SearchDatastore_Task(datastorePath=f"[{datastore.name}]", searchSpec=spec)
        self._wait_for_task(task)
        found = getattr(getattr(task, "info", None), "result", None)
        return any(str(getattr(item, "path", "")) == folder for item in getattr(found, "file", None) or [])

    def create_vm_shell(self, *, vm_name: str, **kwargs: Any) -> dict[str, Any]:
        self._session_vm = None
        with vm_name_being_created(self.host, vm_name):
            created = self._create_vm_shell(vm_name=vm_name, **kwargs)
        if created.get("vm_moref"):
            self._session_vm = (vm_name, str(created["vm_moref"]))
        return created

    def _create_vm_shell(
        self,
        *,
        vm_name: str,
        host_name: str,
        datastore_name: str,
        config_metadata: Dict[str, Any],
        disk_layout: List[Dict[str, Any]] | None = None,
        disk_placements: list[dict[str, Any]] | None = None,
        create_disks: bool = True,
        keep_mac_addresses: bool = False,
        add_tpm: bool = True,
    ) -> Dict[str, Any]:
        host = self._get_host(host_name)
        if host is None:
            raise ValueError(f"Host '{host_name}' not found on {self.host}.")

        if self._get_vm(vm_name):
            raise ValueError(f"VM '{vm_name}' already exists on {self.host}.")

        datacenter = self._get_datacenter(host)
        if datacenter is None:
            raise ValueError(f"Unable to determine datacenter for host '{host_name}'.")

        def _datastore_on_host(name: str) -> Any:
            for candidate in getattr(host, "datastore", []) or []:
                if getattr(candidate, "name", None) == name:
                    return candidate
            raise ValueError(f"Datastore '{name}' is not accessible from host '{host_name}'.")

        datastore = _datastore_on_host(datastore_name)
        folder = _sanitize_path_segment(vm_name)
        for used_name in sorted({datastore_name, *(str((disk or {}).get("datastore_name") or "").strip() for disk in disk_layout or [])} - {""}):
            used = datastore if used_name == datastore_name else _datastore_on_host(used_name)
            if self._datastore_folder_exists(used, folder):
                raise ValueError(
                    f"Folder [{used_name}] {folder} already exists, so VM '{vm_name}' is not created there: it may hold "
                    "the files of another VM. Choose another name, or remove the folder if nothing uses it."
                )

        compute_resource = getattr(host, "parent", None)
        resource_pool = getattr(compute_resource, "resourcePool", None)
        if resource_pool is None:
            raise ValueError(f"Host '{host_name}' does not expose a resource pool.")

        disk_layout = disk_layout or []
        device_changes: list[Any] = []
        if disk_placements:
            if disk_layout and len(disk_layout) != len(disk_placements):
                raise ValueError(
                    f"Restore of '{vm_name}' has {len(disk_layout)} disk(s) to create but "
                    f"{len(disk_placements)} disk placement(s)."
                )
            controllers, disk_slots = _plan_disk_controllers(disk_placements)
            controller_specs, controller_keys = _disk_controller_specs(controllers)
            device_changes.extend(controller_specs)
            requested_scsi_controller_type = None
            disk_controllers = [f"{disk_controller_display_name(name)} {bus}" for name, bus in controllers]
        else:
            requested_scsi_controller_type = str(
                config_metadata.get("scsi_controller_type") or _DEFAULT_SCSI_CONTROLLER_TYPE
            ).strip().lower()
            scsi_controller_class = _scsi_controller_class_for_type(requested_scsi_controller_type)

            scsi_spec = vim.vm.device.VirtualDeviceSpec()
            scsi_spec.operation = vim.vm.device.VirtualDeviceSpec.Operation.add
            scsi_controller = scsi_controller_class()
            scsi_controller.key = 1000
            scsi_controller.busNumber = 0
            scsi_controller.sharedBus = vim.vm.device.VirtualSCSIController.Sharing.noSharing
            scsi_spec.device = scsi_controller
            device_changes.append(scsi_spec)
            disk_controllers = [f"{disk_controller_display_name(_scsi_controller_type_name(scsi_controller))} 0"]

        # What became of each adapter, so the restore can report it: an adapter
        # whose network is missing on the host is left out of the VM, and
        # before this list existed that only showed up as a server-log warning.
        restored_adapters: list[dict[str, Any]] = []
        hardware_notes: list[dict[str, str]] = []
        guest_id = str(config_metadata.get("guest_id") or "otherGuest64")
        adapters = [adapter for adapter in config_metadata.get("network_adapters", []) if isinstance(adapter, dict)]
        offered = (
            guest_nic_models(getattr(compute_resource, "environmentBrowser", None), guest_id)
            if any(adapter.get("model") for adapter in adapters)
            else None
        )
        for adapter in adapters:
            model, model_note = plan_nic_model(adapter, offered, guest_id)
            if model_note:
                hardware_notes.append({"code": "nic_model_not_kept", "message": model_note})
            mac = normalized_mac(adapter.get("mac")) if keep_mac_addresses else None
            mac_problem = manual_mac_problem(mac) if mac else None
            if mac_problem:
                hardware_notes.append(
                    {"code": "mac_address_not_kept", "message": f"{adapter.get('label') or 'Network adapter'} gets a new MAC address: {mac_problem}"}
                )
                mac = None
            nic_spec = self._build_nic_spec(datacenter, host, {**adapter, "create_model": model, "manual_mac": mac})
            if nic_spec is not None:
                device_changes.append(nic_spec)
            restored_adapters.append(
                {
                    "label": adapter.get("label"),
                    "network": str(adapter.get("network") or "").strip() or None,
                    "source_network": adapter.get("source_network"),
                    "connected": bool(adapter.get("connected", True)),
                    "attached": nic_spec is not None,
                    "model": model if adapter.get("model") else None,
                    "mac": mac,
                }
            )

        created_disk_paths: list[str] = []
        planned_disks: list[dict[str, Any]] = []
        for index, disk in enumerate(disk_layout, start=1):
            if disk_placements:
                type_name, bus, unit_number = disk_slots[index - 1]
                controller_key = controller_keys[(type_name, bus)]
            else:
                controller_key = scsi_controller.key
                type_name, bus = str(_disk_controller_type_name(scsi_controller) or ""), 0
                unit_number = index - 1
                if unit_number >= 7:
                    unit_number += 1

            capacity_gb = float(disk.get("capacity_gb") or 1)
            disk_name = str(disk.get("file_name") or f"{index:02d}-disk.vmdk")
            disk_datastore_name = str(disk.get("datastore_name") or "").strip() or datastore_name
            disk_datastore = datastore if disk_datastore_name == datastore_name else _datastore_on_host(disk_datastore_name)
            disk_path = str(disk.get("path") or "") or f"[{disk_datastore_name}] {_sanitize_path_segment(vm_name)}/{disk_name}"

            disk_spec = vim.vm.device.VirtualDeviceSpec()
            disk_spec.operation = vim.vm.device.VirtualDeviceSpec.Operation.add
            disk_spec.fileOperation = vim.vm.device.VirtualDeviceSpec.FileOperation.create

            virtual_disk = vim.vm.device.VirtualDisk()
            virtual_disk.key = -1000 - index
            virtual_disk.controllerKey = controller_key
            virtual_disk.unitNumber = unit_number
            virtual_disk.capacityInKB = int(capacity_gb * 1024 * 1024)
            virtual_disk.deviceInfo = vim.Description()
            virtual_disk.deviceInfo.label = str(disk.get("label") or f"Hard disk {index}")
            virtual_disk.deviceInfo.summary = disk_path

            backing = vim.vm.device.VirtualDisk.FlatVer2BackingInfo()
            backing.fileName = disk_path
            backing.datastore = disk_datastore
            backing.diskMode = "persistent"
            requested_thin = disk.get("thin_provisioned")
            backing.thinProvisioned = True if requested_thin is None else bool(requested_thin)
            if not backing.thinProvisioned:
                backing.eagerlyScrub = bool(disk.get("eager_zeroed"))
            source_disk_uuid = _normalize_disk_uuid(disk.get("disk_uuid"))
            if source_disk_uuid:
                backing.uuid = source_disk_uuid
            virtual_disk.backing = backing

            disk_spec.device = virtual_disk
            if create_disks:
                device_changes.append(disk_spec)
            created_disk_paths.append(disk_path)
            planned_disks.append(
                {
                    "path": disk_path,
                    "controller_type": type_name,
                    "bus": bus,
                    "unit": unit_number,
                    "label": virtual_disk.deviceInfo.label,
                    "disk_uuid": source_disk_uuid,
                    "thin_requested": bool(backing.thinProvisioned),
                }
            )

        cdrom_specs, cdrom_drives, cdrom_notes = plan_cdrom_drives(
            config_metadata.get("cdrom_drives"),
            dict(controller_keys) if disk_placements else {},
            set(disk_slots) if disk_placements else set(),
        )
        hardware_notes.extend({"code": "cdrom_not_restored", "message": note} for note in cdrom_notes)
        video_spec = video_card_spec(config_metadata.get("video_card"))
        setting_changes = [*cdrom_specs, *([video_spec] if video_spec is not None else [])]
        with_settings = bool(setting_changes) or any(key in config_metadata for key in _RECORDED_SETTING_KEYS)

        vm_path = f"[{datastore_name}] {folder}/{folder}.vmx"
        source_firmware = config_metadata.get("firmware")
        requested_firmware = _normalize_vm_firmware(source_firmware)
        if requested_firmware is None:
            normalized_source = str(source_firmware or "").strip()
            if normalized_source:
                raise ValueError(
                    f"Unsupported VM firmware value in restore metadata for '{vm_name}': {source_firmware!r}"
                )
            requested_firmware = "bios"
            logger.warning(
                "Source firmware is missing from restore point metadata; falling back to default firmware '%s'.",
                requested_firmware,
            )
        logger.info(
            "Creating VM shell '%s' on host '%s' with source firmware '%s' and requested firmware '%s'.",
            vm_name,
            host_name,
            _normalize_vm_firmware(source_firmware) or "missing",
            requested_firmware,
        )
        annotation = str(config_metadata.get("annotation") or f"Restored from backup on {self.host}")
        config_spec = vim.vm.ConfigSpec(
            name=vm_name,
            guestId=str(config_metadata.get("guest_id") or "otherGuest64"),
            memoryMB=int(config_metadata.get("memory_mb") or 1024),
            numCPUs=int(config_metadata.get("num_cpu") or 1),
            files=vim.vm.FileInfo(vmPathName=vm_path),
            deviceChange=device_changes,
            annotation=annotation,
        )
        config_spec.firmware = requested_firmware
        if not config_metadata.get("auto_cores_per_socket"):
            cores_per_socket, cores_note = plan_cores_per_socket(config_spec.numCPUs, config_metadata.get("cores_per_socket"))
            if cores_per_socket:
                config_spec.numCoresPerSocket = cores_per_socket
            if cores_note:
                hardware_notes.append({"code": "cores_per_socket_not_kept", "message": cores_note})
        tpm_added = False
        if config_metadata.get("tpm_enabled") and add_tpm:
            obstacle = tpm_obstacle(
                self.si.RetrieveContent(), compute_resource, requested_firmware, self.get_service_type() == "VirtualCenter"
            )
            if obstacle:
                hardware_notes.append({"code": "vtpm_not_restored", "message": f"The source VM had a vTPM, the restored VM has none: {obstacle}"})
            else:
                tpm_added = True

        # Secure Boot only applies to EFI firmware; vCenter rejects/ignores it
        # on a BIOS VM, so a source value of True on a non-EFI restore target
        # (e.g. an explicit firmware override) is dropped rather than sent.
        requested_secure_boot = config_metadata.get("secure_boot_enabled")
        if requested_secure_boot is not None:
            if requested_firmware == "efi":
                config_spec.bootOptions = vim.vm.BootOptions(efiSecureBootEnabled=bool(requested_secure_boot))
            elif requested_secure_boot:
                logger.warning(
                    "Source VM '%s' had Secure Boot enabled but restore firmware is '%s'; "
                    "Secure Boot requires EFI and will not be enabled on the restored VM.",
                    vm_name,
                    requested_firmware,
                )
        logger.info(
            "Creating VM shell '%s' with disk controllers %s and Secure Boot requested=%s.",
            vm_name,
            ", ".join(disk_controllers),
            requested_secure_boot,
        )

        plans = [
            (use_tpm, use_settings)
            for use_tpm in ((True, False) if tpm_added else (False,))
            for use_settings in ((True, False) if with_settings else (False,))
        ]
        refused: dict[str, Exception] = {}
        for use_tpm, use_settings in plans:
            config_spec.deviceChange = [
                *device_changes,
                *(setting_changes if use_settings else []),
                *([new_tpm_spec()] if use_tpm else []),
            ]
            for attribute in _SETTING_ATTRIBUTES:
                setattr(config_spec, attribute, None)
            latency_notes = apply_vm_settings(config_spec, config_metadata) if use_settings else []
            try:
                vm = self._wait_for_task(datacenter.vmFolder.CreateVM_Task(config=config_spec, pool=resource_pool, host=host))
                break
            except RuntimeError as exc:
                if (use_tpm, use_settings) == plans[-1] or self._get_vm(vm_name) is not None:
                    raise self._shell_failure(exc, vm_name, host_name, annotation, disk_placements, disk_controllers) from exc
                if use_tpm:
                    refused.setdefault("tpm", exc)
                if use_settings:
                    refused.setdefault("settings", exc)
                logger.warning("vCenter did not create VM '%s' (%s); creating it with less of the source's hardware", vm_name, exc)
        hardware_notes.extend({"code": "latency_sensitivity_not_kept", "message": note} for note in latency_notes)
        if tpm_added and not use_tpm:
            tpm_added = False
            hardware_notes.append(
                {"code": "vtpm_not_restored", "message": f"The source VM had a vTPM, the restored VM has none: vCenter did not create the VM with one ({refused['tpm']})"}
            )
        if with_settings and not use_settings:
            cdrom_drives = []
            hardware_notes.append(
                {
                    "code": "vm_settings_not_kept",
                    "message": f"vCenter did not create the VM with the source's {VM_SETTINGS} ({refused['settings']}): the VM has vCenter's defaults for them",
                }
            )
        if vm is None:
            raise VmCreationFailed(
                f"vCenter reported VM '{vm_name}' as created on {host_name} but did not return the VM",
                vm_name=vm_name,
                host_name=host_name,
                annotation=annotation,
            )
        resulting_firmware = _normalize_vm_firmware(
            getattr(getattr(vm, "config", None), "firmware", None)
        )
        if resulting_firmware is None and getattr(vm, "_moId", None):
            refreshed_vm = self._get_vm_by_moref(str(getattr(vm, "_moId", "") or ""))
            resulting_firmware = _normalize_vm_firmware(
                getattr(getattr(refreshed_vm, "config", None), "firmware", None)
            )
        logger.info(
            "Created VM shell '%s' on host '%s' with requested firmware '%s'; resulting firmware '%s'.",
            vm_name,
            host_name,
            requested_firmware,
            resulting_firmware or "unknown",
        )
        if resulting_firmware is not None and resulting_firmware != requested_firmware:
            created_moref = str(getattr(vm, "_moId", "") or "")
            if created_moref:
                try:
                    self.destroy_vm(vm_name, vm_moref=created_moref)
                except Exception:
                    logger.exception(
                        "Failed to remove VM shell '%s' (moRef=%s) after its firmware did not match.",
                        vm_name,
                        created_moref,
                    )
            raise RuntimeError(
                "Restored VM firmware mismatch for "
                f"'{vm_name}': requested {requested_firmware}, got {resulting_firmware}"
            )
        return {
            "vm_name": vm_name,
            "vm_moref": vm._moId,
            "host_name": host_name,
            "datastore_name": datastore_name,
            "disk_paths": created_disk_paths,
            "requested_firmware": requested_firmware,
            "restored_firmware": resulting_firmware,
            "requested_scsi_controller_type": requested_scsi_controller_type,
            "disk_controllers": disk_controllers,
            "requested_secure_boot": bool(requested_secure_boot) if requested_secure_boot is not None else None,
            "network_adapters": restored_adapters,
            "planned_disks": planned_disks,
            "cores_per_socket": int(getattr(config_spec, "numCoresPerSocket", 0) or 0) or None,
            "tpm_added": tpm_added,
            "cdrom_drives": cdrom_drives,
            "hardware_notes": [*hardware_notes, *([{"code": "vtpm_new", "message": TPM_ADDED}] if tpm_added else [])],
        }

    @staticmethod
    def _shell_failure(
        exc: Exception, vm_name: str, host_name: str, annotation: str, disk_placements: Any, disk_controllers: list[str]
    ) -> VmCreationFailed:
        message = (
            f"Could not create VM '{vm_name}' with the disk controllers it was backed up with ({', '.join(disk_controllers)}): {exc}"
            if disk_placements
            else str(exc)
        )
        return VmCreationFailed(message, vm_name=vm_name, host_name=host_name, annotation=annotation)

    def _vm_holding_access_lock(self, vm_name: str, vm_moref: str | None) -> Optional[Any]:
        return self._vm_object(vm_moref) if vm_moref else self._get_vm(vm_name)

    def _enable_methods(self, entity: Any, methods: List[str]) -> None:
        self._change_methods(
            "EnableMethods",
            entity,
            "".join(f"<method>{escape(method)}</method>" for method in methods),
            refused=f"vCenter refused to re-enable {', '.join(methods)}",
        )

    def _disable_methods(self, entity: Any, methods: List[str]) -> None:
        self._change_methods(
            "DisableMethods",
            entity,
            "".join(
                f"<method><method>{escape(method)}</method><reasonId>{escape(ACCESS_LOCK_SOURCE)}</reasonId></method>"
                for method in methods
            ),
            scope="<sessionScope>true</sessionScope>",
            refused=f"vCenter refused to disable {', '.join(methods)}",
        )

    def _change_methods(self, request: str, entity: Any, methods: str, *, refused: str, scope: str = "") -> None:
        stub = self.si._stub
        content = self.si.RetrieveContent()
        body = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<soapenv:Envelope xmlns:soapenv="http://schemas.xmlsoap.org/soap/envelope/"><soapenv:Body>'
            f'<{request} xmlns="urn:vim25">'
            f'<_this type="AuthorizationManager">{escape(content.authorizationManager._moId)}</_this>'
            f'<entity type="{escape(entity._wsdlName)}">{escape(entity._moId)}</entity>'
            f"{methods}<sourceId>{escape(ACCESS_LOCK_SOURCE)}</sourceId>{scope}"
            f"</{request}></soapenv:Body></soapenv:Envelope>"
        ).encode("utf-8")
        headers = {
            "Cookie": stub.cookie,
            "SOAPAction": stub.versionId,
            "Content-Type": "text/xml; charset=utf-8",
        }
        connection = stub.GetConnection()
        try:
            connection.request("POST", stub.path, body, headers)
            response = connection.getresponse()
            payload = response.read().decode("utf-8", errors="replace")
        except Exception:
            connection.close()
            raise
        stub.ReturnConnection(connection)
        if response.status != 200:
            fault = re.search(r"<faultstring>(.*?)</faultstring>", payload, re.S)
            raise RuntimeError(f"{refused}: {fault.group(1).strip() if fault else f'HTTP {response.status}'}")

    @_retry_on_expired_session
    def block_relocation(self, vm_moref: str) -> None:
        if self.get_service_type() == "HostAgent":
            return
        vm = self._vm_object(vm_moref)
        if vm is not None and ACCESS_LOCK_METHOD not in list(vm.disabledMethod or []):
            self._disable_methods(vm, [ACCESS_LOCK_METHOD])

    @_retry_on_expired_session
    def release_access_lock(self, vm_name: str, vm_moref: str | None = None) -> bool:
        if self.get_service_type() == "HostAgent":
            return False
        vm = self._vm_holding_access_lock(vm_name, vm_moref)
        if vm is None or ACCESS_LOCK_METHOD not in list(vm.disabledMethod or []):
            return False
        self._enable_methods(vm, [ACCESS_LOCK_METHOD])
        if ACCESS_LOCK_METHOD not in list(vm.disabledMethod or []):
            logger.info("Re-enabled %s on VM '%s', which a data mover left disabled.", ACCESS_LOCK_METHOD, vm_name)
            return True
        deadline = time.monotonic() + env_int("BACKUPSERVER_ACCESS_LOCK_SETTLE_SECONDS")
        while time.monotonic() < deadline:
            time.sleep(0.5)
            if ACCESS_LOCK_METHOD not in list(vm.disabledMethod or []):
                logger.info(
                    "%s on VM '%s' was blocked by vCenter's own task on the VM, not by a data mover; "
                    "it cleared when that task ended.",
                    ACCESS_LOCK_METHOD,
                    vm_name,
                )
                return False
        raise RuntimeError(f"vCenter still blocks {ACCESS_LOCK_METHOD} on VM '{vm_name}' after it was re-enabled")

    def remove_snapshot(self, vm_name: str, snapshot_name: str) -> None:
        vm = self._get_vm(vm_name)
        if not vm:
            raise ValueError(f"VM '{vm_name}' not found on {self.host}.")

        snapshot_list = vm.snapshot.rootSnapshotList if vm.snapshot else []
        target = self._find_snapshot(snapshot_list, snapshot_name)

        if not target:
            logger.warning(
                "Snapshot '%s' not found on VM '%s' - already removed or never created.",
                snapshot_name,
                vm_name,
            )
            return

        task = target.snapshot.RemoveSnapshot_Task(removeChildren=False)
        self._wait_for_task(task, limit_seconds=disk_task_seconds())
        logger.info("Snapshot '%s' removed from VM '%s'.", snapshot_name, vm_name)

    @_retry_on_expired_session
    def consolidate_disks(self, vm_name: str) -> bool:
        vm = self._get_vm(vm_name)
        if vm is None or not vm.runtime.consolidationNeeded:
            return False
        logger.warning("VM '%s' needs its disks consolidated after a snapshot was removed; consolidating.", vm_name)
        deadline = time.monotonic() + env_int("BACKUPSERVER_CONSOLIDATION_SETTLE_SECONDS")
        while True:
            try:
                self._wait_for_task(vm.ConsolidateVMDisks_Task(), limit_seconds=disk_task_seconds())
            except Exception as exc:
                if time.monotonic() >= deadline:
                    raise
                logger.info("Consolidating the disks of VM '%s' failed, retrying: %s", vm_name, exc)
            else:
                if not vm.runtime.consolidationNeeded:
                    logger.info("Consolidated the disks of VM '%s'.", vm_name)
                    return True
                if time.monotonic() >= deadline:
                    raise RuntimeError("vCenter finished the consolidation but still reports that the VM needs one")
            time.sleep(CONSOLIDATION_RETRY_SECONDS)

    def attach_existing_disk(
        self,
        vm_name: str,
        datastore_path: str,
        disk_label: str | None = None,
        disk_uuid: str | None = None,
        thin_provisioned: bool | None = None,
        eager_zeroed: bool = False,
        placement: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        vm = self._get_vm(vm_name)
        if not vm:
            raise ValueError(f"VM '{vm_name}' not found on {self.host}.")

        if placement:
            controller, unit_number = self._placement_slot(vm, vm_name, placement, disk_label or datastore_path)
        else:
            controller, unit_number = self._first_free_scsi_slot(vm, vm_name)

        disk_spec = vim.vm.device.VirtualDeviceSpec()
        disk_spec.operation = vim.vm.device.VirtualDeviceSpec.Operation.add

        disk = vim.vm.device.VirtualDisk()
        disk.key = -1
        disk.controllerKey = controller.key
        disk.unitNumber = unit_number
        disk.capacityInKB = 0
        disk.deviceInfo = vim.Description()
        disk.deviceInfo.label = disk_label or Path(datastore_path).stem
        disk.deviceInfo.summary = datastore_path

        backing = vim.vm.device.VirtualDisk.FlatVer2BackingInfo()
        backing.fileName = datastore_path
        backing.diskMode = "persistent"
        backing.thinProvisioned = True if thin_provisioned is None else bool(thin_provisioned)
        if not backing.thinProvisioned:
            backing.eagerlyScrub = bool(eager_zeroed)
        source_disk_uuid = _normalize_disk_uuid(disk_uuid)
        if source_disk_uuid:
            backing.uuid = source_disk_uuid
        disk.backing = backing
        disk_spec.device = disk

        spec = vim.vm.ConfigSpec(deviceChange=[disk_spec])
        task = vm.ReconfigVM_Task(spec=spec)
        self._wait_for_task(task)
        logger.info("Attached disk '%s' to VM '%s'.", datastore_path, vm_name)
        return {
            "datastore_path": datastore_path,
            "controller_key": controller.key,
            "unit_number": unit_number,
            "label": disk.deviceInfo.label,
        }

    @staticmethod
    def _first_free_scsi_slot(vm: Any, vm_name: str) -> tuple[Any, int]:
        controller = None
        used_unit_numbers: set[int] = set()
        for device in vm.config.hardware.device:
            if isinstance(device, vim.vm.device.VirtualSCSIController):
                controller = device
            if isinstance(device, vim.vm.device.VirtualDisk):
                unit_number = getattr(device, "unitNumber", None)
                if isinstance(unit_number, int):
                    used_unit_numbers.add(unit_number)

        if controller is None:
            raise ValueError(f"VM '{vm_name}' does not have a SCSI controller.")

        for candidate in range(16):
            if candidate == 7:
                continue
            if candidate not in used_unit_numbers:
                return controller, candidate
        raise ValueError(f"VM '{vm_name}' has no free SCSI unit slots.")

    @staticmethod
    def _placement_slot(vm: Any, vm_name: str, placement: dict[str, Any], disk_name: str) -> tuple[Any, int]:
        type_name = str(placement.get("controller_type") or "").strip().lower()
        bus = placement.get("controller_bus")
        unit_number = placement.get("unit_number")
        where = describe_disk_placement(placement)
        devices = list(vm.config.hardware.device)
        controller = next(
            (
                device
                for device in devices
                if _disk_controller_type_name(device) == type_name and getattr(device, "busNumber", None) == bus
            ),
            None,
        )
        if controller is None:
            raise ValueError(
                f"VM '{vm_name}' has no {disk_controller_display_name(type_name)} controller on bus {bus} "
                f"for {disk_name}, so it cannot go back to {where}."
            )
        for device in devices:
            if (
                isinstance(device, vim.vm.device.VirtualDisk)
                and getattr(device, "controllerKey", None) == controller.key
                and getattr(device, "unitNumber", None) == unit_number
            ):
                raise ValueError(f"{where} on VM '{vm_name}' is already taken, so {disk_name} cannot go back there.")
        return controller, unit_number

    def create_managed_disk(
        self,
        *,
        datastore_name: str,
        disk_path: str,
        capacity_gb: float,
        disk_type_code: int = VddkDiskType.VMFS_THIN,
        eager_zeroed: bool = False,
    ) -> dict[str, Any]:
        if self.si is None:
            raise ValueError("Not connected")

        datastore_name_from_path, folder, filename = _parse_datastore_path_for_api(disk_path)
        if datastore_name_from_path != datastore_name:
            raise ValueError(
                f"Disk path datastore '{datastore_name_from_path}' does not match '{datastore_name}'"
            )

        service_type = self.get_service_type()
        datacenter = None
        if service_type == "VirtualCenter":
            datastore = self._get_datastore(datastore_name)
            if datastore is None:
                raise ValueError(
                    f"Datastore '{datastore_name}' not found on {self.host} while creating managed disk"
                )
            datacenter = self._get_datacenter(datastore)
            if datacenter is None:
                raise ValueError(
                    f"Unable to determine datacenter for datastore '{datastore_name}' on {self.host}"
                )

        file_manager = self.si.RetrieveContent().fileManager
        if folder:
            folder_path = f"[{datastore_name}] {folder}"
            try:
                file_manager.MakeDirectory(
                    name=folder_path,
                    datacenter=datacenter,
                    createParentDirectories=True,
                )
            except vim.fault.FileAlreadyExists:
                pass

        spec = vim.VirtualDiskManager.FileBackedVirtualDiskSpec()
        spec.adapterType = "lsiLogic"
        spec.diskType = hostagent_disk_type_from_code(disk_type_code, eager_zeroed=eager_zeroed)
        spec.capacityKb = int(capacity_gb * 1024 * 1024)

        task = self.si.RetrieveContent().virtualDiskManager.CreateVirtualDisk_Task(
            name=disk_path,
            datacenter=datacenter,
            spec=spec,
        )
        self._wait_for_task(task, limit_seconds=disk_task_seconds())
        logger.info("Created managed disk '%s'.", disk_path)
        return {
            "datastore_path": disk_path,
            "capacity_gb": capacity_gb,
            "file_name": filename,
            "folder": folder,
            "disk_type_code": disk_type_code,
            "disk_type": spec.diskType,
        }

    def detach_disk(self, vm_name: str, datastore_path: str) -> bool:
        vm = self._get_vm(vm_name)
        if not vm:
            return False
        for device in vm.config.hardware.device:
            if not isinstance(device, vim.vm.device.VirtualDisk):
                continue
            backing = getattr(device, "backing", None)
            if str(getattr(backing, "fileName", "") or "") != datastore_path:
                continue
            device_spec = vim.vm.device.VirtualDeviceSpec()
            device_spec.operation = vim.vm.device.VirtualDeviceSpec.Operation.remove
            device_spec.device = device
            task = vm.ReconfigVM_Task(spec=vim.vm.ConfigSpec(deviceChange=[device_spec]))
            self._wait_for_task(task)
            logger.info("Detached disk '%s' from VM '%s'.", datastore_path, vm_name)
            return True
        return False

    def delete_managed_disk(self, disk_path: str) -> None:
        if self.si is None:
            raise ValueError("Not connected")

        datastore_name, _, _ = _parse_datastore_path_for_api(disk_path)
        datacenter = None
        if self.get_service_type() == "VirtualCenter":
            datastore = self._get_datastore(datastore_name)
            if datastore is None:
                raise ValueError(
                    f"Datastore '{datastore_name}' not found on {self.host} while deleting managed disk"
                )
            datacenter = self._get_datacenter(datastore)

        task = self.si.RetrieveContent().virtualDiskManager.DeleteVirtualDisk_Task(
            name=disk_path,
            datacenter=datacenter,
        )
        self._wait_for_task(task, limit_seconds=disk_task_seconds())
        logger.info("Deleted managed disk '%s'.", disk_path)

    def _vm_matches_orphan_cleanup_fallback(self, vm: Any, error: Exception) -> bool:
        connection_state = str(
            getattr(getattr(vm, "runtime", None), "connectionState", "") or ""
        ).lower()
        if connection_state in {"orphaned", "inaccessible", "invalid"}:
            return True

        message = str(error).lower()
        return any(
            marker in message
            for marker in (
                "file",
                "not found",
                "managedobjectnotfound",
                "has already been deleted",
                "cannot access",
                "inaccessible",
                "orphan",
            )
        )

    def remove_vm_left_by_failed_creation(
        self,
        failure: VmCreationFailed,
        *,
        wait_seconds: float = LEFT_VM_WAIT_SECONDS,
        poll_seconds: float = LEFT_VM_POLL_SECONDS,
    ) -> dict[str, Any]:
        deadline = time.monotonic() + wait_seconds
        found: str | None = None
        problem: str | None = None
        while True:
            vm = self._get_vm(failure.created_vm_name)
            if vm is not None:
                found = str(getattr(vm, "_moId", "") or "")
                annotation = getattr(getattr(vm, "config", None), "annotation", None)
                host_name = getattr(getattr(getattr(vm, "runtime", None), "host", None), "name", None)
                if annotation is not None and annotation != failure.created_annotation:
                    return {"state": "foreign", "moref": found}
                if annotation is not None and host_name == failure.created_host_name:
                    try:
                        self.destroy_vm(failure.created_vm_name, vm_moref=found)
                    except Exception as exc:
                        problem = _fault_message(exc)
                    if self._get_vm_by_moref(found) is None:
                        return {"state": "removed", "moref": found}
            if time.monotonic() >= deadline:
                break
            time.sleep(poll_seconds)
        if found:
            return {"state": "left", "moref": found, "problem": problem}
        return {"state": "none"}

    def destroy_vm(self, vm_name: str, vm_moref: str | None = None) -> None:
        service_type = self.get_service_type()
        vm = self._get_vm_by_moref(vm_moref) if vm_moref else self._get_vm(vm_name)
        if not vm:
            logger.warning(
                "VM '%s' (moRef=%s) not found on %s - nothing to destroy.",
                vm_name,
                vm_moref or "n/a",
                self.host,
            )
            return

        resolved_name = getattr(vm, "name", vm_name)
        resolved_moref = getattr(vm, "_moId", vm_moref or "n/a")
        power_state = getattr(getattr(vm, "runtime", None), "powerState", None)
        if power_state == vim.VirtualMachinePowerState.poweredOn:
            task = vm.PowerOffVM_Task()
            self._wait_for_task(task)

        try:
            task = vm.Destroy_Task()
            self._wait_for_task(task, limit_seconds=disk_task_seconds())
            logger.info(
                "Destroyed VM '%s' (moRef=%s) on %s via %s.",
                resolved_name,
                resolved_moref,
                self.host,
                service_type,
            )
            return
        except Exception as exc:
            if service_type != "VirtualCenter" or not self._vm_matches_orphan_cleanup_fallback(vm, exc):
                raise

            logger.warning(
                "Destroy_Task failed for VM '%s' (moRef=%s) on %s via %s: %s. "
                "Falling back to inventory unregister for orphaned/inaccessible VM cleanup.",
                resolved_name,
                resolved_moref,
                self.host,
                service_type,
                exc,
            )
            try:
                vm.Unregister()
            except Exception as unregister_exc:
                missing_markers = (
                    "not found",
                    "managedobjectnotfound",
                    "has already been deleted",
                )
                if any(marker in str(unregister_exc).lower() for marker in missing_markers):
                    logger.info(
                        "VM '%s' (moRef=%s) was already absent from vCenter inventory during unregister cleanup.",
                        resolved_name,
                        resolved_moref,
                    )
                    return
                raise RuntimeError(
                    "Failed to remove vCenter inventory object for "
                    f"VM '{resolved_name}' (moRef={resolved_moref}) after Destroy_Task failure: {unregister_exc}"
                ) from unregister_exc

            logger.info(
                "Unregistered VM '%s' (moRef=%s) from vCenter inventory after Destroy_Task failure.",
                resolved_name,
                resolved_moref,
            )

    def power_off_vm(self, vm_name: str, vm_moref: str | None = None) -> dict[str, Any]:
        """Power off a VM without destroying it — the standalone half of the
        inline PowerOffVM_Task step destroy_vm already performs, extracted
        for reuse by in-place restore's swap sequence (the original must be
        powered off before it's destroyed and replaced)."""
        vm = self._get_vm_by_moref(vm_moref or "") if vm_moref else None
        if vm is None:
            vm = self._get_vm(vm_name)
        if not vm:
            raise ValueError(f"VM '{vm_name}' not found on {self.host}.")

        resolved_name = getattr(vm, "name", vm_name)
        resolved_moref = getattr(vm, "_moId", vm_moref or "")
        power_state = getattr(getattr(vm, "runtime", None), "powerState", None)
        if power_state != vim.VirtualMachinePowerState.poweredOn:
            return {
                "vm_name": resolved_name,
                "vm_moref": resolved_moref,
                "power_state": "poweredOff",
                "changed": False,
            }

        task = vm.PowerOffVM_Task()
        self._wait_for_task(task)
        logger.info(
            "Powered off VM '%s' (moRef=%s) on %s.",
            resolved_name,
            resolved_moref,
            self.host,
        )
        return {
            "vm_name": resolved_name,
            "vm_moref": resolved_moref,
            "power_state": "poweredOff",
            "changed": True,
        }

    def apply_boot_order(
        self,
        vm_name: str,
        boot_order: list[dict[str, Any]],
        *,
        network_adapters: list[dict[str, Any]] | None = None,
        vm_moref: str | None = None,
    ) -> list[dict[str, Any]]:
        vm = self._get_vm_by_moref(vm_moref or "") if vm_moref else None
        if vm is None:
            vm = self._get_vm(vm_name)
        if not vm:
            raise ValueError(f"VM '{vm_name}' not found on {self.host}.")

        devices = list(vm.config.hardware.device)
        devices_by_key = {getattr(device, "key", None): device for device in devices}
        disks = [device for device in devices if isinstance(device, vim.vm.device.VirtualDisk)]
        network_cards = sorted(
            (device for device in devices if isinstance(device, vim.vm.device.VirtualEthernetCard)),
            key=lambda device: device.key,
        )
        adapters = [adapter for adapter in network_adapters or [] if isinstance(adapter, dict)]
        restored_labels = [str(adapter.get("label") or "") for adapter in adapters if adapter.get("attached", True)]
        dropped_labels = {str(adapter.get("label") or "") for adapter in adapters if not adapter.get("attached", True)}

        order: list[Any] = []
        report: list[dict[str, Any]] = []
        for entry in boot_order:
            if not isinstance(entry, dict):
                continue
            kind = entry.get("type")
            name = _boot_entry_name(entry)
            bootable = None
            reason = ""
            if kind == "disk":
                placement = {field: entry.get(field) for field in ("controller_type", "controller_bus", "unit_number")}
                device = next(
                    (
                        disk
                        for disk in disks
                        if placement["controller_type"] and _disk_placement(disk, devices_by_key) == placement
                    ),
                    None,
                ) or next(
                    (disk for disk in disks if entry.get("uuid") and getattr(disk.backing, "uuid", None) == entry["uuid"]),
                    None,
                )
                if device is None:
                    reason = "the restored VM has no such disk"
                else:
                    bootable = vim.vm.BootOptions.BootableDiskDevice(deviceKey=device.key)
            elif kind == "network":
                label = str(entry.get("label") or "")
                position = restored_labels.index(label) if label in restored_labels else None
                if position is not None and position < len(network_cards):
                    bootable = vim.vm.BootOptions.BootableEthernetDevice(deviceKey=network_cards[position].key)
                elif label in dropped_labels:
                    reason = "the adapter was not restored because its network is missing on the target host"
                else:
                    reason = "the restored VM has no such network adapter"
            elif kind == "cdrom":
                if any(isinstance(device, vim.vm.device.VirtualCdrom) for device in devices):
                    bootable = vim.vm.BootOptions.BootableCdromDevice()
                else:
                    reason = "the restored VM has no CD/DVD drive"
            elif kind == "floppy":
                if any(isinstance(device, vim.vm.device.VirtualFloppy) for device in devices):
                    bootable = vim.vm.BootOptions.BootableFloppyDevice()
                else:
                    reason = "the restored VM has no floppy drive"
            else:
                reason = f"boot device type {kind!r} is not known"
            if bootable is None:
                report.append({"device": name, "restored": False, "reason": reason})
            else:
                order.append(bootable)
                report.append({"device": name, "restored": True, "reason": None})

        if order:
            task = vm.ReconfigVM_Task(spec=vim.vm.ConfigSpec(bootOptions=vim.vm.BootOptions(bootOrder=order)))
            self._wait_for_task(task)
        return report

    def power_on_vm(self, vm_name: str, vm_moref: str | None = None) -> dict[str, Any]:
        vm = self._get_vm_by_moref(vm_moref or "") if vm_moref else None
        if vm is None:
            vm = self._get_vm(vm_name)
        if not vm:
            raise ValueError(f"VM '{vm_name}' not found on {self.host}.")

        resolved_name = getattr(vm, "name", vm_name)
        resolved_moref = getattr(vm, "_moId", vm_moref or "")
        power_state = getattr(getattr(vm, "runtime", None), "powerState", None)
        if power_state == vim.VirtualMachinePowerState.poweredOn:
            return {
                "vm_name": resolved_name,
                "vm_moref": resolved_moref,
                "power_state": "poweredOn",
                "changed": False,
            }

        task = vm.PowerOnVM_Task()
        self._wait_for_task(task)
        logger.info(
            "Powered on VM '%s' (moRef=%s) on %s.",
            resolved_name,
            resolved_moref,
            self.host,
        )
        return {
            "vm_name": resolved_name,
            "vm_moref": resolved_moref,
            "power_state": "poweredOn",
            "changed": True,
        }

    @_retry_on_expired_session
    def server_time(self) -> Any:
        return self.si.CurrentTime()

    @_retry_on_expired_session
    def vm_changes_since(self, vm_name: str, vm_moref: str | None, since: Any) -> list[tuple[str, str, Any]]:
        vm = self._get_vm_by_moref(vm_moref or "") if vm_moref else None
        if vm is None and not vm_moref:
            vm = self._get_vm(vm_name)
        on_host = self.get_service_type() == "HostAgent"
        if vm is not None:
            spec = vim.event.EventFilterSpec(
                entity=vim.event.EventFilterSpec.ByEntity(entity=vm, recursion="self"),
                time=vim.event.EventFilterSpec.ByTime(beginTime=since),
            )
        else:
            spec = vim.event.EventFilterSpec(
                time=vim.event.EventFilterSpec.ByTime(beginTime=since),
                type=[vim.event.VmPoweredOffEvent, vim.event.VmSuspendedEvent, vim.event.VmRemovedEvent, vim.event.TaskEvent],
            )
        try:
            events = self._events_matching(spec)
        except vim.fault.NotAuthenticated:
            raise
        except Exception:
            logger.warning("Could not read the events of VM %s on %s", vm_name, self.host, exc_info=True)
            events = []
        if vm is None:
            events = [
                event
                for event in events
                if str(getattr(getattr(getattr(event, "vm", None), "vm", None), "_moId", "") or "") == str(vm_moref or "")
            ]
        changes: list[tuple[str, str, Any]] = []
        removed: list[tuple[str, str, Any]] = []
        for event in events:
            action = ""
            if isinstance(event, vim.event.VmPoweredOffEvent):
                action = "powered off"
            elif isinstance(event, vim.event.VmSuspendedEvent):
                action = "suspended"
            elif isinstance(event, (vim.event.VmMigratedEvent, vim.event.VmRelocatedEvent)):
                action = "moved to another host or datastore"
            elif isinstance(event, vim.event.VmRemovedEvent):
                action = "deleted or removed from the inventory" if on_host else "removed from vCenter"
            elif isinstance(event, vim.event.TaskEvent):
                description = str(getattr(getattr(event, "info", None), "descriptionId", "") or "")
                action = {"VirtualMachine.destroy": "deleted", "VirtualMachine.unregister": "removed from the inventory"}.get(
                    description, ""
                )
            if not action:
                continue
            change = (action, str(getattr(event, "userName", "") or ""), getattr(event, "createdTime", None))
            if action == "removed from vCenter":
                removed.append(change)
            elif action not in [item[0] for item in changes]:
                changes.append(change)
        if removed and not any(item[0] in {"deleted", "removed from the inventory"} for item in changes):
            changes.append(removed[0])
        if vm is None and not changes:
            changes.append(("deleted or removed from the inventory", "", None))
        return changes

    def _events_matching(self, spec: Any) -> list[Any]:
        event_manager = self.si.RetrieveContent().eventManager
        try:
            events = list(event_manager.QueryEvents(spec) or [])
        except vmodl.fault.NotImplemented:
            collector = event_manager.CreateCollectorForEvents(spec)
            try:
                collector.RewindCollector()
                events = []
                while page := list(collector.ReadNextEvents(1000) or []):
                    events.extend(page)
            finally:
                collector.DestroyCollector()
        return sorted(events, key=lambda event: int(getattr(event, "key", 0) or 0))

    def adopt_restored_disk(self, vm_name: str, planned: dict[str, Any], vm_moref: str | None = None) -> dict[str, Any]:
        vm = self._get_vm_by_moref(vm_moref or "") if vm_moref else None
        if vm is None:
            vm = self._get_vm(vm_name)
        if not vm:
            raise ValueError(f"VM '{vm_name}' not found on {self.host}.")
        devices = list(vm.config.hardware.device)
        disk = next(
            (device for device in devices if isinstance(device, vim.vm.device.VirtualDisk) and device.backing.fileName == planned["path"]),
            None,
        )
        if disk is None:
            raise RuntimeError(f"abr-vmdk-tool restored {planned['path']}, but VM '{vm_name}' has no such disk")
        target = next(
            (
                device
                for device in devices
                if _disk_controller_type_name(device) == planned["controller_type"] and getattr(device, "busNumber", None) == planned["bus"]
            ),
            None,
        )
        if target is None:
            raise RuntimeError(
                f"VM '{vm_name}' has no {disk_controller_display_name(planned['controller_type'])} {planned['bus']} to attach {planned['path']} to"
            )
        source_uuid = _normalize_disk_uuid(planned.get("disk_uuid"))
        in_place = disk.controllerKey == target.key and disk.unitNumber == planned["unit"]
        if in_place and (not source_uuid or _normalize_disk_uuid(disk.backing.uuid) == source_uuid):
            return self._adopted(disk, target)
        datastore = disk.backing.datastore
        original = (disk.controllerKey, disk.unitNumber, disk.deviceInfo.label)
        self._wait_for_task(vm.ReconfigVM_Task(spec=vim.vm.ConfigSpec(deviceChange=[
            vim.vm.device.VirtualDeviceSpec(operation=vim.vm.device.VirtualDeviceSpec.Operation.remove, device=disk)
        ])))
        try:
            if source_uuid:
                self.set_disk_uuid(planned["path"], source_uuid, host=vm.runtime.host)
            self._attach_disk_file(vm, planned["path"], datastore, target.key, planned["unit"], planned.get("label") or disk.deviceInfo.label)
        except Exception:
            try:
                self._attach_disk_file(self._get_vm_by_moref(vm._moId) or vm, planned["path"], datastore, *original)
            except Exception:
                logger.exception("Could not put %s back on VM '%s' after moving it failed", planned["path"], vm_name)
            raise
        vm = self._get_vm_by_moref(vm._moId) or vm
        adopted = next(
            device for device in vm.config.hardware.device if isinstance(device, vim.vm.device.VirtualDisk) and device.backing.fileName == planned["path"]
        )
        logger.info(
            "Attached restored disk %s of VM '%s' to %s %s unit %s.",
            planned["path"],
            vm_name,
            disk_controller_display_name(planned["controller_type"]),
            planned["bus"],
            planned["unit"],
        )
        return self._adopted(adopted, target)

    def set_disk_uuid(self, path: str, disk_uuid: Any, *, host: Any = None, vm_name: str | None = None) -> None:
        uuid = _normalize_disk_uuid(disk_uuid)
        if not uuid:
            return
        if host is None and vm_name:
            vm = self._get_vm(vm_name)
            host = getattr(getattr(vm, "runtime", None), "host", None)
        self.si.RetrieveContent().virtualDiskManager.SetVirtualDiskUuid(
            name=path, datacenter=self._get_datacenter(host), uuid=_vcenter_disk_uuid(uuid)
        )

    def _attach_disk_file(self, vm: Any, path: str, datastore: Any, controller_key: int, unit: int, label: str) -> None:
        disk = vim.vm.device.VirtualDisk(
            key=-1,
            controllerKey=controller_key,
            unitNumber=unit,
            deviceInfo=vim.Description(label=label, summary=path),
            backing=vim.vm.device.VirtualDisk.FlatVer2BackingInfo(fileName=path, datastore=datastore, diskMode="persistent"),
        )
        self._wait_for_task(vm.ReconfigVM_Task(spec=vim.vm.ConfigSpec(deviceChange=[
            vim.vm.device.VirtualDeviceSpec(operation=vim.vm.device.VirtualDeviceSpec.Operation.add, device=disk)
        ])))

    @staticmethod
    def _adopted(disk: Any, controller: Any) -> dict[str, Any]:
        return {
            "path": disk.backing.fileName,
            "controller": f"{disk_controller_display_name(_disk_controller_type_name(controller))} {controller.busNumber}",
            "unit": disk.unitNumber,
            "thin": bool(getattr(disk.backing, "thinProvisioned", False)),
            "disk_uuid": _normalize_disk_uuid(disk.backing.uuid),
        }

    def rename_vm(self, vm_name: str, new_name: str, vm_moref: str | None = None) -> dict[str, Any]:
        """Rename a VM in place via Rename_Task — promotes an in-place
        restore's staging VM to the original's exact name once the original
        has been retired."""
        vm = self._get_vm_by_moref(vm_moref or "") if vm_moref else None
        if vm is None:
            vm = self._get_vm(vm_name)
        if not vm:
            raise ValueError(f"VM '{vm_name}' not found on {self.host}.")

        resolved_moref = getattr(vm, "_moId", vm_moref or "")
        task = vm.Rename_Task(newName=new_name)
        self._wait_for_task(task)
        logger.info(
            "Renamed VM '%s' (moRef=%s) to '%s' on %s.",
            vm_name,
            resolved_moref,
            new_name,
            self.host,
        )
        return {
            "vm_name": new_name,
            "vm_moref": resolved_moref,
            "previous_name": vm_name,
            "changed": True,
        }

    def get_all_vms(self) -> List[Dict[str, Any]]:
        vms = []
        for vm in self._list_vms():
            summary = vm.summary
            firmware = _normalize_vm_firmware(getattr(getattr(vm, "config", None), "firmware", None))
            vms.append(
                {
                    "vm_id": summary.config.uuid,
                    "name": summary.config.name,
                    "power_state": summary.runtime.powerState,
                    "num_cpu": summary.config.numCpu,
                    "memory_mb": summary.config.memorySizeMB,
                    "guest_os": summary.config.guestFullName,
                    "firmware": firmware,
                }
            )
        return vms

    def get_inventory(self) -> dict[str, list[dict[str, Any]]]:
        inventory: dict[str, list[dict[str, Any]]] = {
            "virtual_machines": [],
            "disks": [],
            "network_adapters": [],
        }
        host_names: dict[str, str | None] = dict(self._names_by_moid(vim.HostSystem))
        networks = self._fetched_networks()

        def _running_host_name(runtime: Any) -> str | None:
            ref = getattr(runtime, "host", None)
            if ref is None:
                return None
            key = str(getattr(ref, "_moId", None) or ref)
            if key not in host_names:
                try:
                    host_names[key] = str(getattr(ref, "name", "") or "") or None
                except Exception:
                    host_names[key] = None
            return host_names[key]

        fetched = [
            (obj, props)
            for obj, props in self._retrieve_properties(vim.VirtualMachine, _INVENTORY_VM_PATHS)
            if isinstance(props.get("name"), str) and not props["name"].startswith("vCLS-")
        ]
        identities = with_recorded_uuids([_found_vm(obj, props) for obj, props in fetched], self.known_vms)
        for (obj, props), identity, vm_uuid in zip(fetched, identities, inventory_ids(identities, self.known_vms), strict=True):
            vm_display_name = props["name"]
            vm = _FetchedVm(obj, props, networks)
            try:
                summary = vm.summary
                config = summary.config
                if getattr(vm, "config", None) is None:
                    raise RuntimeError(
                        "vm.config is unavailable; VM is likely inaccessible or orphaned in vCenter"
                    )

                runtime = summary.runtime
                firmware = _normalize_vm_firmware(vm.config.firmware)

                vm_entry = {
                    "vm_id": vm_uuid,
                    "instance_uuid": identity.instance_uuid or None,
                    "moref": identity.moref or None,
                    "name": config.name,
                    "power_state": str(runtime.powerState),
                    "num_cpu": config.numCpu,
                    "memory_mb": config.memorySizeMB,
                    "guest_os": config.guestFullName,
                    "ip_address": _reported_ip_address(vm, summary),
                    "firmware": firmware,
                    "host": _running_host_name(runtime),
                    "connection_state": str(getattr(runtime, "connectionState", "") or "") or None,
                }

                disk_entries = []
                for disk_index, disk in enumerate(self._collect_disks(vm), start=1):
                    disk_uuid = disk.get("uuid")
                    disk_entries.append(
                        {
                            "vm_id": vm_uuid,
                            "external_id": f"{vm_uuid}-disk-{disk_index}-{disk_uuid or 'N/A'}",
                            "name": disk["disk_label"],
                            "capacity_gb": disk["capacity_gb"],
                            "capacity_bytes": disk.get("capacity_bytes"),
                            "datastore_path": disk["datastore_path"],
                            "uuid": disk_uuid,
                            "source_disk_type_code": disk.get("source_disk_type_code"),
                            "source_disk_type_name": disk.get("source_disk_type_name"),
                            "source_disk_eager_zeroed": disk.get("source_disk_eager_zeroed"),
                        }
                    )

                nic_entries = []
                for nic_index, device in enumerate(vm.config.hardware.device, start=1):
                    if not isinstance(device, vim.vm.device.VirtualEthernetCard):
                        continue

                    backing = getattr(device, "backing", None)
                    network_name = _nic_network_name(vm, device) or getattr(backing, "network", None)
                    nic_entries.append(
                        {
                            "vm_id": vm_uuid,
                            "external_id": f"{vm_uuid}-nic-{nic_index}",
                            "name": device.deviceInfo.label,
                            "mac": getattr(device, "macAddress", None),
                            "network": str(network_name) if network_name is not None else None,
                            "connected": bool(getattr(device.connectable, "connected", False)),
                        }
                    )
            except vmodl.fault.ManagedObjectNotFound:
                logger.warning(
                    "Skipping VM '%s' (%s): it was deleted from vCenter %s while the inventory rescan was reading it",
                    vm_display_name,
                    getattr(vm, "_moId", None),
                    self.host,
                )
                continue
            except Exception as exc:
                logger.warning(
                    "Skipping inaccessible/orphaned VM '%s' during vCenter inventory discovery on %s: %s",
                    vm_display_name,
                    self.host,
                    exc,
                )
                continue

            inventory["virtual_machines"].append(vm_entry)
            inventory["disks"].extend(disk_entries)
            inventory["network_adapters"].extend(nic_entries)

        return inventory


def _sanitize_path_segment(value: str) -> str:
    return "".join(ch if ch.isalnum() or ch in "._-" else "-" for ch in value).strip(".-") or "vm"


def _parse_datastore_path_for_api(datastore_path: str) -> tuple[str, str, str]:
    if not datastore_path.startswith("[") or "]" not in datastore_path:
        raise ValueError(f"Unsupported datastore path format: {datastore_path}")
    datastore, relative_path = datastore_path.split("]", 1)
    datastore_name = datastore[1:].strip()
    relative_path = relative_path.strip()
    folder = str(Path(relative_path).parent)
    if folder == ".":
        folder = ""
    return datastore_name, folder, Path(relative_path).name
