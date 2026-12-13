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
    ("inventory_records", 1),
    ("job_records", 1),
    ("point_records", 1),
    ("repository_records", 1),
    ("encryption_keys", 1),
    ("session_records", 1),
    ("catalog_snapshots", 1),
    ("s3_probes", 2),
    ("object_lock", 2),
    ("point_storage", 2),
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
    ("job_create", 4),
    ("job_admin", 4),
    ("repository_admin", 4),
    ("restore_targets", 4),
    ("restore_request", 4),
    ("restore_context", 4),
    ("restore_start", 4),
    ("replication_settings", 5),
    ("replication_session", 5),
    ("replica_config", 5),
    ("replica_leftovers", 5),
    ("replica_update", 5),
)

MAX_ENGINE_MODULE_LINES = 900
