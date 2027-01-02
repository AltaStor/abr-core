# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""The network settings of a Windows guest, and the new adapter each of them belongs to.

Windows keeps the settings of a connection under the adapter it had on the source platform. On other hardware it makes
new connections without any. So they are read here, and the first boot sets them on the adapters with the new MAC
addresses.
"""

from __future__ import annotations

import contextlib
import ipaddress
import re
from dataclasses import dataclass, field
from typing import Any, Mapping

from python.srv.convert import registry
from python.srv.convert.context import Context

NETWORK_CLASS = "{4d36e972-e325-11ce-bfc1-08002be10318}"
# Where Windows keeps the addresses [10] and the routes [16] of each IP version since Windows Vista
NSI = {4: "{eb004a00-9b1a-11d4-9123-0050047759bc}", 6: "{eb004a01-9b1a-11d4-9123-0050047759bc}"}
# The buses of real adapters. Others, as of a team or a virtual switch, are made by Windows itself.
REAL_BUSES = ("PCI\\", "VMBUS\\", "XENBUS\\", "USB\\", "XENVIF\\")
# Every start of Windows renews the arrival time of each device that is there, and this one always is.
ALWAYS_THERE = "ACPI_HAL\\PNP0C08\\0"
ARRIVED = "Properties\\{83da6326-97a6-4088-9453-a1923f573b29}\\0066"
# VMware builds the name of a PCI Express adapter from its MAC address: 00:50:56:01:02:03 is 005056FFFF01020300.
SERIAL = re.compile(r"(?i)\\([0-9a-f]{6})FFFF([0-9a-f]{6})00$")
LOCATION = re.compile(r"\((\d+),(\d+),(\d+)\)")
NO_METRIC = 0xFFFFFFFF


@dataclass
class Connection:
    """A connection of Windows with its settings. current is the address a DHCP server gave it last."""

    guid: str
    name: str
    device: str
    luid: bytes
    place: tuple[int, ...] = ()
    present: bool = True
    current: str | None = None
    ipv4: dict[str, Any] = field(default_factory=dict)
    ipv6: dict[str, Any] = field(default_factory=dict)
    routes: list[dict[str, Any]] = field(default_factory=list)
    options: dict[str, Any] = field(default_factory=dict)

    @property
    def real(self) -> bool:
        return self.device.upper().startswith(REAL_BUSES)

    @property
    def addresses(self) -> set[str]:
        found = {address.partition("/")[0] for settings in (self.ipv4, self.ipv6) for address in settings["addresses"]}
        return found | ({self.current} if self.current else set())

    @property
    def has_settings(self) -> bool:
        """Whether anything differs from a new connection that asks a DHCP server."""
        servers = self.ipv4["dns_servers"] or self.ipv6["dns_servers"]
        return bool(not self.ipv4["dhcp"] or self.ipv6["addresses"] or servers or self.routes or self.options)


def _texts(value: Any) -> list[str]:
    """Addresses in a list or in one text, without the empty ones."""
    parts = value if isinstance(value, list) else re.split(r"[\s,]+", str(value or ""))
    return [part.strip() for part in parts if part.strip() not in ("", "0.0.0.0", "::")]


def _metric(text: str) -> int | None:
    return int(text) if text.isdigit() and int(text) else None


def _ipv4(values: Mapping[str, Any]) -> dict[str, Any]:
    dhcp = values.get("EnableDHCP", 1) != 0
    addresses, gateways = [], []
    if not dhcp:
        for address, mask in zip(values.get("IPAddress") or [], values.get("SubnetMask") or []):
            # An address with a mask that is none is left out. Windows does not use it either.
            with contextlib.suppress(ValueError):
                if address != "0.0.0.0":
                    addresses.append(ipaddress.IPv4Interface(f"{address}/{mask}").with_prefixlen)
        metrics = values.get("DefaultGatewayMetric") or []
        for number, gateway in enumerate(_texts(values.get("DefaultGateway") or [])):
            gateways.append({"address": gateway, "metric": _metric(metrics[number]) if number < len(metrics) else None})
    return {
        "dhcp": dhcp,
        "addresses": addresses,
        "gateways": gateways,
        "dns_servers": _texts(values.get("NameServer")),
    }


def _options(values: Mapping[str, Any]) -> dict[str, Any]:
    found: dict[str, Any] = {}
    if values.get("Domain"):
        found["dns_suffix"] = str(values["Domain"])
    if values.get("RegistrationEnabled") == 0:
        found["register_in_dns"] = False
    if values.get("InterfaceMetric"):
        found["metric"] = int(values["InterfaceMetric"])
    if values.get("MTU"):
        found["mtu"] = int(values["MTU"])
    return found


def _address(data: bytes) -> str:
    return str(ipaddress.ip_address(bytes(data)))


def _stored(hive: registry.Hive, version: int, kind: str) -> list[tuple[bytes, bytes]]:
    """The names and contents of the values, whose names are bytes in hexadecimal digits."""
    key = f"{hive.control_set()}\\Control\\Nsi\\{NSI[version]}\\{kind}"
    found = []
    for name, content in hive.values(key).items():
        if re.fullmatch(r"([0-9a-fA-F]{2})+", name) and isinstance(content, bytes):
            found.append((bytes.fromhex(name), content))
    return found


def _add_ipv6(hive: registry.Hive, connections: Mapping[bytes, Connection]) -> None:
    for name, content in _stored(hive, 6, "10"):
        connection = connections.get(name[:8])
        if connection is not None and len(name) == 24 and len(content) > 16:
            connection.ipv6["addresses"].append(f"{_address(name[8:])}/{content[16]}")


def _add_routes(hive: registry.Hive, version: int, connections: Mapping[bytes, Connection]) -> None:
    """The routes that are bound to an adapter. Those of the command route have none, and Windows keeps them."""
    # The name holds the destination after 4 bytes, its prefix, and at the end the adapter twice and the next hop.
    size, after, length = (4, 4, 48) if version == 4 else (16, 0, 72)
    for name, content in _stored(hive, version, "16"):
        next_hop_at = length - after - size
        connection = connections.get(name[next_hop_at - 8 : next_hop_at])
        if connection is None or len(name) != length or len(content) < 16:
            continue
        prefix = name[4 + size]
        next_hop = _address(name[next_hop_at : next_hop_at + size])
        metric = int.from_bytes(content[12:16], "little")
        known = None if metric in (0, NO_METRIC) else metric
        if prefix:
            destination = f"{_address(name[4 : 4 + size])}/{prefix}"
            connection.routes.append({"destination": destination, "next_hop": next_hop, "metric": known})
            continue
        gateways = (connection.ipv4 if version == 4 else connection.ipv6)["gateways"]
        if next_hop not in [gateway["address"] for gateway in gateways]:
            gateways.append({"address": next_hop, "metric": known})


def _arrived(hive: registry.Hive, device: str) -> int:
    found = hive.get(f"{hive.control_set()}\\Enum\\{device}\\{ARRIVED}", "")
    return int.from_bytes(found, "little") if isinstance(found, bytes) else 0


def read_connections(hive: registry.Hive) -> list[Connection]:
    """The connections of the real and the virtual adapters, without those Windows makes for tunnels and debugging."""
    current = hive.control_set()
    adapters = f"{current}\\Control\\Class\\{NETWORK_CLASS}"
    started = _arrived(hive, ALWAYS_THERE)
    found = []
    for number in hive.keys(adapters):
        adapter = hive.values(f"{adapters}\\{number}")
        guid, device = str(adapter.get("NetCfgInstanceId") or ""), str(adapter.get("DeviceInstanceID") or "")
        named = f"{current}\\Control\\Network\\{NETWORK_CLASS}\\{guid}\\Connection"
        if not guid or not device or device.upper().startswith("ROOT\\KDNIC") or not hive.has(named):
            continue
        ipv4 = hive.values(f"{current}\\Services\\Tcpip\\Parameters\\Interfaces\\{guid}")
        ipv6 = hive.values(f"{current}\\Services\\Tcpip6\\Parameters\\Interfaces\\{guid}")
        location = LOCATION.search(str(hive.get(f"{current}\\Enum\\{device}", "LocationInformation") or ""))
        arrived = _arrived(hive, device)
        luid = int(adapter.get("*IfType") or 0) << 48 | int(adapter.get("NetLuidIndex") or 0) << 24
        found.append(
            Connection(
                guid=guid,
                name=str(hive.get(named, "Name") or ""),
                device=device,
                luid=luid.to_bytes(8, "little"),
                place=tuple(int(part) for part in location.groups()) if location else (),
                present=not (started and arrived) or arrived >= started,
                current=next(iter(_texts(ipv4.get("DhcpIPAddress"))), None) if ipv4.get("EnableDHCP", 1) else None,
                ipv4=_ipv4(ipv4),
                ipv6={"addresses": [], "gateways": [], "dns_servers": _texts(ipv6.get("NameServer"))},
                options=_options(ipv4),
            )
        )
    by_luid = {connection.luid: connection for connection in found}
    _add_ipv6(hive, by_luid)
    for version in NSI:
        _add_routes(hive, version, by_luid)
    return found


def _mac(text: Any) -> str:
    return re.sub(r"[^0-9a-f]", "", str(text or "").lower())


def _mac_in_name(device: str) -> str:
    found = SERIAL.search(device)
    return (found.group(1) + found.group(2)).lower() if found else ""


def _reported(adapter: Mapping[str, Any]) -> tuple[set[str], set[str]]:
    """The addresses and the connection names that the source platform reported for an adapter at backup time."""
    interfaces = adapter.get("interfaces") or []
    addresses = {
        str(address).partition("/")[0].lower() for item in interfaces for address in item.get("addresses") or []
    }
    return addresses, {str(item["name"]) for item in interfaces if item.get("name")}


Pairs = list[tuple[Connection, Mapping[str, Any]]]


def match(connections: list[Connection], adapters: list[Mapping[str, Any]]) -> tuple[Pairs, Pairs]:
    """Which connection each adapter of the source VM had: those that are certain, and those that go by their order.

    The MAC address in the name of the device tells it, then the addresses and the name that the source platform
    reported. A single one that is left on both sides is certain too. Others go by their order on the bus, which is the
    one the VM has its adapters in.
    """
    left, open_adapters = list(connections), list(adapters)
    pairs: Pairs = []

    def pair(rule: Any) -> None:
        for adapter in list(open_adapters):
            found = [connection for connection in left if rule(connection, adapter)]
            if len(found) == 1:
                pairs.append((found[0], adapter))
                left.remove(found[0])
                open_adapters.remove(adapter)

    pair(lambda connection, adapter: _mac_in_name(connection.device) == _mac(adapter.get("source_mac")) != "")
    pair(lambda connection, adapter: bool(connection.addresses & _reported(adapter)[0]))
    pair(lambda connection, adapter: connection.name in _reported(adapter)[1])
    rest = sorted((item for item in left if item.present), key=lambda item: (item.place, item.device))
    by_order = list(zip(rest, open_adapters))
    if len(rest) == len(open_adapters) == 1:
        return pairs + by_order, []
    return pairs, by_order


def _settings(connection: Connection, adapter: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "mac": adapter.get("mac"),
        "label": adapter.get("label"),
        "connection": connection.name,
        "ipv4": connection.ipv4,
        "ipv6": connection.ipv6,
        "routes": connection.routes,
        **connection.options,
    }


def _described(connection: Connection) -> str:
    addresses = [*connection.ipv4["addresses"], *connection.ipv6["addresses"]]
    return f"{connection.name} ({', '.join(addresses) or 'DHCP'})"


def capture(context: Context) -> None:
    """Leaves the settings of each connection, and the removal of the old adapters, to the first start."""
    with registry.opened(context.g, "SYSTEM") as hive:
        connections = read_connections(hive)
    real = [connection for connection in connections if connection.real]
    devices = context.first_boot.setdefault("remove_devices", {"instance_ids": []})
    devices["instance_ids"] = sorted({*devices["instance_ids"], *(connection.device for connection in real)})
    virtual = [connection for connection in connections if not connection.real and connection.has_settings]
    if virtual:
        names = ", ".join(_described(connection) for connection in virtual)
        text = f"These connections are made by Windows itself, as of a team or a virtual switch: {names}"
        context.warn("virtual_connections", f"{text}. Check them after the first start, since their adapters are new")
    if context.options.get("network") != "keep":
        context.changed("the new network adapters ask a DHCP server")
        return
    certain, by_order = match(real, list(context.options.get("adapters") or []))
    pairs = certain + by_order
    lost = [item for item in real if item.present and item.has_settings and item not in [pair[0] for pair in pairs]]
    doubtful = [(item, adapter) for item, adapter in by_order if item.has_settings]
    if doubtful:
        text = "The restore point does not tell which adapter these connections had, so they go by their order"
        names = ", ".join(f"{_described(item)} to {adapter.get('label')}" for item, adapter in doubtful)
        context.warn("connections_by_order", f"{text}: {names}. Check them after the first start")
    if lost:
        names = ", ".join(_described(connection) for connection in lost)
        context.warn("connections_lost", f"The new VM has no adapter for these connections of Windows: {names}")
    if pairs:
        context.first_boot["set_network"] = {"adapters": [_settings(*pair) for pair in pairs]}
        names = ", ".join(_described(connection) for connection, _adapter in pairs)
        context.changed(f"left the settings of these connections to the first start: {names}")
