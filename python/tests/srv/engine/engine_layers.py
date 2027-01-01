# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

ENGINE_LAYERS: tuple[tuple[str, int], ...] = (
    ("constants", 0),
    ("server_time", 0),
    ("common", 0),
    ("schedules", 0),
    ("system_info", 0),
    ("vm_platforms", 0),
    ("vm_description", 0),
    ("conversion_choices", 0),
    ("conversion_stages", 0),
    ("target_hardware", 0),
    ("cross_restore", 1),
    ("replication_settings", 1),
    ("inventory_records", 1),
    ("job_records", 1),
    ("point_records", 1),
    ("repository_storage", 1),
    ("repository_records", 1),
    ("repository_health", 1),
    ("encryption_keys", 1),
    ("session_records", 1),
    ("replication_session", 1),
    ("catalog_snapshots", 1),
    ("s3_probes", 2),
    ("object_lock", 2),
    ("point_storage", 2),
    ("verify_marks", 2),
    ("backup_tree", 3),
    ("chain_deletion", 3),
    ("chain_retention", 3),
    ("chain_verify", 3),
    ("repository_checks", 3),
    ("chain_import", 3),
    ("inventory_tree", 4),
    ("inventory_admin", 4),
    ("job_start", 4),
    ("job_views", 4),
    ("replica_leftovers", 4),
    ("replica_config", 4),
    ("replica_changes", 4),
    ("replica_update", 4),
    ("job_create", 4),
    ("job_admin", 4),
    ("repository_admin", 4),
    ("restore_targets", 4),
    ("restore_request", 4),
    ("restore_listing", 4),
    ("restore_start", 4),
)

LAZY_BACK_EDGES: frozenset[str] = frozenset(
    {
        "replication_settings -> inventory_records",
        "replication_settings -> inventory_tree",
        "replication_settings -> job_records",
        "replication_settings -> job_start",
        "replication_settings -> point_records",
        "replication_settings -> repository_records",
        "replication_settings -> restore_start",
        "replica_config -> restore_request",
        "replica_config -> restore_targets",
        "replica_changes -> restore_start",
        "replica_changes -> restore_targets",
        "replica_update -> restore_start",
    }
)

MAX_ENGINE_MODULE_LINES = 900
