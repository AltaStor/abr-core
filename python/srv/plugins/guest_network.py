# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""What a guest's network looks like from inside, as its platform reports it at backup time.

Every platform asks the guest through its own tools and answers in its own way.
A backup records the answer in one shape, so that a restore to another platform can tell which interface of the guest
belongs to which network adapter of the VM.
What a platform does not tell stays None, apart from an empty list, which says that the guest has none.
"""

from __future__ import annotations

import ipaddress
import re
from typing import Any, Iterable

# Why a backup has no view of the guest's network
VM_NOT_RUNNING = "vm_not_running"
TOOLS_NOT_RUNNING = "tools_not_running"
AGENT_OFF = "agent_off"
NOT_PERMITTED = "not_permitted"
NO_ANSWER = "no_answer"
NOTHING_REPORTED = "nothing_reported"


def _address(value: Any) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        return ipaddress.ip_address(str(value or "").split("%", 1)[0].strip())
    except ValueError:
        return None


def mac_address(value: Any) -> str | None:
    """A MAC address as 00:15:5d:0c:1c:50, however a platform writes it; None for none and for all zeros."""
    digits = re.sub(r"[^0-9a-f]", "", str(value or "").lower())
    if len(digits) != 12 or not digits.strip("0"):
        return None
    return ":".join(digits[index : index + 2] for index in range(0, 12, 2))


def prefix_length(value: Any) -> int | None:
    """The prefix length of a mask given as 24, "/64" or "255.255.254.0"."""
    text = str(value if value is not None else "").strip().lstrip("/")
    try:
        return int(text) if text.isdigit() else ipaddress.ip_network(f"0.0.0.0/{text}").prefixlen if text else None
    except ValueError:
        return None


def _own_addresses(addresses: Iterable[tuple[Any, Any]]) -> list[dict[str, Any]]:
    """The addresses somebody or a DHCP server gave the interface: a link-local one is made by the guest itself."""
    found = []
    for value, mask in addresses:
        address = _address(value)
        if address is None or address.is_link_local or address.is_loopback or address.is_unspecified:
            continue
        found.append({"address": str(address), "prefix": prefix_length(mask)})
    return found


def servers(values: Iterable[Any] | None) -> list[str] | None:
    """Gateways or DNS servers, once each and in their order."""
    if values is None:
        return None
    found = [address for address in map(_address, values) if address is not None and not address.is_unspecified]
    return list(dict.fromkeys(str(address) for address in found))


def interface(
    *,
    adapter: str,
    mac: Any,
    name: str | None = None,
    dhcp: bool | None = None,
    addresses: Iterable[tuple[Any, Any]] = (),
    gateways: Iterable[Any] | None = None,
    dns_servers: Iterable[Any] | None = None,
) -> dict[str, Any]:
    """One interface of the guest. adapter is the label the backup records the VM's network adapter with."""
    return {
        "adapter": adapter,
        "mac": mac_address(mac),
        "name": name,
        "dhcp": dhcp,
        "addresses": _own_addresses(addresses),
        "gateways": servers(gateways),
        "dns_servers": servers(dns_servers),
    }


def report(
    interfaces: list[dict[str, Any]], missing: str | None = None, *, dns_servers: Iterable[Any] | None = None
) -> dict[str, Any]:
    """What a backup records. missing says why there are no interfaces; dns_servers are those of the whole guest."""
    return {
        "interfaces": interfaces,
        "dns_servers": servers(dns_servers),
        "missing": None if interfaces else missing or NOTHING_REPORTED,
    }
