# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""Restoring a VM on another platform than the one it was backed up on."""

from __future__ import annotations

from typing import Any, Mapping

from python.srv.services.engine import vm_description


def describe_vm(manifest: Mapping[str, Any]) -> vm_description.VmDescription:
    """The VM of a restore point in the terms of every platform.

    It needs the manifest alone: the inventory the VM was backed up on can be gone.
    """
    kind = str(manifest.get("hypervisor_kind") or "")
    if kind == "vcenter":
        from python.srv.plugins.vcenter import vcenter_describe as platform
    elif kind == "hyper-v":
        from python.srv.plugins.hyperv import describe as platform
    elif kind == "proxmox-ve":
        from python.srv.plugins.pve import describe as platform
    else:
        raise vm_description.VmDescriptionError(
            f"The restore point comes from {kind or 'an unknown platform'}, whose VMs cannot be restored on another one"
        )
    return platform.describe_vm(manifest)
