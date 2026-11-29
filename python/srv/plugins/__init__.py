# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from .hypervisor import Hypervisor


def build_hypervisor_plugin(record: dict[str, object]) -> Hypervisor:
    kind = str(record.get("kind", "") or "")
    if kind == "vcenter":
        metadata = record.get("metadata", {})
        if not isinstance(metadata, dict):
            raise ValueError("vCenter hypervisor metadata must be a mapping")
        credentials = metadata.get("credentials", {})
        if not isinstance(credentials, dict):
            raise ValueError("vCenter hypervisor credentials must be a mapping")

        from .vcenter.vcenter import VCenterNode

        return VCenterNode(
            host=str(metadata.get("host") or ""),
            user=str(credentials.get("username") or ""),
            password=str(credentials.get("password") or ""),
            port=int(metadata.get("port", 443)),
            verify_ssl=bool(metadata.get("verify_ssl", False)),
        )

    if kind == "hyper-v":
        metadata = record.get("metadata", {})
        if not isinstance(metadata, dict):
            raise ValueError("Hyper-V hypervisor metadata must be a mapping")
        credentials = metadata.get("credentials", {})
        if not isinstance(credentials, dict):
            raise ValueError("Hyper-V hypervisor credentials must be a mapping")

        from .hyperv.hyperv import HyperVNode, node_options, protocol_recorder

        return HyperVNode(
            host=str(metadata.get("host") or ""),
            user=str(credentials.get("username") or ""),
            password=str(credentials.get("password") or ""),
            on_protocol_detected=protocol_recorder(str(record.get("id") or "")),
            **node_options(metadata),
        )

    if kind == "proxmox-ve":
        from .pve.pve import PveNode

        return PveNode.from_record(record)

    if kind == "mock":
        from .mock import MockHypervisor

        return MockHypervisor()

    raise ValueError(f"Unsupported hypervisor kind: {kind}")
