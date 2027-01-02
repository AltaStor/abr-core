# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

from python.srv.services import deleted_backups

REPO_TYPES = ("local", "smb", "s3")
NFS_UNSUPPORTED = (
    "NFS repositories are not supported: mount the export on this server and add its folder as a local repository "
    "(type local with the folder it is mounted at as its path)"
)
# The repository a new backup job stores to when none is named (at most one), and the one the server made itself
# at its first start, the Initial Repo.
DEFAULT_REPOSITORY_MARK = "default_repository"
INITIAL_REPOSITORY_MARK = "initial_repository"

PRODUCT_STORAGE_MODE = 0o750
BACKUP_READER_FOLDER_MODE = 0o750

EXECUTION_TYPES = ("Incremental", "ActiveFull", "SyntheticFull")
EXECUTION_REASONS = (
    "FirstRun",
    "ForceFull",
    "ForceSynthetic",
    "ActiveFullWindow",
    "SyntheticFullWindow",
    "ActiveOverridesSynthetic",
    "RepositorySyntheticUnsupportedEscalatedToActive",
    "StandardIncremental",
    "EncryptionKeyChanged",
    "IncrementalFallbackToFull",
    "VmConfigurationChanged",
    "DamagedChain",
    "MissingBackups",
)
JOB_TYPES = ("backup", "backup-copy", "replication", "config-backup", "inventory-backup")
BACKUP_KEEPING_JOB_TYPES = ("backup", "backup-copy")
COPY_SHARED_KEYS = ("source_job", "source_job_id")
COPY_JOB_FIELDS = (
    "copy_mode",
    "source_jobs",
    "source_job_ids",
    "source_repositories",
    "source_repository_ids",
    "run_after_job",
    "run_after_job_id",
    "retry_count",
    "retry_interval_minutes",
    "copy_window",
)
TASK_TYPES = ("backup", "restore")

SESSION_STATES = (
    "queued",
    "running",
    "stopping",
    "stopped",
    "completed",
    "failed",
    "canceled",
)
# Largest page GET /sessions will hand back in one response. Sessions are the
# fastest-growing catalog (one per VM per run) and the console re-polls the
# list every few seconds, so the endpoint refuses to serve an unbounded slice
# above this -- callers walk the rest with `offset`.
SESSION_PAGE_LIMIT_MAX = 500
PAGE_POSITION_MAX = 2**31 - 1
# Page size assumed for a `page=`-style request that names no `per_page`.
SESSION_PAGE_DEFAULT = 100

MAX_IMMUTABILITY_RETENTION_DAYS = 36500

POINT_MISSING = "missing"
POINT_CHAIN_BROKEN = "chain_broken"
POINT_DELETING = "deleting"
POINT_CORRUPT = "corrupt"
POINTS_LEAVING = frozenset({POINT_DELETING, deleted_backups.POINT_IN_BIN})

# Sessions that read a restore point's chain while they are active: restores, file-level restore sessions while they are
# open, and inspections of a guest before its restore to another platform. And what ends each of them.
CHAIN_READER_TYPES = {
    "restore": "Restore session",
    "file_browse": "File-level restore session",
    "guest_inspection": "Guest inspection",
}
CHAIN_READER_ENDS = {
    "restore": "that restore has finished",
    "file_browse": "that session is closed",
    "guest_inspection": "that inspection has finished",
}
