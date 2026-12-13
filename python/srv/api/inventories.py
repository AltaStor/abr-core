# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

from fastapi import Body

from python.srv.services.engine import (
    inventory_admin,
    inventory_records,
    inventory_tree,
)

from ._routing import build_router, register
from .schemas import (
    CreateInventoryRequest,
    InventoryDTO,
    InventoryList,
    InventoryScanResult,
    InventoryTestResult,
    InventoryTreeResponse,
    RemovedResult,
    UpdateInventoryRequest,
    unset_excluded,
)

router = build_router("/inventories", tag="inventories")


def create_inventory(payload: CreateInventoryRequest = Body(default_factory=CreateInventoryRequest)) -> InventoryDTO:
    return inventory_admin.create_inventory_record(unset_excluded(payload))


def list_inventories() -> InventoryList:
    return {"items": inventory_records.list_inventory_records()}


def list_inventory_vm_tree() -> InventoryTreeResponse:
    return {"nodes": inventory_tree.list_inventory_vm_tree()}


def get_inventory(inventory_id: str) -> InventoryDTO:
    return inventory_records.resolve_inventory(record_id=inventory_id)


def patch_inventory(
    inventory_id: str, payload: UpdateInventoryRequest = Body(default_factory=UpdateInventoryRequest)
) -> InventoryDTO:
    return inventory_admin.edit_inventory_record(inventory_id, unset_excluded(payload))


def delete_inventory(inventory_id: str) -> RemovedResult:
    return inventory_admin.remove_inventory_record(inventory_id)


def rescan_inventory(inventory_id: str) -> InventoryScanResult:
    return inventory_admin.rescan_inventory(inventory_id)


def test_inventory(inventory_id: str) -> InventoryTestResult:
    return inventory_admin.test_inventory(inventory_id)


register(router, [
    ("", create_inventory, ["POST"], "inventory.create"),
    ("", list_inventories, ["GET"], "inventory.view"),
    ("/vms/tree", list_inventory_vm_tree, ["GET"], "inventory.view"),
    ("/{inventory_id}", get_inventory, ["GET"], "inventory.view"),
    ("/{inventory_id}", patch_inventory, ["PATCH"], "inventory.edit"),
    ("/{inventory_id}", delete_inventory, ["DELETE"], "inventory.delete"),
    ("/{inventory_id}/rescan", rescan_inventory, ["POST"], "inventory.rescan"),
    ("/{inventory_id}/test", test_inventory, ["POST"], "inventory.test"),
])
