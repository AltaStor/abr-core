# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

from typing import Annotated, Any, get_args

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    SkipValidation,
    StrictBool,
)


class _LenientModel(BaseModel):
    model_config = ConfigDict(extra="allow")


class _Ref(_LenientModel):
    id: str | None = None
    name: str | None = None


DocStr = Annotated[Any, Field(json_schema_extra={"type": "string"})]
DocInt = Annotated[Any, Field(json_schema_extra={"type": "integer"})]
DocNum = Annotated[Any, Field(json_schema_extra={"type": "number"})]
DocBool = Annotated[Any, Field(json_schema_extra={"type": "boolean"})]
DocObject = Annotated[Any, Field(json_schema_extra={"type": "object"})]
DocArray = Annotated[Any, Field(json_schema_extra={"type": "array"})]
DocStrArray = Annotated[Any, Field(json_schema_extra={"type": "array", "items": {"type": "string"}})]
DocObjectArray = Annotated[Any, Field(json_schema_extra={"type": "array", "items": {"type": "object"}})]
STR_OR_NULL = {"anyOf": [{"type": "string"}, {"type": "null"}]}
DocStrOrNull = Annotated[Any, Field(json_schema_extra=STR_OR_NULL)]
DocIntOrNull = Annotated[Any, Field(json_schema_extra={"anyOf": [{"type": "integer"}, {"type": "null"}]})]


class ScheduleDTO(_LenientModel):
    type: DocStr = None
    time: DocStr = None
    days: DocStrArray = None
    day_of_month: DocInt = None
    expression: DocStr = None
    every: DocStr = None
    interval_minutes: DocInt = None
    enabled: DocBool = None
    timezone: DocStr = Field(
        default=None,
        description="IANA zone the schedule's time (or cron expression) is read in; never empty: the zone it "
        "actually runs on, which is the server's zone for a schedule saved without one or with an abbreviation "
        "of the server's zone (EDT), and UTC for a name the server does not know",
    )


SERVER_TIMEZONE = "The server's own time zone (IANA name), set on its operating system; read-only"
SERVER_UTC_OFFSET = "The server zone's current offset from UTC, +HH:MM or -HH:MM"


class GfsDTO(_LenientModel):
    weekly: DocInt = None
    monthly: DocInt = None
    yearly: DocInt = None
    enabled: DocBool = None


class GfsMarksDTO(_LenientModel):
    weekly: DocBool = None
    monthly: DocBool = None
    yearly: DocBool = None


class JobEncryptionDTO(_LenientModel):
    enabled: DocBool = None
    key_set: DocBool = None
    key_id: DocStr = None
    key_ids: DocStrArray = None
    key_count: DocInt = None


class TaskParametersDTO(_LenientModel):
    compression_level: DocInt = None
    on_quiesce_failure: DocStr = None
    vsphere_transport: DocStr = Field(default=None, description="vSphere backup jobs: vddk or soap overrides the inventory's transport; inventory (or omitted) uses it")
    encryption_enabled: DocBool = None
    encryption_key: DocStr = None
    encryption_key_id: DocStr = None
    encryption_keys: list[EncryptionKeyRefDTO] | DocArray = None
    tool_timeout_seconds: DocInt = None
    app_aware: DocBool = None
    dedup: DocBool = None
    hyperv_consistency: DocStr = None
    pve_unchanged_stopped_vm: DocStr = Field(
        default=None,
        description="Proxmox VE backup jobs: skip (or omitted) records a restore point without changes for a stopped "
        "VM that has not run since its previous backup; full backs it up with vzdump every time",
    )
    pve_bandwidth_limit: DocInt = Field(
        default=None,
        description="Proxmox VE backup jobs: the most a backup reads in MiB/s, for the backup as a whole: with a limit "
        "the disks are read one at a time, each at the whole limit; omitted or 0 for no limit, and the disks are read "
        "several at a time",
    )


class ExecutionChoiceDTO(_LenientModel):
    type: DocStr = None
    reason: DocStr = None


class ExecutionPolicyDTO(_LenientModel):
    first_run: ExecutionChoiceDTO | DocObject = None
    manual_force_full: ExecutionChoiceDTO | DocObject = None
    active_full_days: DocStrArray = None
    synthetic_full_days: DocStrArray = None
    active_full_schedule: ScheduleDTO | DocObject = None
    synthetic_full_schedule: ScheduleDTO | DocObject = None
    active_overrides_synthetic: DocBool = None
    synthetic_requires_repository_support: DocBool = None
    default: ExecutionChoiceDTO | DocObject = None


class RepositoryImmutabilityDTO(_LenientModel):
    mode: DocStr = None
    retention_days: DocInt = None
    retention_scope: DocStr = None


class S3RepositoryDTO(_LenientModel):
    bucket: DocStr = None
    prefix: DocStr = None
    region: DocStr = None
    endpoint_url: DocStr = None
    path_style: DocBool = None
    verify_tls: DocBool = None
    description: DocStr = None
    access_key_masked: DocStr = None
    has_secret_key: DocBool = None
    immutability: RepositoryImmutabilityDTO | DocObject = None
    location: DocStr = None


class ImmutabilityEffectDTO(_LenientModel):
    previous: RepositoryImmutabilityDTO | DocObject = None
    current: RepositoryImmutabilityDTO | DocObject = None
    changed: DocBool = None
    existing_restore_points: DocInt = None
    existing_data_protected: DocBool = None
    effect: DocStrArray = None
    limitations: DocStrArray = None
    warnings: DocStrArray = None


class ImmutabilityFailureDTO(_LenientModel):
    restore_point_id: DocStr = None
    backup_name: DocStr = None
    message: DocStr = None


class RepositoryCapabilitiesDTO(_LenientModel):
    supports_synthetic_full: DocBool = None
    supports_immutability: DocBool = None


class RepositoryCatalogDTO(_LenientModel):
    backup_chains: DocInt = None
    restore_points: DocInt = None
    used_bytes: DocInt = None
    pending_manifests: DocInt = Field(
        default=None, description="Restore points whose manifest the repository did not take yet; verify and rescan save it"
    )


class StoragePermissionsDTO(_LenientModel):
    mode: DocStr = None
    owner: DocStr = None
    group: DocStr = None
    world_writable: DocBool = None
    sticky: DocBool = None
    parent_world_writable: DocBool = None
    readable: DocBool = None
    writable: DocBool = None


class SystemComponentsDTO(_LenientModel):
    api: DocStr = None
    database: DocStr = None
    repositories: DocStr = None
    inventories: DocStr = None
    scheduler: DocStr = None
    task_pool: DocStr = None
    clock: DocStr = None


class SystemClockDTO(_LenientModel):
    blocked: DocBool = None
    server_time: DocStr = None
    last_known_at: DocStrOrNull = None
    detected_at: DocStrOrNull = None
    last_trusted_at: DocStrOrNull = None
    jump_seconds: DocIntOrNull = None
    source: DocStrOrNull = None
    threshold_hours: DocInt = None
    confirmed_at: DocStrOrNull = None
    confirmed_by: DocStrOrNull = None
    message: DocStrOrNull = None
    was_blocked: DocBool = None
    timezone: DocStr = Field(default=None, description=SERVER_TIMEZONE)
    utc_offset: DocStr = Field(default=None, description=SERVER_UTC_OFFSET)


class SystemCountsDTO(_LenientModel):
    repositories: DocInt = None
    inventories: DocInt = None
    jobs: DocInt = None
    sessions: DocInt = None
    restore_points: DocInt = None


class HyperVDiskDTO(_LenientModel):
    name: DocStr = None
    controller: DocStr = None
    path: DocStr = None
    format: DocStr = None
    type: DocStr = None
    capacity_bytes: DocInt = None
    file_bytes: DocInt = None
    has_parent: bool | None = None


class HyperVNetworkAdapterDTO(_LenientModel):
    name: DocStr = None
    switch: DocStr = None
    mac: DocStr = None
    connected: bool | None = None


class HyperVVmDetailsDTO(_LenientModel):
    generation: DocInt = None
    configuration_version: DocStr = None
    firmware: DocStr = None
    checkpoint_count: DocInt = None
    clustered: bool | None = None
    owner_node: DocStr = None
    config_path: DocStr = None
    disks: list[HyperVDiskDTO] | DocArray = None
    network_adapters: list[HyperVNetworkAdapterDTO] | DocArray = None


class ProxmoxDiskDTO(_LenientModel):
    name: DocStr = None
    storage: DocStr = None
    path: DocStr = None
    format: DocStr = None
    capacity_bytes: DocInt = None
    backup: bool | None = None
    passthrough: bool | None = None


class ProxmoxCdromDriveDTO(_LenientModel):
    name: DocStr = None
    media: DocStr = None
    storage: DocStr = None
    backup: bool | None = None


class ProxmoxUnusedVolumeDTO(_LenientModel):
    name: DocStr = None
    storage: DocStr = None
    path: DocStr = None
    capacity_bytes: DocInt = None
    backup: bool | None = None


class ProxmoxVmDetailsDTO(_LenientModel):
    template: bool | None = None
    disks: list[ProxmoxDiskDTO] | DocArray = None
    cdrom_drives: list[ProxmoxCdromDriveDTO] | DocArray = None
    unused_volumes: list[ProxmoxUnusedVolumeDTO] | DocArray = None


class InventoryTreeNodeDTO(_LenientModel):
    id: DocStr = None
    kind: DocStr = None
    label: DocStr = None
    inventory_id: DocStr = None
    inventory_name: DocStr = None
    datacenter_id: DocStr = None
    datacenter_name: DocStr = None
    disk_capacity_bytes: DocInt = None
    cluster_id: DocStr = None
    cluster_name: DocStr = None
    host_id: DocStr = None
    host_name: DocStr = None
    vm_id: DocStr = None
    guest_os: DocStr = None
    cpu_count: DocInt = None
    memory_mb: DocInt = None
    power_state: DocStr = None
    ip_address: DocStr = None
    host_status: DocStr = None
    cpu_model: DocStr = None
    vm_count: DocInt = None
    health: DocStr = None
    hyperv: HyperVVmDetailsDTO | DocObject = None
    proxmox: ProxmoxVmDetailsDTO | DocObject = None
    children: list[InventoryTreeNodeDTO] | DocArray = None


class BackupTreeNodeDTO(_LenientModel):
    id: DocStr = None
    kind: DocStr = None
    label: DocStr = None
    repository_id: DocStr = None
    repository_name: DocStr = None
    inventory_id: DocStr = None
    inventory_name: DocStr = None
    job_id: DocStr = None
    job_name: DocStr = None
    protected_object_id: DocStr = None
    protected_object_name: DocStr = None
    backup_id: DocStr = None
    backup_name: DocStr = None
    restore_point_id: DocStr = None
    timestamp: DocStr = None
    last_restore_point_at: DocStr = None
    backup_type: DocStr = None
    health: DocStr = None
    restore_points_count: DocInt = None
    can_restore: DocBool = None
    disabled_reason: DocStr = None
    restore_payload: DocObject = None
    latest_restore_point: RestorePointDTO | DocObject = None
    children: list[BackupTreeNodeDTO] | DocArray = None


class JobRefDTO(_LenientModel):
    id: DocStr = None
    name: DocStr = None
    job_type: DocStr = None


class SessionErrorDTO(_LenientModel):
    message: DocStr = None


class JobRunVmDTO(_LenientModel):
    vm_id: DocStr = None
    vm_name: DocStr = None
    result: DocStr = None
    session_ids: DocStrArray = None
    message: DocStr = None


class JobRunDTO(_LenientModel):
    id: DocStr = None
    trigger: DocStr = None
    started_at: DocStr = None
    finished_at: DocStr = None
    result: DocStr = None
    vm_count: DocInt = None
    succeeded: DocInt = None
    warning: DocInt = None
    failed: DocInt = None
    stopped: DocInt = None
    running: DocInt = None
    vms: list[JobRunVmDTO] | None = None


class JobDTO(_LenientModel):
    id: str
    name: str
    job_type: str
    transport: DocStr = Field(default=None, description="vSphere jobs: vddk, soap, or inventory when the job uses its inventory's transport")
    effective_transport: DocStr = Field(default=None, description="vSphere jobs: the transport its sessions use, vddk or soap")
    api_source: DocStr = Field(default=None, description="vSphere jobs: where effective_transport comes from, job (set for the job), hypervisor (set for the inventory) or global (the server-wide default)")
    description: str | None = None
    inventory: _Ref
    vm_ids: list[str] = []
    vm_names: list[str] = []
    vm_count: int = 0
    vms: list[_Ref] | DocArray = []
    repository: _Ref
    source_job: _Ref | DocObject = None
    backup_copy: DocObject = Field(default=None, description="Backup copy jobs only: copy_mode, source_jobs, source_repositories, run_after_job and retry; a source or run-after job that no longer exists carries missing: true")
    retry: DocObject = Field(
        default=None,
        description=(
            "Backup jobs only: count and interval_minutes of the retries of a VM whose backup failed. A retry is a new session "
            "of that VM in the same run, after interval_minutes; its first log line says which attempt it is. count 0: no retries"
        ),
    )
    config_backup: DocObject = Field(default=None, description="Config-backup jobs only: the repositories the configuration backups go into, whether the password is set (it is never shown), keep, the number of backups kept in each repository, and the outcome per repository of the last run")
    inventory_backup: DocObject = Field(default=None, description="Inventory-backup jobs only: the inventory, the repositories, whether the password is set (it is never shown), whether a recovery key is in use, the number of backups kept, and the outcome per repository of the last run")
    new_recovery_key: DocStr = Field(default=None, description="Inventory-backup jobs only, in the answer of the request that made it: the recovery key, shown this once and kept nowhere")
    replication: DocObject = Field(default=None, description="Replication jobs only: source job and VM, target environment, host, datastore, network map, replica name, run_after_source, the replica: its VM, the restore point it is at and the time of the last successful update, and run_pending with pending_trigger (what asked for the next run and since when) when a trigger arrived while a run was going")
    schedule: ScheduleDTO | DocObject = None
    schedule_summary: str | None = None
    enabled: bool = False
    schedule_state: DocStr = Field(default=None, description="enabled, disabled, manual (the job has no regular schedule), or invalid when the server refuses one of its stored schedules, see invalid_schedules")
    invalid_schedules: DocObjectArray = Field(default=None, description="Stored schedules this version of the server refuses, so they do not run: schedule (the field), message (why) and value (as it is stored). Giving or removing the schedule in an edit clears its entry")
    last_scheduler_error: DocStr = Field(default=None, description="Why the scheduler could not handle the job at its last attempt; null once it can again")
    retention_days: int | None = None
    retention_min_fulls: int | None = None
    gfs: GfsDTO | DocObject = None
    active_full_days: DocStrArray = None
    synthetic_full_days: DocStrArray = None
    active_full_schedule: ScheduleDTO | DocObject = None
    synthetic_full_schedule: ScheduleDTO | DocObject = None
    active_full_next_run_at: str | None = None
    synthetic_full_next_run_at: str | None = None
    verify_schedule: ScheduleDTO | DocObject = None
    verify_whole_chain_every: int | None = None
    verify_next_run_at: str | None = None
    last_verify: DocObject = None
    compression_level: int | None = None
    on_quiesce_failure: str | None = None
    encryption: JobEncryptionDTO | DocObject = None
    task_parameters: TaskParametersDTO | DocObject = {}
    backup_options: TaskParametersDTO | DocObject = {}
    effective_execution_policy: ExecutionPolicyDTO | DocObject = None
    status: str | None = None
    created_at: str | None = None
    updated_at: str | None = None
    next_run_at: str | None = None
    next_incremental_run_at: str | None = None
    last_run_at: str | None = None
    clock_anomalies: DocObjectArray = None
    vm_reassignments: DocObjectArray = None
    last_session_id: str | None = None
    last_run: JobRunDTO | None = None
    active_sessions: DocObjectArray = None
    active_session_count: int = 0
    can_delete: bool = True
    delete_disabled_reason: str | None = None


class JobList(_LenientModel):
    items: list[JobDTO]


class InventoryDiscoveryDTO(_LenientModel):
    last_scan_at: str | None = None
    vm_count: int = 0
    host_count: int = 0
    cluster_count: int = 0


class InventoryConnectionDTO(_LenientModel):
    address: str | None = None
    endpoint: str | None = None
    port: int | None = None
    username: str | None = None
    token_present: bool = False
    insecure: bool = False
    protocol: str | None = None


class InventoryDTO(_LenientModel):
    id: str
    name: str
    type: str
    status: str
    transport: DocStr = Field(default=None, description="vSphere only: vddk or soap, how disks are read and written now (the same as effective_api)")
    api: DocStr = Field(default=None, description="vSphere only: the hypervisor's own API, vddk or soap, or inherit when it uses the server-wide one")
    effective_api: DocStr = Field(default=None, description="vSphere only: the API its sessions use, vddk or soap")
    api_source: DocStr = Field(default=None, description="vSphere only: where effective_api comes from, hypervisor or global")
    vddk_library: DocStrOrNull = Field(default=None, description="vSphere only: the hypervisor's own VDDK library file, or null when it uses the server-wide one")
    effective_vddk_library: DocStr = Field(default=None, description="vSphere only: the VDDK library file its VDDK sessions use")
    vddk_library_source: DocStr = Field(default=None, description="vSphere only: where effective_vddk_library comes from, hypervisor, global, or vddk_directory (the VDDK directory's lib64/libvixDiskLib.so, the fallback)")
    vddk_library_file: DocStrOrNull = Field(default=None, description="vSphere only: the file effective_vddk_library resolves to, e.g. libvixDiskLib.so.9.1.0.0; null when there is none")
    vddk_library_problem: DocStrOrNull = Field(default=None, description="vSphere only: why the VDDK transport cannot use effective_vddk_library now (for one, the file is gone), or null when it can")
    created_at: str
    updated_at: str
    last_scan_at: str | None = None
    last_scan_error: DocStr = None
    status_checked_at: DocStr = None
    status_error: DocStr = None
    kind: DocStr = None
    description: DocStr = None
    address: DocStr = None
    endpoint: DocStr = None
    username: DocStr = None
    vm_count: DocInt = None
    host_count: DocInt = None
    cluster_count: DocInt = None
    metadata: DocObject = None
    discovery: InventoryDiscoveryDTO
    connection: InventoryConnectionDTO
    referenced_jobs: DocObjectArray = None
    jobs_count: int = 0
    active_sessions: DocObjectArray = None
    active_session_count: int = 0
    can_delete: bool = True
    delete_disabled_reason: str | None = None
    warnings: DocStrArray = Field(default=None, description="Said by inventory add when bypass_vcenter registered a host its vCenter manages")


class InventoryList(_LenientModel):
    items: list[InventoryDTO]


class EncryptionKeyRefDTO(_LenientModel):
    key_id: DocStr = None
    key: DocStr = None


class RepositoryCatalogSummaryDTO(_LenientModel):
    backup_chains: DocInt = None
    restore_points: DocInt = None
    used_bytes: DocInt = None
    pending_manifests: DocInt = None


class RestorePointReconcileDTO(_LenientModel):
    checked: DocInt = None
    marked_missing: DocInt = None
    marked_chain_broken: DocInt = None
    restored: DocInt = None
    unreadable: DocInt = None


class SystemLogEntryDTO(_LenientModel):
    id: DocStr = None
    ts: DocStr = None
    level: DocStr = None
    source: DocStr = None
    logger: DocStr = None
    function: DocStr = None
    line: DocInt = None
    pid: DocInt = None
    message: DocStr = None


class VerifyCheckDTO(_LenientModel):
    name: DocStr = Field(
        default=None,
        description=(
            "The check, for example exists, is_directory, readable, writable, permissions and filesystem_probe for a "
            "folder; share_mount, whether an smb repository's folder is its share; share_account, whether a Hyper-V host "
            "opens the share with the account; session_lock, with a host account, whether a probe session can be "
            "written by the host account and then locked against it; dns, endpoint_reachable and bucket for S3"
        ),
    )
    status: DocStr = Field(default=None, description="ok, warning (the check passed with a caveat, said in message), failed or skipped")
    message: DocStr = Field(default=None, description="What the check found, when it says more than its status")
    share: DocStr = Field(default=None, description="share_mount: the share the repository names, \\\\server\\share")
    path: DocStr = Field(default=None, description="share_mount: the folder of this backup server that should be that share")
    found: DocStr = Field(default=None, description="share_mount, when it failed: what the folder is instead")


class LastVerifyDTO(_LenientModel):
    checked_at: DocStr = None
    status: DocStr = None
    message: DocStr = None


class RepositoryStorageDTO(_LenientModel):
    capacity_bytes: int | None = None
    used_bytes: int | None = None
    free_bytes: int | None = None
    available: bool = False
    error: str | None = None
    permissions: StoragePermissionsDTO | DocObject = None


class ApiErrorBodyDTO(_LenientModel):
    code: str = Field(description="Why the request was refused, a stable name a client can branch on")
    message: str = Field(description="The reason in plain words")
    details: DocObject = Field(default=None, description="More about the refusal, when there is more; validation_error lists the fields in issues")


class ApiErrorDTO(_LenientModel):
    error: ApiErrorBodyDTO


def _refusal(summary: str, code: str, message: str, details: dict | None = None) -> dict:
    error = {"code": code, "message": message, **({"details": details} if details else {})}
    return {"summary": summary, "value": {"error": error}}


_SMB_MOUNT_REFUSED = (
    "Refused; error.code says why. validation_error: a field has the wrong type or form (error.details.issues names "
    "each). invalid_repository: the repository cannot be made as asked, for example an SMB address not written "
    "\\\\server\\share or //server/share, or a share this server mounts itself given without username and password. "
    "share_mount_failed: this server could not mount the SMB share (smb without path); the message carries mount.cifs's "
    "error: 13 the account or password is refused, 2 the share or the folder in it does not exist, 113 no address of "
    "the server answers, 111 the server refuses the connection on its SMB port."
)

_SMB_MOUNT_EXAMPLES = {
    "share_mount_failed": _refusal(
        "a wrong account (mount error 13)",
        "share_mount_failed",
        "The share of repository \\\\files01\\backups could not be mounted: //files01/backups could not be mounted: mount "
        "error 13 (Permission denied): the user name or password is wrong, or the account may not open this share",
    ),
    "invalid_repository": _refusal(
        "a malformed address", "invalid_repository", "SMB shares must be written \\\\server\\share or //server/share",
    ),
    "validation_error": _refusal(
        "a field of the wrong type",
        "validation_error",
        "Request validation failed",
        {"issues": [{"location": ["body", "verify_tls"], "message": "Input should be a valid boolean", "type": "bool_parsing"}]},
    ),
}

_NOT_THE_SHARE = (
    "/mnt/backups is not the share \\\\files01\\backups: it is a folder on this backup server's own ext4 filesystem at /, so "
    "the Hyper-V hosts would write to the share and this backup server to its own disk. Mount the share at /mnt/backups "
    "first (for example mount -t cifs //files01/backups /mnt/backups), then add the repository"
)


class RepositoryErrorDetailsDTO(_LenientModel):
    checks: list[VerifyCheckDTO] | None = Field(
        default=None,
        description=(
            "repository_validation_failed: each check the repository went through, in the order they ran; the one that "
            "refused it has status failed"
        ),
    )
    issues: DocObjectArray = Field(default=None, description="validation_error: each field that was refused")


class RepositoryErrorBodyDTO(ApiErrorBodyDTO):
    details: RepositoryErrorDetailsDTO | None = Field(default=None, description="More about the refusal, when there is more")


class RepositoryErrorDTO(_LenientModel):
    error: RepositoryErrorBodyDTO


REPOSITORY_REFUSALS = {
    409: {
        "description": (
            "repository_used_by_another_server: another server wrote into the location within the last two days; add "
            "it with force when that server no longer uses it. Also a name or a location another repository has."
        ),
    },
    422: {
        "model": RepositoryErrorDTO,
        "description": _SMB_MOUNT_REFUSED + (
            " repository_validation_failed: the repository failed its checks, for example a folder that does not exist "
            "or cannot be written, an smb folder that is not its share (share_mount), an account a Hyper-V host refuses "
            "(share_account), sessions the host account cannot lock (session_lock), or an S3 bucket that cannot be "
            "reached; the message says what failed, and error.details.checks lists each check with its name, status "
            "(ok, warning, failed or skipped) and message."
        ),
        "content": {"application/json": {"examples": {
            **_SMB_MOUNT_EXAMPLES,
            "repository_validation_failed": _refusal(
                "an smb folder that is not its share",
                "repository_validation_failed",
                _NOT_THE_SHARE,
                {"checks": [
                    {"name": "exists", "status": "ok"},
                    {"name": "is_directory", "status": "ok"},
                    {"name": "readable", "status": "ok"},
                    {"name": "writable", "status": "ok"},
                    {"name": "permissions", "status": "ok", "message": "mode 0775 altastor:altastor"},
                    {"name": "filesystem_probe", "status": "ok"},
                    {
                        "name": "share_mount",
                        "status": "failed",
                        "message": _NOT_THE_SHARE,
                        "share": "\\\\files01\\backups",
                        "path": "/mnt/backups",
                        "found": "it is a folder on this backup server's own ext4 filesystem at /",
                    },
                ]},
            ),
        }}},
    },
}

SMB_MOUNT_REFUSALS = {
    200: {
        "description": (
            "The share was checked. status is success, or error when the share or the folder failed a check: such a "
            "share is not refused with repository_validation_failed as POST /api/v1/repositories refuses it, the answer "
            "says it in message and lists the checks the same way"
        ),
    },
    422: {
        "model": ApiErrorDTO,
        "description": _SMB_MOUNT_REFUSED,
        "content": {"application/json": {"examples": _SMB_MOUNT_EXAMPLES}},
    },
}


SHARE_PROTECTION_REFUSALS = {
    404: {
        "model": ApiErrorDTO,
        "description": "repository_not_found: no repository has this id; error.details.record_id repeats it.",
        "content": {"application/json": {"examples": {"repository_not_found": _refusal(
            "an unknown repository id", "repository_not_found", "Repository not found", {"record_id": "1f6b2c84-0000-4c1e-9d55-7a1f3e2b9c10"},
        )}}},
    },
    409: {
        "model": ApiErrorDTO,
        "description": (
            "Refused; error.code says why. repository_not_shared: the repository is not "
            "shared by this server, for true and false alike; share it first (POST /api/v1/repositories/{repository_id}/share). "
            "repository_share_busy: sessions use the repository (a backup into it, a restore, copy or synthetic full from "
            "it), for true and false alike; error.details.sessions lists their ids; try again when they finish. "
            "repository_share_not_protected: true only; the folder cannot be protected: its file system does not keep "
            "POSIX ACLs (ext4 and XFS do, ZFS with acltype=posixacl), something in it does not belong to this server's "
            "account, or a folder above it of another owner lets other accounts nothing; the message names the folder "
            "and what to do. repository_share_check_failed: true only; the check of the protected share after the move "
            "failed, the message says why. smbclient_missing: true only; smbclient is not installed, so the share cannot "
            "be checked. repository_share_refused: the shares broker refused to change the mode of the Samba share."
        ),
        "content": {"application/json": {"examples": {
            "repository_not_shared": _refusal(
                "a repository that is not shared", "repository_not_shared", "local-repo-1 is not shared; share it first",
            ),
            "repository_share_busy": _refusal(
                "a backup is running into the repository",
                "repository_share_busy",
                "local-repo-1 cannot be protected while 1 session(s) use it; try again when they finish",
                {"sessions": ["971b7bfe-e042-4de7-a3d2-f375e7f46ad1"]},
            ),
            "repository_share_not_protected": _refusal(
                "a file system without POSIX ACLs",
                "repository_share_not_protected",
                "local-repo-1 cannot be protected: the file system of /mnt/usb/backups/.abr-acl-check-k2j3x9qa does not "
                "keep POSIX ACLs (ext4 and XFS do, ZFS with acltype=posixacl), so its sessions cannot be locked",
            ),
            "repository_share_check_failed": _refusal(
                "the check after the move failed",
                "repository_share_check_failed",
                "Samba (smbd) on this server does not answer at 192.0.2.10, so \\\\192.0.2.10\\abr-ypl3xj7p$ cannot be "
                "reached (smbclient //192.0.2.10/abr-ypl3xj7p$ failed: do_connect: Connection to 192.0.2.10 failed "
                "(Error NT_STATUS_CONNECTION_REFUSED)). local-repo-1 is left unprotected",
            ),
        }}},
    },
    422: {
        "model": ApiErrorDTO,
        "description": (
            "validation_error: the body is missing or protected is not true or false; error.details.issues names each field."
        ),
        "content": {"application/json": {"examples": {"validation_error": _refusal(
            "protected is not a boolean",
            "validation_error",
            "Request validation failed",
            {"issues": [{"location": ["body", "protected"], "message": "Input should be a valid boolean", "type": "bool_type"}]},
        )}}},
    },
}


class RepositoryMetadataDTO(_LenientModel):
    managed_mount: DocBool = Field(
        default=None,
        description=(
            "smb: true when this server mounts the share itself (the repository was added without path); it is mounted at "
            "/run/altastor-backup-mounts/<repository id>, which is then the repository's path. Absent for a share mounted by hand"
        ),
    )
    server: DocStr = Field(default=None, description="smb: the server of the share; for a local repository this server shares, the server Hyper-V hosts are given")
    share: DocStr = Field(default=None, description="smb: the share, and a folder in it when one was given")
    username: DocStr = Field(default=None, description="smb: the account the share is opened with")
    password: DocStr = Field(default=None, description="smb: the account's password, always masked; it is never returned")
    host_username: DocStrOrNull = Field(
        default=None,
        description=(
            "smb: the account Hyper-V hosts and Proxmox VE nodes open the share with, when the repository has one"
        ),
    )
    host_password: DocStrOrNull = Field(
        default=None, description="smb: the host account's password, always masked; it is never returned"
    )
    lock_sids: DocObject = Field(
        default=None,
        description=(
            "smb with a host account: the SIDs the repository check found for the host and core accounts "
            "(host, core) with the account names they belong to (host_account, core_account); backups use them "
            "while the names stay the same, and repo verify renews them"
        ),
    )


class RepositorySessionLockDTO(_LenientModel):
    enabled: bool = Field(
        default=False,
        description=(
            "true when each backup session is locked against the hosts once its backup is written: the repository "
            "has a host account"
        ),
    )
    hosts_account: DocStrOrNull = Field(
        default=None, description="The account Hyper-V hosts and Proxmox VE nodes open the share with"
    )
    sessions: DocObject = Field(
        default=None,
        description=(
            "With enabled: how many sessions of the repository's restore points are locked, pending (not locked yet, "
            "such as those written before the host account was given) and failed (a lock that is tried again, or a "
            "session imported outside the repository's folder, which is not locked)"
        ),
    )
    message: DocStr = Field(
        default=None, description="A sentence saying whether the hosts can change the backups, and how to lock them"
    )


class RepositoryDTO(_LenientModel):
    id: str
    name: str
    type: str
    status: str
    created_at: str
    updated_at: str
    last_scan_at: str | None = None
    last_verify_at: DocStr = None
    last_verify: LastVerifyDTO | DocObject = None
    s3: S3RepositoryDTO | DocObject = None
    address: DocStr = None
    metadata: RepositoryMetadataDTO | DocObject = None
    bucket: str | None = None
    prefix: str | None = None
    region: str | None = None
    endpoint_url: str | None = None
    path_style: bool | None = None
    verify_tls: bool | None = None
    immutability: RepositoryImmutabilityDTO | DocObject = None
    path: str | None = None
    location: str | None = None
    description: str | None = None
    storage: RepositoryStorageDTO
    capacity_bytes: int | None = None
    used_bytes: int | None = None
    free_bytes: int | None = None
    capabilities: RepositoryCapabilitiesDTO | DocObject = {}
    catalog: RepositoryCatalogDTO | DocObject = {}
    referenced_jobs: DocObjectArray = None
    jobs_count: int = 0
    default: bool = Field(default=False, description="true for the default repository, where a new backup job stores when none is named; set it with PATCH {\"default\": true}")
    initial: bool = Field(default=False, description="true for the Initial Repo, the local repository the server made at its first start")
    support_hyperv: bool = Field(default=False, description="true while this server shares the repository's folder over SMB (a shared local repository; its type is then smb)")
    host_username: DocStrOrNull = Field(default=None, description="smb: the host account, when the repository has one")
    session_lock: RepositorySessionLockDTO | None = Field(
        default=None,
        description=(
            "smb: whether backup sessions are locked against the Hyper-V hosts and Proxmox VE nodes; null for other "
            "repositories"
        ),
    )
    share_error: DocStrOrNull = Field(default=None, description="On create only: why the new local repository could not be shared; it is added unshared")
    found: DocObject = Field(
        default=None,
        description=(
            "On create only, when the location already held something of a server: sessions, vms, server_id, "
            "server_name, repository_id, adopted (the new repository took that ID), last_written_at, servers (every "
            "server that wrote there, with its ID, name when known and last write) and summary"
        ),
    )
    backup_chain_count: int = 0
    restore_point_count: int = 0
    can_delete: bool = True
    delete_disabled_reason: str | None = None
    warnings: list[str] = []


class RepositoryList(_LenientModel):
    items: list[RepositoryDTO]


class RepositoryShareDTO(_LenientModel):
    id: str
    name: DocStrOrNull = None
    path: DocStrOrNull = None
    default: DocBool = Field(default=None, description="true for the default repository")
    shared: DocBool = Field(default=None, description="true while this server shares the repository's folder over SMB")
    network_path: DocStrOrNull = Field(default=None, description="The share as \\\\<host>\\<share>, or null when it is not shared")
    share: DocStrOrNull = Field(default=None, description="The hidden share name, abr-xxxxxxxx$")
    username: DocStrOrNull = Field(default=None, description="The Samba account that may open the share, abr-smb-xxxxxxxx; its password is never shown")
    protected: DocBool = Field(
        default=None,
        description=(
            "true while the share is in protected mode: the hosts open it as its own account, which keeps only Read "
            "on the backups and may write into the session of a running backup only, and each session is locked once "
            "its backup is written"
        ),
    )


class RepositoryShareProtectionRequest(_LenientModel):
    protected: StrictBool = Field(
        description=(
            "true moves the share to the protected mode, false back to the mode in which its account acts as this "
            "server's"
        )
    )


class RepositoryShareProtectionResult(RepositoryShareDTO):
    message: DocStrOrNull = Field(
        default=None, description="What the protection means and what the check of the share found"
    )
    warnings: DocStrArray = Field(default=None, description="Said when the protection is turned off")


class RepositoryShareList(_LenientModel):
    items: list[RepositoryShareDTO]


class RepositoryShareCheckResult(RepositoryShareDTO):
    checked: DocBool = None
    message: DocStrOrNull = None


class RestorePointDTO(_LenientModel):
    id: str
    copy_source: DocObject = Field(default=None, description="Copies made by a backup copy job only: the source job, repository and restore points it was copied from")
    created_at: str | None = None
    execution_type: str | None = None
    execution_reason: str | None = None
    gfs_marks: GfsMarksDTO | DocObject = None
    gfs_protected: bool = False
    parent_point_id: str | None = None
    manifest_pending: bool = Field(
        default=False,
        description="The repository did not take the session's manifest yet; it restores from the catalog's copy",
    )
    manifest_error: DocStrOrNull = Field(default=None, description="With manifest_pending: why the repository refused it")
    status: str | None = Field(default=None, description="available, missing, chain_broken, deleted: it is in the recycle bin (see purge_after), or deleting: a delete or retention pass is removing it (a pass cut short finishes on its own), or S3 Object Lock still holds it and it is removed once the lock expires; deleted and deleting points are not offered for restore")
    deletion_requested_at: DocStr = Field(default=None, description="With status deleting: when its removal was asked for")
    deleted_at: DocStr = Field(default=None, description="With status deleted: when abr backup delete moved it to the recycle bin")
    deleted_by: DocStr = Field(default=None, description="With status deleted: the user who deleted it")
    purge_after: DocStr = Field(default=None, description="With status deleted: when the server deletes it for good, unless abr backup undelete brings it back first")
    vm_id: str | None = None
    vm_name: str | None = None
    repository_id: str | None = None
    repository_name: str | None = None
    repository_type: str | None = None
    size_bytes: int | None = None
    logical_size_bytes: int | None = None
    compression_ratio: float | None = None
    compression_level: int | None = None
    encryption_enabled: bool | None = None
    immutability_expires_at: str | None = None
    session_lock: DocObject = Field(
        default=None,
        description=(
            "SMB repositories with a host account: state locked, with locked_at, items and seconds, when the hosts "
            "can no longer change the session's files; or failed, with error and failed_at, until a later pass locks "
            "it. Null for other repositories and for sessions written before the repository got its host account, "
            "which the server locks in the background. A session imported outside the repository's folder is failed "
            "with reason outside_repository and is not tried again"
        ),
    )
    consistency: DocStr = None
    consistency_reason: DocStr = None
    restore_point_id: DocStr = None
    backup_id: DocStr = None
    point_type: DocStr = None
    available: DocBool = None
    consistency_state: DocStr = None
    job_id: DocStr = None
    job_name: DocStr = None
    inventory_id: DocStr = None
    inventory_name: DocStr = None
    inventory: _Ref | DocObject = None
    repository: _Ref | DocObject = None
    session_id: DocStr = Field(default=None, description="The backup session that wrote the restore point")
    session: DocStr = Field(default=None, description="The session folder, relative to the repository")
    server_id: DocStr = Field(default=None, description="The server that wrote the session, as its manifest names it")
    job_type: DocStr = Field(default=None, description="The type of the job that wrote the session, as its manifest names it")
    recovered: DocObject = Field(
        default=None,
        description=(
            "Restore points registered from the repository instead of by their backup: by (rebuild, import, or "
            "start for a session the server found finished in the repository when it started), at, "
            "source (manifest or config-backup) and, from a manifest, point_id_from: manifest when the manifest "
            "named the point's ID, derived when it was derived from the repository and session IDs, new otherwise"
        ),
    )
    details: DocObject = Field(
        default=None,
        description=(
            "What the session's manifest says of the restore point, with the same keys for every hypervisor: "
            "manifest_format, server_id, task_id, session, parent_session, job, inventory, repository, service_type, "
            "vm (name, external_id, uuid, guest_os, firmware, num_cpu, memory_mb, host, cluster, network_adapters), "
            "backup (type, reason, consistency, change_tracking, snapshot, transport, fallbacks), encryption "
            "(enabled, algorithm, key_id), sizes, disks (name, label, index, backup_name, store_mode, uuid, drive, "
            "datastore_path, controller, capacity_bytes, sector sizes, stored_bytes, logical_bytes, change_id), "
            "skipped_disks, excluded_disks, copy_source, platform (what only the hypervisor has) and warnings. Null "
            "for a point whose manifest the server has not read yet"
        ),
    )


class BackupChainDTO(_LenientModel):
    id: str
    name: str | None = None
    job: _Ref
    vm: _Ref
    inventory: _Ref
    repository: _Ref
    status: str | None = Field(default=None, description="The status of the chain's newest restore point outside the recycle bin, or of its first such point that is missing, broken or failed; corrupt points older than a newest point that is not corrupt are counted in corrupt instead. deleted when the whole chain is in the recycle bin")
    restore_point_count: int = 0
    created_at: str | None = None
    last_restore_point_at: str | None = None
    latest_execution_type: str | None = None
    latest_execution_reason: str | None = None
    gfs_protected: bool = False
    corrupt: DocObject = Field(default=None, description="Restore points of the chain marked corrupt by a verify: restore_point_count, damaged_point_ids and found_at, the latest find; null when there are none")
    pending_deletion: DocObject = Field(default=None, description="Restore points of the chain waiting for deletion: restore_point_count, requested_at, and delete_after, the latest Object Lock date among them; null when there are none")
    recycle_bin: DocObject = Field(default=None, description="Restore points of the chain in the recycle bin: restore_points, deleted_at (the first delete), deleted_by, purge_after (the first of them the server deletes for good) and whole_chain; null when there are none")
    restore_points: list[RestorePointDTO] | DocArray = []


class BackupList(_LenientModel):
    items: list[BackupChainDTO]


class SessionWarningDTO(_LenientModel):
    code: DocStr = Field(
        default=None,
        description=(
            "What the warning is about, a stable name a client can pick warnings by: crash_consistent (the backup is "
            "crash-consistent because the guest could not be quiesced, on VMware, Hyper-V and Proxmox VE alike), change_tracking_reset, "
            "disk_size_changed, ... Warnings from before codes were given may have none"
        ),
    )
    message: str = Field(description="The warning in plain words")
    vm_name: DocStr = Field(default=None, description="The VM the warning is about, when it is about one")


class SessionVerifyDTO(_LenientModel):
    id: DocStr = None
    result: DocStr = None
    warnings: list[SessionWarningDTO | DocObject] | None = None
    errors: list[Any] = []
    checked_restore_points: DocInt = None
    checked_artifacts: DocInt = None
    quick: bool | None = Field(default=None, description="true for a quick check, which read no data")
    data_not_compared: list[Any] | None = Field(
        default=None,
        description="Quick check: the disks (point_id, disk_key) whose data was not compared, with the reason in message",
    )


class CatalogCountsDTO(_LenientModel):
    hypervisors: DocInt = None
    repositories: DocInt = None
    jobs: DocInt = None
    backups: DocInt = None
    tasks: DocInt = None
    users: DocInt = None


class CatalogManifestDTO(_LenientModel):
    format_version: DocInt = None
    product: DocStr = None
    product_version: DocStr = None
    exported_at: DocStr = None
    counts: CatalogCountsDTO | DocObject = None
    configuration_keys: DocStrArray = None


class SessionDTO(_LenientModel):
    id: str
    state: str
    type: str | None = Field(default=None, description="backup, backup-copy (a session of a backup copy job), restore, verify, delete, replication, file_browse (a file-level restore session) or guest_inspection (the look at a guest before its restore to another platform)")
    transport: DocStr = Field(default=None, description="vSphere sessions: vddk or soap, the transport the session reads or writes disks over; it keeps the one it started with")
    api_source: DocStr = Field(default=None, description="vSphere sessions: where transport came from, job (set for the job), hypervisor (set for the inventory) or global (the server-wide default)")
    vddk_library: DocStr = Field(default=None, description="VDDK sessions: the VDDK library file the session uses")
    vddk_library_file: DocStr = Field(default=None, description="VDDK sessions: the file vddk_library resolved to when the session was created, e.g. libvixDiskLib.so.9.1.0.0")
    vddk_library_source: DocStr = Field(default=None, description="VDDK sessions: where vddk_library came from, hypervisor, global, or vddk_directory (the VDDK directory's lib64/libvixDiskLib.so, the fallback)")
    job: _Ref | DocObject = None
    vm_id: str | None = None
    started_at: str | None = None
    finished_at: str | None = None
    resolved_backup_type: str | None = None
    resolved_backup_reason: str | None = None
    consistency: DocStr = None
    consistency_reason: DocStr = None
    progress: int | None = None
    processed_bytes: int | None = None
    transferred_bytes: int | None = None
    errors: list[SessionErrorDTO] | DocArray = None
    warnings: list[SessionWarningDTO | DocObject] | None = None
    message: DocStr = None
    triggered_by: DocStr = None
    run_id: DocStr = None
    vm_name: DocStr = None
    source_vm_name: DocStr = None
    backup_id: DocStr = None
    restore_point_id: DocStr = None
    failure_kind: DocStr = None
    verify: SessionVerifyDTO | DocObject = None
    rebuild: DocObject = Field(
        default=None, description="repository-rebuild sessions only: the report of the rebuild once it has finished"
    )
    replication: DocObject = Field(default=None, description="Replication sessions only: mode (create, incremental, rebuild or up_to_date; null until the run ends), the source job, the restore point the replica was brought to and the incrementals applied, the target environment and host, the replica VM and the attempts made")
    conversion: DocObject = Field(
        default=None,
        description=(
            "Restores to another platform only: source_platform, target_platform, the choices the session runs with, "
            "accepted, the warnings of the report and what is not carried over (code and text), and stages, each with name (restore, adapt or first_boot), state (pending, running, done, failed or stopped), "
            "started_at and finished_at"
        ),
    )
    file_browse: DocObject = Field(default=None, description="File-level restore sessions only: the session's own state (starting, ready, closing, ended or failed), its owner, the operating systems and volumes found, and its idle and lifetime limits; GET /restore/files/sessions/{id} documents it")
    logs: DocObjectArray = None


class SessionList(_LenientModel):
    items: list[SessionDTO]
    # Pagination envelope. `total` is the match count before limit/offset, so a
    # client knows the size of what it asked for without fetching it; `limit` is
    # null when the caller asked for everything.
    total: int = 0
    limit: int | None = None
    offset: int = 0
    # Page-shaped view of the same slice, for clients that think in pages rather
    # than offsets. `next`/`prev` are ready-to-follow URLs, null at either end
    # (and whenever no `limit` was given, since then there is only one page).
    page: int = 1
    per_page: int | None = None
    pages: int = 1
    has_next: bool = False
    has_prev: bool = False
    next: str | None = None
    prev: str | None = None


class PublicUserDTO(_LenientModel):
    id: str
    name: str
    fullName: str = ""
    role: str | None = Field(default=None, description="The user's one role, by role ID")
    enabled: bool = True
    created_at: str | None = None
    passwordPolicyExempt: bool = False
    totpEnabled: bool = False


class UserList(_LenientModel):
    items: list[PublicUserDTO]


def unset_excluded(payload: BaseModel | None) -> dict[str, Any]:
    return (
        payload.model_dump(exclude_unset=True, warnings=False)
        if payload is not None
        else {}
    )


def _lax_int(value: Any) -> Any:
    if isinstance(value, bool):
        return value
    
    if isinstance(value, float):
        return int(value)
    
    if isinstance(value, str):
        text = value.strip()

        if not text:
            return 0
        try:
            return int(float(text))
        except ValueError:
            return value

    return value


LaxStr = SkipValidation[str]
LaxBool = StrictBool
LaxInt = Annotated[int | None, BeforeValidator(_lax_int)]
RawInt = SkipValidation[int]


def _checked_booleans(model: type[BaseModel]) -> BeforeValidator:
    keys = tuple(name for name, field in model.model_fields.items() if LaxBool in get_args(field.annotation))

    def check(value: Any) -> Any:
        for item in value if isinstance(value, list) else [value]:
            if not isinstance(item, dict):
                continue
            for key in keys:
                if item.get(key) is not None and not isinstance(item[key], bool):
                    raise ValueError(f"{key} must be true or false")
        return value

    return BeforeValidator(check)


OMITTED_KEEPS = "null or omitted leaves it as it is"
INVENTORY_NAME = "The inventory's name, not its ID, matched whole and case-insensitively; give this or inventory_id"
INVENTORY_ID = "The inventory's ID, not its name; give this or inventory"
REPOSITORY_NAME = "The repository's name, not its ID, matched whole and case-insensitively; give this or the ID field"
REPOSITORY_ID = "The repository's ID, not its name; give this or the name field"
JOB_VMS = (
    "VMs to back up: a list, or one comma-separated text. Each item is a VM's ID (vCenter instance UUID, Hyper-V VM ID), "
    "its name matched whole and case-insensitively, or its inventory path"
)
FULL_SCHEDULE_STATE = (
    "true or false switches that full schedule on or off and keeps its settings; null or omitted keeps the schedule's own "
    "enabled (true); true or false without that schedule (its object or weekdays) in the request answers 422"
)
FULL_SCHEDULE_STATE_EDIT = (
    "true or false switches that full schedule on or off and keeps its settings; the state it already has answers 200 "
    "without moving its next run; true or false for a schedule the job does not have, and the request does not give, "
    f"answers 422; {OMITTED_KEEPS}"
)
LEGACY_FULL_DAYS = "Older form of the full schedule: weekdays (mon..sun) at the base schedule's time; prefer the *_full_schedule object"
S3_PATH_STYLE = (
    "true addresses objects as endpoint/bucket/key, false as bucket.endpoint/key; null or omitted: true when endpoint_url is "
    "given, false for AWS"
)
S3_VERIFY_TLS = "false accepts the endpoint's certificate without checking it; null or omitted: true"
CREATE_BUCKET = "true creates the bucket when it does not exist yet; false, null or omitted: the bucket must already exist"
INSECURE = "true accepts the server's certificate without checking it; false checks it"
POWER_ON = "true powers the restored VM on; false, null or omitted leaves it off"
PRESERVE_MAC = (
    "true gives each adapter of a VM restored as a new VM, and each adapter an in-place restore adds, the MAC address the "
    "restore point records, as a manual address (an address ESXi does not power a VM on with gets a new one, with a "
    "warning); "
    "accepted for VMware and Hyper-V restore points that record MAC addresses (a Hyper-V adapter gets the address as a "
    "static one) and refused with 422 restore_option_unsupported for older points, for a Hyper-V VM that had not run "
    "with its dynamic addresses, and for Proxmox VE (GET /restore/context says whether it is available and why "
    "not); false, null or omitted gives the restored VM new MAC addresses. With conversion, Proxmox VE restore points "
    "take it too, an address the target does not take refuses the restore, and null or omitted follows the server's "
    "default"
)
PRESERVE_FIRMWARE = "true keeps the source VM's firmware (BIOS or EFI); false lets the target decide; null or omitted: the restore context's default"
CONNECT_NICS = (
    "true, null or omitted connects the restored VM's network adapters at power-on; false leaves them disconnected on a restore "
    "as a new VM; an in-place restore puts them back as the restore point records them"
)
CLUSTER_ROLE = (
    "Hyper-V, a restore as a new VM: true makes the restored VM highly available in the cluster of its host, refused "
    "when that host is not a cluster node or a file of the VM is not on a Cluster Shared Volume or share; false leaves "
    "it a VM of its host alone; null or omitted does the first when the source VM was highly available and the second "
    "otherwise"
)
RESTORE_POINT_ID = "ID of the restore point to restore, as GET /restore/points lists it; restore_point_id and point_id are the same field"
RESTORE_BACKUP = (
    "Backup chain ID as GET /backups lists it (backup::<job>::<vm>::<repository>); without a restore point ID the newest "
    "available point of that chain (of vm, when given) is restored; backup and backup_id are the same field"
)
RESTORE_TARGET_INVENTORY_NAME = "Inventory to restore into, by name (case-insensitive); omitted with target_inventory_id, the restore context's default"
RESTORE_TARGET_INVENTORY_ID = "Inventory to restore into, by ID; omitted with target_inventory, the restore context's default"
RESTORE_TARGET_HOST = "Host to restore onto: its ID or its name (case-insensitive); target_host and target_host_id are the same field"
RESTORE_TARGET_DATASTORE = (
    "Datastore to place the VM on: its ID or its name (case-insensitive); target_datastore and target_datastore_id are "
    "the same field"
)
ROLE = "Role ID or name in any case, with spaces or hyphens for underscores: backup_operator, Backup Operator, backup-operator; a custom role by its ID (custom-…) or name"
SCHEDULE_TYPE = "daily, weekly, monthly, periodic (interval) or cron; type, schedule_type and kind are the same field"


class ScheduleRequest(_LenientModel):
    type: LaxStr | None = Field(default=None, description=SCHEDULE_TYPE)
    schedule_type: LaxStr | None = Field(default=None, description=SCHEDULE_TYPE)
    kind: LaxStr | None = Field(default=None, description=SCHEDULE_TYPE)
    time: LaxStr | None = Field(default=None, description="HH:MM in the schedule's time zone (daily, weekly, monthly); time and start_time are the same field")
    start_time: LaxStr | None = Field(default=None, description="HH:MM in the schedule's time zone (daily, weekly, monthly); time and start_time are the same field")
    days: DocStrArray = Field(default=None, description="Weekly schedules: weekdays as mon..sun or full names; days and weekdays are the same field")
    weekdays: DocStrArray = Field(default=None, description="Weekly schedules: weekdays as mon..sun or full names; days and weekdays are the same field")
    day_of_month: LaxInt = None
    every: LaxStr | None = Field(default=None, description="Periodic schedules: 15m, 1h, 6h, 1d and the like; or interval_minutes")
    interval_minutes: LaxInt = Field(default=None, description="Periodic schedules: the interval in minutes; or every")
    expression: LaxStr | None = None
    timezone: LaxStr | None = Field(
        default=None,
        description="IANA time zone such as Europe/Kyiv or UTC; null, empty or omitted, the server's own; a name the "
        "server does not know is refused (422 invalid_job)",
    )
    enabled: LaxBool | None = Field(default=None, description="false keeps the schedule without running it; true, null or omitted runs it")


class GfsRequest(_LenientModel):
    enabled: LaxBool | None = Field(default=None, description="false suspends GFS protection and keeps the counts; true, null or omitted keeps restore points GFS marks")
    weekly: LaxInt = None
    monthly: LaxInt = None
    yearly: LaxInt = None


class TaskParametersRequest(_LenientModel):
    compression_level: LaxInt = None
    on_quiesce_failure: LaxStr | None = None
    encryption_enabled: LaxBool | None = Field(default=None, description="true encrypts new backups with encryption_key, which is then required; false does not. On edit, null clears the stored value (no encryption)")
    encryption_key: LaxStr | None = None
    encryption_key_id: LaxStr | None = None
    tool_timeout_seconds: LaxInt = None
    app_aware: LaxBool | None = Field(default=None, description="Stored with the job for the console; backups do not act on it")
    dedup: LaxBool | None = Field(default=None, description="Stored with the job for the console; backups do not act on it")


class S3Request(_LenientModel):
    bucket: LaxStr | None = None
    prefix: LaxStr | None = None
    region: LaxStr | None = None
    endpoint_url: LaxStr | None = None
    access_key: LaxStr | None = None
    secret_key: LaxStr | None = None
    path_style: LaxBool | None = Field(default=None, description=S3_PATH_STYLE)
    verify_tls: LaxBool | None = Field(default=None, description=S3_VERIFY_TLS)


class ImmutabilityRequest(_LenientModel):
    mode: LaxStr | None = None
    retention_days: LaxInt = None
    retention_scope: LaxStr | None = None


class RestoreDatastoreMapping(_LenientModel):
    source_datastore_id: LaxStr | None = Field(default=None, description="Not read; give source_datastore")
    source_datastore: LaxStr | None = Field(default=None, description="Name of the source datastore whose disks move")
    target_datastore_id: LaxStr | None = Field(default=None, description="Datastore they move to: its ID or its name (case-insensitive); used when target_datastore is absent")
    target_datastore: LaxStr | None = Field(default=None, description="Datastore they move to: its ID or its name (case-insensitive)")


class CreateInventoryRequest(_LenientModel):
    name: LaxStr | None = None
    type: LaxStr | None = None
    address: LaxStr | None = None
    port: LaxInt = None
    protocol: LaxStr | None = None
    username: LaxStr | None = None
    password: LaxStr | None = None
    token: LaxStr | None = None
    insecure: LaxBool | None = Field(default=None, description="true accepts the server's certificate without checking it; false, null or omitted checks it")
    description: LaxStr | None = Field(default=None, description="Free text in any script, one line without control characters")
    api: LaxStr | None = Field(default=None, description="vSphere only: how disks are read and written, vddk (the VMware VDDK) or soap (the vSphere SOAP API through abr-vmdk-tool); inherit or omitted uses the server-wide API (GET /system/vsphere)")
    transport: LaxStr | None = Field(default=None, description="The same as api (its earlier name); give one of them")
    vddk_library: LaxStr | None = Field(default=None, description="vSphere only: the full path of the VDDK library file on the backup server, which must export VixDiskLib_InitEx, or librevddk for the LibreVDDK library of the server; inherit, empty or omitted uses the server-wide one")
    bypass_vcenter: LaxBool | None = Field(default=None, description="vSphere only: true registers an ESXi host that a vCenter manages directly, for use while that vCenter is down; without it such a host is refused. The inventory stays until it is removed")


class UpdateInventoryRequest(_LenientModel):
    name: LaxStr | None = None
    address: LaxStr | None = None
    port: LaxInt = None
    protocol: LaxStr | None = None
    username: LaxStr | None = None
    password: LaxStr | None = None
    token: LaxStr | None = None
    insecure: LaxBool | None = Field(default=None, description=f"{INSECURE}; {OMITTED_KEEPS}")
    description: LaxStr | None = Field(default=None, description="Free text in any script, one line without control characters")
    api: LaxStr | None = Field(default=None, description=f"vSphere only: vddk or soap, or inherit to use the server-wide API; {OMITTED_KEEPS}")
    transport: LaxStr | None = Field(default=None, description="The same as api (its earlier name); give one of them")
    vddk_library: LaxStr | None = Field(default=None, description=f"vSphere only: the full path of a VDDK library file on the backup server, librevddk for the LibreVDDK library of the server, or inherit (or empty) to use the server-wide one; {OMITTED_KEEPS}")


REPOSITORY_PATH = (
    "local: the folder on this server. smb: leave it out to have this server mount the share itself, at "
    "/run/altastor-backup-mounts/<repository id> (metadata.managed_mount is then true; address or server and share, "
    "username and password are needed); give it only for a share mounted by hand, as the folder it is mounted at"
)
REPOSITORY_ADDRESS = "smb: the share as //server/share or \\\\server\\share, optionally with a folder in it"
REPOSITORY_SERVER = "smb: the server of the share, instead of address"
REPOSITORY_SHARE = "smb: the share (and a folder in it), instead of address"
REPOSITORY_USERNAME = (
    "smb: the account the share is opened with, user or DOMAIN\\user; required when this server mounts the share (no path)"
)
REPOSITORY_PASSWORD = "smb: the password of that account; required with it. It is stored encrypted and never returned"
REPOSITORY_HOST_USERNAME = (
    "smb on another server: the account Hyper-V hosts and Proxmox VE nodes get instead of username, which then "
    "stays on this server; with it each backup session is locked against the hosts once its backup is written. It "
    "needs share permission Change and Read on the repository's folder, and must differ from username. An empty "
    "string removes it"
)
REPOSITORY_HOST_PASSWORD = (
    "smb: the password of the host account; required with it. It is stored encrypted and never returned"
)


class CreateRepositoryRequest(_LenientModel):
    name: LaxStr | None = None
    type: LaxStr | None = None
    path: LaxStr | None = Field(default=None, description=REPOSITORY_PATH)
    address: LaxStr | None = Field(default=None, description=REPOSITORY_ADDRESS)
    server: LaxStr | None = Field(default=None, description=REPOSITORY_SERVER)
    share: LaxStr | None = Field(default=None, description=REPOSITORY_SHARE)
    username: LaxStr | None = Field(default=None, description=REPOSITORY_USERNAME)
    password: LaxStr | None = Field(default=None, description=REPOSITORY_PASSWORD)
    host_username: LaxStr | None = Field(default=None, description=REPOSITORY_HOST_USERNAME)
    host_password: LaxStr | None = Field(default=None, description=REPOSITORY_HOST_PASSWORD)
    description: LaxStr | None = Field(default=None, description="Free text in any script, one line without control characters")
    s3: Annotated[SkipValidation[S3Request] | None, _checked_booleans(S3Request)] = None
    bucket: LaxStr | None = None
    prefix: LaxStr | None = None
    region: LaxStr | None = None
    endpoint_url: LaxStr | None = None
    access_key: LaxStr | None = None
    secret_key: LaxStr | None = None
    path_style: LaxBool | None = Field(default=None, description=S3_PATH_STYLE)
    verify_tls: LaxBool | None = Field(default=None, description=S3_VERIFY_TLS)
    immutability: Annotated[SkipValidation[ImmutabilityRequest] | None, _checked_booleans(ImmutabilityRequest)] = None
    create_bucket: LaxBool | None = Field(default=None, description=CREATE_BUCKET)
    shared: LaxBool | None = Field(
        default=None,
        description=(
            "Local repositories only: a new local repository is shared over SMB from this server right away (left out "
            "or true); false adds it unshared. When sharing fails it is added unshared, with share_error"
        ),
    )
    force: LaxBool | None = Field(
        default=None,
        description=(
            "Add a location that another server wrote into within the last two days, as when this server replaces "
            "it. Without it such a location is refused with repository_used_by_another_server"
        ),
    )


class UpdateRepositoryRequest(_LenientModel):
    name: LaxStr | None = None
    path: LaxStr | None = Field(default=None, description=REPOSITORY_PATH)
    address: LaxStr | None = Field(default=None, description=REPOSITORY_ADDRESS)
    server: LaxStr | None = Field(default=None, description=REPOSITORY_SERVER)
    share: LaxStr | None = Field(default=None, description=REPOSITORY_SHARE)
    username: LaxStr | None = Field(default=None, description=REPOSITORY_USERNAME)
    password: LaxStr | None = Field(default=None, description=REPOSITORY_PASSWORD)
    host_username: LaxStr | None = Field(default=None, description=REPOSITORY_HOST_USERNAME)
    host_password: LaxStr | None = Field(default=None, description=REPOSITORY_HOST_PASSWORD)
    description: LaxStr | None = Field(default=None, description="Free text in any script, one line without control characters")
    s3: Annotated[SkipValidation[S3Request] | None, _checked_booleans(S3Request)] = None
    bucket: LaxStr | None = None
    prefix: LaxStr | None = None
    region: LaxStr | None = None
    endpoint_url: LaxStr | None = None
    access_key: LaxStr | None = None
    secret_key: LaxStr | None = None
    path_style: LaxBool | None = Field(default=None, description=S3_PATH_STYLE)
    verify_tls: LaxBool | None = Field(default=None, description=S3_VERIFY_TLS)
    immutability: Annotated[SkipValidation[ImmutabilityRequest] | None, _checked_booleans(ImmutabilityRequest)] = None
    create_bucket: LaxBool | None = Field(default=None, description=CREATE_BUCKET)
    default: LaxBool | None = Field(
        default=None,
        description="true makes this the default repository (and no other); false stops it being the default",
    )
    new_disk: LaxBool | None = Field(
        default=None,
        description=(
            "true takes the folder of the repository as it is now, after its disk was replaced for good or its folder "
            "moved to another file system; without it a folder whose disk is not mounted is not used"
        ),
    )


VERIFY_SCHEDULE = (
    "When the job's backups are verified, in the form of a full schedule; each run checks the newest restore point of "
    "every chain the job wrote and the points it builds on (the data a restore of it reads), and every "
    "verify_whole_chain_every-th run checks whole chains. A run waits while the "
    "job backs up. null, none or omitted on create: no scheduled verify"
)
VERIFY_SCHEDULE_EDIT = "As on create; null or none removes it, omitted keeps it"
VERIFY_STATE = "true or false switches the verify schedule on or off, keeping its settings; it needs a verify schedule"
VERIFY_WHOLE_CHAIN_EVERY = "Every how many scheduled verify runs check whole chains instead of the newest restore point and the points it builds on, 1 to 100; null or omitted on create: 4"


class CreateJobRequest(_LenientModel):
    name: LaxStr | None = None
    vms: list[LaxStr] | LaxStr | None = Field(default=None, description=JOB_VMS)
    inventory: LaxStr | None = Field(default=None, description="The inventory's name, not its ID, matched whole and case-insensitively; omitted with inventory_id, the one inventory that holds every VM in vms")
    inventory_id: LaxStr | None = Field(default=None, description="The inventory's ID, not its name; omitted with inventory, the one inventory that holds every VM in vms")
    repo: LaxStr | None = Field(default=None, description=REPOSITORY_NAME)
    repo_id: LaxStr | None = Field(default=None, description=REPOSITORY_ID)
    schedule: Annotated[SkipValidation[ScheduleRequest] | LaxStr | None, _checked_booleans(ScheduleRequest)] = None
    enabled: LaxBool | None = Field(default=None, description="Used only when no schedule is given; with a schedule its own enabled decides. null or omitted: true")
    retention_days: RawInt | None = None
    retention_min_fulls: RawInt | None = Field(default=None, description="How many of the newest full backups of each VM, with their incrementals, retention keeps whatever their age; 0 to 100, 0 keeps none beyond retention_days; null or omitted: 2")
    gfs: Annotated[SkipValidation[GfsRequest] | None, _checked_booleans(GfsRequest)] = None
    active_full_days: list[Any] | LaxStr | None = Field(default=None, description=LEGACY_FULL_DAYS)
    active_full_days_csv: LaxStr | None = Field(default=None, description=LEGACY_FULL_DAYS)
    synthetic_full_days: list[Any] | LaxStr | None = Field(default=None, description=LEGACY_FULL_DAYS)
    synthetic_full_days_csv: LaxStr | None = Field(default=None, description=LEGACY_FULL_DAYS)
    active_full_schedule: Annotated[SkipValidation[ScheduleRequest] | LaxStr | None, _checked_booleans(ScheduleRequest)] = None
    synthetic_full_schedule: Annotated[SkipValidation[ScheduleRequest] | LaxStr | None, _checked_booleans(ScheduleRequest)] = None
    active_full_enabled: LaxBool | None = Field(default=None, description=FULL_SCHEDULE_STATE)
    synthetic_full_enabled: LaxBool | None = Field(default=None, description=FULL_SCHEDULE_STATE)
    verify_schedule: Annotated[SkipValidation[ScheduleRequest] | LaxStr | None, _checked_booleans(ScheduleRequest)] = Field(default=None, description=VERIFY_SCHEDULE)
    verify_enabled: LaxBool | None = Field(default=None, description=VERIFY_STATE)
    verify_whole_chain_every: RawInt | None = Field(default=None, description=VERIFY_WHOLE_CHAIN_EVERY)
    retry_count: RawInt | None = Field(default=None, description="Retries of a VM whose backup failed, 0 to 20, each a new session of that VM in the same run; omitted: 3")
    retry_interval_minutes: RawInt | None = Field(default=None, description="Minutes between those retries, 0 to 1440; omitted: 10")
    description: LaxStr | None = None
    task_parameters: Annotated[SkipValidation[TaskParametersRequest] | None, _checked_booleans(TaskParametersRequest)] = None
    backup_options: Annotated[SkipValidation[TaskParametersRequest] | None, _checked_booleans(TaskParametersRequest)] = Field(default=None, description="Older spelling of task_parameters, read only when task_parameters is absent")


class CreateCopyJobRequest(_LenientModel):
    name: LaxStr | None = None
    source: LaxStr | None = Field(default=None, description="The job to copy, by name (case-insensitive); source and source_job are the same field; or source_id")
    source_job: LaxStr | None = Field(default=None, description="The job to copy, by name (case-insensitive); source and source_job are the same field; or source_id")
    source_id: LaxStr | None = Field(default=None, description="The job to copy, by ID; source_id and source_job_id are the same field; or source")
    source_job_id: LaxStr | None = Field(default=None, description="The job to copy, by ID; source_id and source_job_id are the same field; or source")
    repo: LaxStr | None = Field(default=None, description="Repository for the copy, by name (case-insensitive); repo and repository are the same field; omitted with the ID, the source job's")
    repository: LaxStr | None = Field(default=None, description="Repository for the copy, by name (case-insensitive); repo and repository are the same field; omitted with the ID, the source job's")
    repo_id: LaxStr | None = Field(default=None, description="Repository for the copy, by ID; repo_id and repository_id are the same field; omitted with the name, the source job's")
    repository_id: LaxStr | None = Field(default=None, description="Repository for the copy, by ID; repo_id and repository_id are the same field; omitted with the name, the source job's")
    schedule: Annotated[SkipValidation[ScheduleRequest] | LaxStr | None, _checked_booleans(ScheduleRequest)] = None
    enabled: LaxBool | None = Field(default=None, description="true or false switches the copy's schedule on or off; null or omitted keeps the copied schedule's state")
    retention_days: RawInt | None = Field(default=None, description="null or omitted: the source job's")
    retention_min_fulls: RawInt | None = Field(default=None, description="0 to 100; null or omitted: the source job's")
    verify_schedule: Annotated[SkipValidation[ScheduleRequest] | LaxStr | None, _checked_booleans(ScheduleRequest)] = Field(default=None, description="As for a new job; omitted: the source job's")
    verify_enabled: LaxBool | None = Field(default=None, description=VERIFY_STATE)
    verify_whole_chain_every: RawInt | None = Field(default=None, description="1 to 100; null or omitted: the source job's")
    description: LaxStr | None = None


COPY_MODE = "periodic copies the newest restore point of each VM on the job's schedule, merging what is new into one; immediate copies every new restore point as soon as a backup of a source creates it. null or omitted on create: periodic"
COPY_SOURCE_JOBS = "Backup jobs whose restore points are copied, by name (case-insensitive), in order: a VM that several of them back up is copied from the first; with source_job_ids, source_repositories and source_repository_ids, at least one source"
COPY_SOURCE_JOB_IDS = "Backup jobs whose restore points are copied, by ID"
COPY_SOURCE_REPOSITORIES = "Repositories whose restore points are copied, by name (case-insensitive); a VM that several jobs back up is copied from one job: the first source job that backs it up, else the job created first"
COPY_SOURCE_REPOSITORY_IDS = "Repositories whose restore points are copied, by ID"
COPY_RUN_AFTER = "Periodic copies only: start the copy each time a run of this job finishes, by name or with run_after_job_id by ID; empty clears it"
COPY_RETRY_COUNT = "Retries of a VM whose copy failed, 0 to 20, within the same session; null or omitted: 5 for periodic, 3 for immediate"
COPY_WINDOW = "When copies may move data: rules '[days] HH:MM-HH:MM' (days separated by commas in week order, mon,wed,fri; no days is every day; the end may be past midnight, 22:00-06:00) or objects {days, start, end}, in the server's time zone. A copy waits outside them and stops when they close; empty or none: any time"
COPY_RETRY_INTERVAL = "Minutes between those retries, 0 to 1440; null or omitted: 0 for periodic, 10 for immediate"
JOB_RETRY_COUNT = (
    "Backup jobs: retries of a VM whose backup failed, 0 to 20, each a new session of that VM in the same run; omitted on "
    "create: 3. Backup copy jobs: retries within the same session; null or omitted: 5 for periodic, 3 for immediate"
)
JOB_RETRY_INTERVAL = "Minutes between those retries, 0 to 1440; backup jobs: 10 when omitted; copy jobs: 0 for periodic, 10 for immediate"


class CreateBackupCopyJobRequest(_LenientModel):
    name: LaxStr | None = None
    copy_mode: LaxStr | None = Field(default=None, description=COPY_MODE)
    source_jobs: list[LaxStr] | LaxStr | None = Field(default=None, description=COPY_SOURCE_JOBS)
    source_job_ids: list[LaxStr] | LaxStr | None = Field(default=None, description=COPY_SOURCE_JOB_IDS)
    source_repositories: list[LaxStr] | LaxStr | None = Field(default=None, description=COPY_SOURCE_REPOSITORIES)
    source_repository_ids: list[LaxStr] | LaxStr | None = Field(default=None, description=COPY_SOURCE_REPOSITORY_IDS)
    run_after_job: LaxStr | None = Field(default=None, description=COPY_RUN_AFTER)
    run_after_job_id: LaxStr | None = Field(default=None, description=COPY_RUN_AFTER)
    retry_count: RawInt | None = Field(default=None, description=COPY_RETRY_COUNT)
    retry_interval_minutes: RawInt | None = Field(default=None, description=COPY_RETRY_INTERVAL)
    copy_window: list[Any] | LaxStr | None = Field(default=None, description=COPY_WINDOW)
    vms: list[LaxStr] | LaxStr | None = Field(default=None, description="Only these VMs of the sources, by name or ID; null or omitted: every VM the sources back up")
    repo: LaxStr | None = Field(default=None, description="Repository the copies go to, by name; it must not be a source")
    repo_id: LaxStr | None = Field(default=None, description="Repository the copies go to, by ID; it must not be a source")
    schedule: Annotated[SkipValidation[ScheduleRequest] | LaxStr | None, _checked_booleans(ScheduleRequest)] = Field(default=None, description="Periodic copies only: when the copy runs")
    enabled: LaxBool | None = Field(default=None, description="Used only when no schedule is given; with a schedule its own enabled decides. null or omitted: true")
    retention_days: RawInt | None = Field(default=None, description="How long the copies are kept, independently of the sources; null or omitted: 14")
    retention_min_fulls: RawInt | None = Field(default=None, description="How many of the newest full copies of each VM, with their incrementals, retention keeps whatever their age; 0 to 100, 0 keeps none beyond retention_days; null or omitted: 2")
    gfs: Annotated[SkipValidation[GfsRequest] | None, _checked_booleans(GfsRequest)] = None
    active_full_schedule: Annotated[SkipValidation[ScheduleRequest] | LaxStr | None, _checked_booleans(ScheduleRequest)] = Field(default=None, description="When a copy is made as a full backup read from the source")
    synthetic_full_schedule: Annotated[SkipValidation[ScheduleRequest] | LaxStr | None, _checked_booleans(ScheduleRequest)] = Field(default=None, description="When the copied chain is merged into a new full in the destination")
    active_full_enabled: LaxBool | None = Field(default=None, description=FULL_SCHEDULE_STATE)
    synthetic_full_enabled: LaxBool | None = Field(default=None, description=FULL_SCHEDULE_STATE)
    verify_schedule: Annotated[SkipValidation[ScheduleRequest] | LaxStr | None, _checked_booleans(ScheduleRequest)] = Field(default=None, description=VERIFY_SCHEDULE)
    verify_enabled: LaxBool | None = Field(default=None, description=VERIFY_STATE)
    verify_whole_chain_every: RawInt | None = Field(default=None, description=VERIFY_WHOLE_CHAIN_EVERY)
    description: LaxStr | None = None
    task_parameters: Annotated[SkipValidation[TaskParametersRequest] | None, _checked_booleans(TaskParametersRequest)] = Field(default=None, description="Compression and encryption of the copies; encrypted sources need an encryption key here")


CONFIG_BACKUP_REPOSITORIES = "The repositories the configuration backup goes into, by name (case-insensitive) or ID; at least one"
CONFIG_BACKUP_PASSWORD = "The password the configuration backups are encrypted with, at least 8 characters; kept encrypted with the server's credential key and never shown"
CONFIG_BACKUP_TARGET = "Store the export as a configuration backup of this server in this repository, .abr-catalog/<server ID>/config-<UTC time>, instead of handing it back; the newest 14 made so are kept"
CONFIG_BACKUP_SOURCE = "Import a configuration backup of this repository"
CONFIG_BACKUP_KEEP = "How many of the configuration backups it made the job keeps in each repository, 1 to 3650 (14 on creation); one still under Object Lock stays until its hold ends"
CONFIG_BACKUP_WHICH = "current (the default), the newest configuration backup of the server; previous, the one before it; or the name of one, as config-backups lists it"
CONFIG_BACKUP_SERVER = "The server whose configuration backup is meant, by its ID or host name. Omitted: this server; one that holds no restore point takes that of the only other server. Anything else is refused with config_backup_server_needed, whose details list the servers"
INVENTORY_BACKUP_REPOSITORIES = "The repositories the inventory backups go into, by name (case-insensitive) or ID; omitted on creation: the repositories of the inventory's backup jobs"
INVENTORY_BACKUP_PASSWORD = "The password the inventory backups are encrypted with, at least 8 characters; kept encrypted with the server's credential key and never shown. A backup made before a change keeps the password it was made with"
INVENTORY_BACKUP_KEEP = "How many of the backups it made the job keeps in each repository, 1 to 3650 (14 on creation); a backup still under Object Lock stays until its hold ends"
INVENTORY_BACKUP_RECOVERY_KEY = "true makes a new recovery key, which the answer shows once as new_recovery_key and which opens every backup made from then on besides the password; false stops using one. Only the key's public half is kept"
INVENTORY_BACKUP_SECRET = "The password of the job that made the backup, or its recovery key (abrk1-...); omitted: the passwords of this server's inventory-backup jobs of the inventory are tried"
REPLICATION_SOURCE_JOB = "The backup job whose restore points update the replica, by name (case-insensitive); or source_job_id. It must back up exactly one VM"
REPLICATION_SOURCE_VM = "The VM of the source job to replicate, by name or ID; null or omitted: its only VM"
REPLICATION_TARGET_INVENTORY = "The environment the replica lives in, by name; or target_inventory_id. Same platform as the source: VMware to VMware, Hyper-V to Hyper-V"
REPLICATION_TARGET_HOST = "Host of the target environment the replica is created on: its ID or its name (case-insensitive)"
REPLICATION_TARGET_DATASTORE = "Datastore (Hyper-V: storage path) the replica's disks are placed on: its ID or its name (case-insensitive)"
REPLICATION_NETWORK_MAP = "Network mapping 'source=target', one entry per source network; a source network left out keeps a network of the same name"
REPLICATION_NAME = "Name of the replica VM on the target; required on create"
REPLICATION_AFTER_SOURCE = "true starts the job after each successful (or warning) run of the source backup job, instead of or together with the schedule"
REPLICATION_START_POINT = "Restore point the first run creates the replica from; null or omitted: the newest one"
REPLICATION_LOCKED = "Cannot be changed after the replica is created"


class CreateReplicationJobRequest(_LenientModel):
    name: LaxStr | None = None
    source_job: LaxStr | None = Field(default=None, description=REPLICATION_SOURCE_JOB)
    source_job_id: LaxStr | None = Field(default=None, description=REPLICATION_SOURCE_JOB)
    source_vm: LaxStr | None = Field(default=None, description=REPLICATION_SOURCE_VM)
    target_inventory: LaxStr | None = Field(default=None, description=REPLICATION_TARGET_INVENTORY)
    target_inventory_id: LaxStr | None = Field(default=None, description=REPLICATION_TARGET_INVENTORY)
    target_host: LaxStr | None = Field(default=None, description=REPLICATION_TARGET_HOST)
    target_datastore: LaxStr | None = Field(default=None, description=REPLICATION_TARGET_DATASTORE)
    network_map: list[LaxStr] | LaxStr | None = Field(default=None, description=REPLICATION_NETWORK_MAP)
    replica_name: LaxStr | None = Field(default=None, description=REPLICATION_NAME)
    run_after_source: LaxBool | None = Field(default=None, description=REPLICATION_AFTER_SOURCE)
    restore_point_id: LaxStr | None = Field(default=None, description=REPLICATION_START_POINT)
    schedule: Annotated[SkipValidation[ScheduleRequest] | LaxStr | None, _checked_booleans(ScheduleRequest)] = Field(default=None, description="When the replica is updated; null or omitted: only manually or after the source backup")
    enabled: LaxBool | None = Field(default=None, description="Used only when no schedule is given; with a schedule its own enabled decides. null or omitted: true")
    description: LaxStr | None = None


class CreateConfigBackupJobRequest(_LenientModel):
    name: LaxStr | None = None
    repos: list[LaxStr] | LaxStr | None = Field(default=None, description=CONFIG_BACKUP_REPOSITORIES)
    repo_ids: list[LaxStr] | LaxStr | None = Field(default=None, description=CONFIG_BACKUP_REPOSITORIES)
    password: LaxStr | None = Field(default=None, description=CONFIG_BACKUP_PASSWORD)
    keep: RawInt | None = Field(default=None, description=CONFIG_BACKUP_KEEP)
    schedule: Annotated[SkipValidation[ScheduleRequest] | LaxStr | None, _checked_booleans(ScheduleRequest)] = Field(default=None, description="When the catalog is exported; null or omitted: only manually")
    enabled: LaxBool | None = Field(default=None, description="Used only when no schedule is given; with a schedule its own enabled decides. null or omitted: true")
    description: LaxStr | None = None


class CreateInventoryBackupJobRequest(_LenientModel):
    name: LaxStr | None = None
    inventory: LaxStr | None = Field(default=None, description=f"{INVENTORY_NAME}; one whose platform has inventory backups (Proxmox VE)")
    inventory_id: LaxStr | None = Field(default=None, description=INVENTORY_ID)
    repos: list[LaxStr] | LaxStr | None = Field(default=None, description=INVENTORY_BACKUP_REPOSITORIES)
    repo_ids: list[LaxStr] | LaxStr | None = Field(default=None, description=INVENTORY_BACKUP_REPOSITORIES)
    password: LaxStr | None = Field(default=None, description=INVENTORY_BACKUP_PASSWORD)
    keep: RawInt | None = Field(default=None, description=INVENTORY_BACKUP_KEEP)
    recovery_key: LaxBool | None = Field(default=None, description=INVENTORY_BACKUP_RECOVERY_KEY)
    schedule: Annotated[SkipValidation[ScheduleRequest] | LaxStr | None, _checked_booleans(ScheduleRequest)] = Field(default=None, description="When the configuration is backed up; null or omitted: daily at 02:00")
    enabled: LaxBool | None = Field(default=None, description="false makes the job disabled; null or omitted: true")
    description: LaxStr | None = None


class UpdateJobRequest(_LenientModel):
    name: LaxStr | None = None
    schedule: Annotated[SkipValidation[ScheduleRequest] | LaxStr | None, _checked_booleans(ScheduleRequest)] = Field(default=None, description="The job's regular schedule; null removes it, so the job runs manually again and its full schedules stay; omitted leaves it as it is")
    enabled: LaxBool | None = Field(default=None, description=f"true or false switches the whole job and its base schedule on or off; {OMITTED_KEEPS}")
    retention_days: RawInt | None = None
    retention_min_fulls: RawInt | None = Field(default=None, description=f"0 to 100; 0 switches it off; {OMITTED_KEEPS}")
    gfs_weekly: RawInt | None = None
    gfs_monthly: RawInt | None = None
    gfs_yearly: RawInt | None = None
    gfs_enabled: LaxBool | None = Field(default=None, description=f"false suspends GFS protection and keeps the counts, true resumes it; {OMITTED_KEEPS}")
    active_full_days: list[Any] | LaxStr | None = Field(default=None, description=LEGACY_FULL_DAYS)
    synthetic_full_days: list[Any] | LaxStr | None = Field(default=None, description=LEGACY_FULL_DAYS)
    active_full_schedule: Annotated[SkipValidation[ScheduleRequest] | LaxStr | None, _checked_booleans(ScheduleRequest)] = None
    synthetic_full_schedule: Annotated[SkipValidation[ScheduleRequest] | LaxStr | None, _checked_booleans(ScheduleRequest)] = None
    active_full_enabled: LaxBool | None = Field(default=None, description=FULL_SCHEDULE_STATE_EDIT)
    synthetic_full_enabled: LaxBool | None = Field(default=None, description=FULL_SCHEDULE_STATE_EDIT)
    verify_schedule: Annotated[SkipValidation[ScheduleRequest] | LaxStr | None, _checked_booleans(ScheduleRequest)] = Field(default=None, description=VERIFY_SCHEDULE_EDIT)
    verify_enabled: LaxBool | None = Field(default=None, description=VERIFY_STATE)
    verify_whole_chain_every: RawInt | None = Field(default=None, description="1 to 100; omitted keeps it")
    description: LaxStr | None = None
    task_parameters: Annotated[SkipValidation[TaskParametersRequest] | None, _checked_booleans(TaskParametersRequest)] = Field(default=None, description="Merged into the stored ones: a key set to null goes back to its default, keys left out are kept")
    repo: LaxStr | None = Field(default=None, description=REPOSITORY_NAME)
    repo_id: LaxStr | None = Field(default=None, description=REPOSITORY_ID)
    inventory: LaxStr | None = Field(default=None, description=INVENTORY_NAME)
    inventory_id: LaxStr | None = Field(default=None, description=INVENTORY_ID)
    vms: list[LaxStr] | LaxStr | None = Field(default=None, description=f"{JOB_VMS}; replaces the job's VM list")
    source_job: LaxStr | None = Field(default=None, description="Backup copy and replication jobs only: the source job by name (case-insensitive); or source_job_id")
    source_job_id: LaxStr | None = Field(default=None, description="Backup copy and replication jobs only: the source job by ID; or source_job")
    source_vm: LaxStr | None = Field(default=None, description=f"Replication jobs only: {REPLICATION_SOURCE_VM}. {REPLICATION_LOCKED}")
    target_inventory: LaxStr | None = Field(default=None, description=f"Replication jobs only: {REPLICATION_TARGET_INVENTORY}. {REPLICATION_LOCKED}")
    target_inventory_id: LaxStr | None = Field(default=None, description=f"Replication jobs only. {REPLICATION_LOCKED}")
    target_host: LaxStr | None = Field(default=None, description=f"Replication jobs only: {REPLICATION_TARGET_HOST}. {REPLICATION_LOCKED}")
    target_datastore: LaxStr | None = Field(default=None, description=f"Replication jobs only: {REPLICATION_TARGET_DATASTORE}. {REPLICATION_LOCKED}")
    network_map: list[LaxStr] | LaxStr | None = Field(default=None, description=f"Replication jobs only: {REPLICATION_NETWORK_MAP}. {REPLICATION_LOCKED}")
    replica_name: LaxStr | None = Field(default=None, description="Replication jobs only: a new name; an existing replica is renamed on the next run")
    run_after_source: LaxBool | None = Field(default=None, description=f"Replication jobs only: {REPLICATION_AFTER_SOURCE}")
    restore_point_id: LaxStr | None = Field(default=None, description=f"Replication jobs only: {REPLICATION_START_POINT}. Used until the replica is created")
    copy_mode: LaxStr | None = Field(default=None, description=COPY_MODE)
    source_jobs: list[LaxStr] | LaxStr | None = Field(default=None, description=COPY_SOURCE_JOBS)
    source_job_ids: list[LaxStr] | LaxStr | None = Field(default=None, description=COPY_SOURCE_JOB_IDS)
    source_repositories: list[LaxStr] | LaxStr | None = Field(default=None, description=COPY_SOURCE_REPOSITORIES)
    source_repository_ids: list[LaxStr] | LaxStr | None = Field(default=None, description=COPY_SOURCE_REPOSITORY_IDS)
    run_after_job: LaxStr | None = Field(default=None, description=COPY_RUN_AFTER)
    run_after_job_id: LaxStr | None = Field(default=None, description=COPY_RUN_AFTER)
    retry_count: RawInt | None = Field(default=None, description=JOB_RETRY_COUNT)
    retry_interval_minutes: RawInt | None = Field(default=None, description=JOB_RETRY_INTERVAL)
    copy_window: list[Any] | LaxStr | None = Field(default=None, description=COPY_WINDOW)
    repos: list[LaxStr] | LaxStr | None = Field(default=None, description=f"Config-backup and inventory-backup jobs only: {CONFIG_BACKUP_REPOSITORIES}; replaces the list")
    repo_ids: list[LaxStr] | LaxStr | None = Field(default=None, description=f"Config-backup and inventory-backup jobs only: {CONFIG_BACKUP_REPOSITORIES}; replaces the list")
    password: LaxStr | None = Field(default=None, description=f"Config-backup and inventory-backup jobs only: {CONFIG_BACKUP_PASSWORD}")
    keep: RawInt | None = Field(default=None, description=f"Config-backup and inventory-backup jobs only: {INVENTORY_BACKUP_KEEP}")
    recovery_key: LaxBool | None = Field(default=None, description=f"Inventory-backup jobs only: {INVENTORY_BACKUP_RECOVERY_KEY}")


class StartJobRequest(_LenientModel):
    force_full: LaxBool | None = Field(default=None, description="true takes an active full backup now; false, null or omitted lets the job's schedules decide. Not together with force_synthetic")
    force_synthetic: LaxBool | None = Field(default=None, description="true builds a synthetic full from the stored chain (it needs a full and at least one incremental); false, null or omitted lets the schedules decide")
    target_repository_id: LaxStr | None = Field(default=None, description="With force_synthetic only: ID, not name, of the repository to write the synthetic full to; omitted, the job's own")


class RunRetentionRequest(_LenientModel):
    dry_run: LaxBool | None = Field(default=None, description="true only reports what retention would remove; false, null or omitted runs it and deletes the expired restore points")


class StopSessionRequest(_LenientModel):
    force: LaxBool | None = Field(default=None, description="Only worded differently in the session log; a stop works the same with true, false, null or omitted")


class ImportBackupRequest(_LenientModel):
    path: LaxStr | None = Field(
        default=None,
        description="A session folder (or its manifest.json) imports that session; any other folder, such as a "
        "repository root or a job's or VM's folder, imports every session found under it, oldest first",
    )
    repo: LaxStr | None = Field(default=None, description=REPOSITORY_NAME)
    repo_id: LaxStr | None = Field(default=None, description=REPOSITORY_ID)


class BackupImportSessionDTO(_LenientModel):
    path: DocStr = Field(default=None, description="The session folder")
    result: DocStr = Field(default=None, description="imported, already_imported or failed")
    restore_point_id: DocStr = None
    backup_id: DocStr = None
    message: DocStr = Field(default=None, description="Why the session was not imported")


class BackupFolderImportResult(_LenientModel):
    path: DocStr = None
    repository_id: DocStr = None
    repository_name: DocStr = None
    sessions_found: DocInt = None
    imported: DocInt = None
    already_imported: DocInt = None
    failed: DocInt = None
    backup_ids: list[DocStr] | DocArray = Field(default=None, description="The chains the sessions are in")
    sessions: list[BackupImportSessionDTO] | DocArray = None


class CreateUserRequest(_LenientModel):
    name: LaxStr | None = None
    password: LaxStr | None = None
    fullName: LaxStr | None = None
    role: LaxStr | None = Field(default=None, description=ROLE)


class CreateRoleRequest(_LenientModel):
    name: LaxStr | None = Field(default=None, description="Unique among all roles, in any case; a clone without one is named \"<source> (copy)\"")
    description: LaxStr | None = None
    allowed_functions: SkipValidation[list[str]] | None = Field(default=None, description="The function IDs the role allows (GET /functions); every other one is disabled. Required unless clone_from is given")
    clone_from: LaxStr | None = Field(default=None, description="A built-in or custom role, by ID or name, whose functions and description the new role starts from")


class UpdateRoleRequest(_LenientModel):
    name: LaxStr | None = Field(default=None, description=f"A new unique name; {OMITTED_KEEPS}")
    description: LaxStr | None = Field(default=None, description=f"An empty text clears it; {OMITTED_KEEPS}")
    allowed_functions: SkipValidation[list[str]] | None = Field(default=None, description=f"The whole new list of allowed function IDs; {OMITTED_KEEPS}")


class UpdateUserRequest(_LenientModel):
    name: LaxStr | None = Field(default=None, description=f"The login name; the password stays as it was unless a new one is given; {OMITTED_KEEPS}")
    password: LaxStr | None = Field(default=None, description=f"A new password, which signs the user out everywhere; not for the caller's own, which needs the current one (POST /auth/change-password); {OMITTED_KEEPS}")
    fullName: LaxStr | None = None
    role: LaxStr | None = Field(default=None, description=f"{ROLE}; {OMITTED_KEEPS}")
    enabled: SkipValidation[bool] | None = Field(default=None, description=f"false stops the user signing in, true lets them again; {OMITTED_KEEPS}")
    totp_reset: SkipValidation[bool] | None = Field(default=None, description=f"true turns off another user's two-factor sign-in and signs them out everywhere, for a lost authenticator; {OMITTED_KEEPS}")




class UserResult(_LenientModel):
    id: DocStr = None
    name: DocStr = None
    fullName: DocStr = None
    role: DocStr = None
    enabled: DocBool = None
    created_at: DocStr = None
    passwordPolicyExempt: DocBool = None
    totpEnabled: DocBool = None





class StartRestoreTarget(_LenientModel):
    inventory_id: LaxStr | None = Field(default=None, description=RESTORE_TARGET_INVENTORY_ID)
    inventory: LaxStr | None = Field(default=None, description=RESTORE_TARGET_INVENTORY_NAME)
    host_id: LaxStr | None = Field(default=None, description="Host to restore onto: its ID or its name (case-insensitive)")
    datastore_id: LaxStr | None = Field(default=None, description="Datastore to place the VM on: its ID or its name (case-insensitive)")
    vm_name: LaxStr | None = Field(default=None, description="Name of the restored VM; null or omitted, the restore context's default")
    folder_id: LaxStr | None = Field(default=None, description="Not supported yet; a value is refused")
    resource_pool_id: LaxStr | None = Field(default=None, description="Not supported yet; a value is refused")


class StartRestoreOptions(_LenientModel):
    power_on_after_restore: LaxBool | None = Field(default=None, description=POWER_ON)
    preserve_mac_addresses: LaxBool | None = Field(default=None, description=PRESERVE_MAC)
    preserve_firmware: LaxBool | None = Field(default=None, description=PRESERVE_FIRMWARE)
    connect_nics: LaxBool | None = Field(default=None, description=CONNECT_NICS)
    cluster_role: LaxBool | None = Field(default=None, description=CLUSTER_ROLE)
    disk_provisioning: LaxStr | None = None


class StartRestoreNetworkMapping(_LenientModel):
    source_nic_id: LaxStr | None = Field(default=None, description="A source network adapter's ID as GET /restore/context lists it under source_vm.nics")
    target_network_id: LaxStr | None = Field(default=None, description="Network to connect it to, as GET /restore/context lists it under networks")


class VerifyBackupRequest(_LenientModel):
    encryption_key: LaxStr | None = None
    quick: bool | None = Field(
        default=None,
        description=(
            "Check without reading the data: each backup's index, and on S3 storage that keeps CRC32C checksums, that "
            "it was given the data the index describes. It does not tell whether the storage still holds the data "
            "intact, and clears no corrupt mark. 409 disk_tool_too_old when the server's disk tool cannot do it"
        ),
    )


class AddEncryptionKeysRequest(_LenientModel):
    encryption_keys: list[LaxStr] | None = Field(
        default=None, description="The keys to try on each encrypted restore point that has none, at most 32"
    )
    encryption_key: LaxStr | None = Field(default=None, description="One key, instead of encryption_keys")


class AddEncryptionKeysResult(_LenientModel):
    backup_id: DocStr = None
    job_id: DocStr = None
    job_name: DocStr = None
    needs_current_key: DocBool = Field(
        default=None, description="A job's keys only: it encrypts and still needs the key of its next backups"
    )
    restore_points: DocInt = None
    already_keyed: DocInt = Field(default=None, description="Encrypted restore points that had a key")
    keyed: DocObjectArray = Field(
        default=None,
        description="Restore points a key opened: restore_point_id and key, the position of the key in the request from 1",
    )
    unmatched: DocStrArray = Field(default=None, description="Restore points no given key opens")
    errors: DocObjectArray = Field(default=None, description="Restore points whose backups cannot be read, with why")
    keyed_count: DocInt = None
    unmatched_count: DocInt = None
    errors_count: DocInt = None

class RestoreConversion(_LenientModel):
    mode: LaxStr | None = Field(
        default=None,
        description=(
            "adapt changes the guest to run on the target platform; disk_only writes the disks as they are and takes none "
            "of the choices for the guest; null or omitted: adapt"
        ),
    )
    network: LaxStr | None = Field(
        default=None,
        description=(
            "keep sets the guest's static addresses again on the new network adapters, dhcp makes it ask a DHCP server; "
            "null or omitted: the server's default"
        ),
    )
    remove_tools: LaxBool | None = Field(
        default=None, description="Remove the source platform's tools from the guest; null or omitted: true with adapt"
    )
    install_tools: LaxBool | None = Field(
        default=None, description="Install the target platform's tools or agent in the guest; null or omitted: true with adapt"
    )
    wait_for_first_boot: LaxBool | None = Field(
        default=None,
        description="true ends the session only when the guest has started, and needs power_on; null or omitted: false",
    )
    disk_controller: LaxStr | None = Field(
        default=None, description="Model of the disk controller, as GET /restore/context lists it; null or omitted: the target's default"
    )
    adapter_model: LaxStr | None = Field(
        default=None, description="Model of the network adapters, as GET /restore/context lists it; null or omitted: the target's default"
    )
    adapter_vlans: DocStrArray = Field(
        default=None,
        description=(
            "The VLANs of network adapters of the new VM: each adapter=VLAN, the adapter by the ID or label that GET "
            "/restore/context lists under source_vm.nics, the VLAN 1 to 4094 or none. Without it an adapter keeps the VLAN "
            "the restore point records, and one from vSphere has none. Refused for vSphere, whose port groups have the VLAN"
        ),
    )
    accept_warnings: LaxBool | None = Field(
        default=None, description="true confirms the warnings of the report, without which a restore that has some does not start"
    )


class StartRestoreRequest(_LenientModel):
    restore_point_id: LaxStr | None = Field(default=None, description=RESTORE_POINT_ID)
    point_id: LaxStr | None = Field(default=None, description=RESTORE_POINT_ID)
    backup_id: LaxStr | None = Field(default=None, description=RESTORE_BACKUP)
    backup: LaxStr | None = Field(default=None, description=RESTORE_BACKUP)
    inventory_id: LaxStr | None = Field(default=None, description="ID of the inventory the restore point was backed up from; refused with 409 when it does not match")
    repository_id: LaxStr | None = Field(default=None, description="Repository holding the restore point, by ID (repository_id and repo_id are the same field); refused when it does not hold it")
    repository: LaxStr | None = Field(default=None, description="Repository holding the restore point, by name (case-insensitive); repository and repo are the same field")
    repo_id: LaxStr | None = Field(default=None, description="Repository holding the restore point, by ID (repository_id and repo_id are the same field); refused when it does not hold it")
    repo: LaxStr | None = Field(default=None, description="Repository holding the restore point, by name (case-insensitive); repository and repo are the same field")
    restore_mode: LaxStr | None = Field(default=None, description="new_vm (also new) or in_place (also overwrite, needs force); null or omitted: new_vm, or in_place when only force is given")
    target: Annotated[SkipValidation[StartRestoreTarget] | None, _checked_booleans(StartRestoreTarget)] = None
    options: Annotated[SkipValidation[StartRestoreOptions] | None, _checked_booleans(StartRestoreOptions)] = None
    network_mappings: Annotated[SkipValidation[list[StartRestoreNetworkMapping]] | None, _checked_booleans(StartRestoreNetworkMapping)] = None
    network_map: DocStrArray = None
    datastore_map: DocStrArray = None
    disk_datastore_map: DocStrArray = None
    nic_network_map: DocStrArray = None
    datastore_mappings: Annotated[SkipValidation[list[RestoreDatastoreMapping]] | None, _checked_booleans(RestoreDatastoreMapping)] = None
    target_inventory: LaxStr | None = Field(default=None, description=RESTORE_TARGET_INVENTORY_NAME)
    target_inventory_id: LaxStr | None = Field(default=None, description=RESTORE_TARGET_INVENTORY_ID)
    target_host: LaxStr | None = Field(default=None, description=RESTORE_TARGET_HOST)
    target_host_id: LaxStr | None = Field(default=None, description=RESTORE_TARGET_HOST)
    target_datastore: LaxStr | None = Field(default=None, description=RESTORE_TARGET_DATASTORE)
    target_datastore_id: LaxStr | None = Field(default=None, description=RESTORE_TARGET_DATASTORE)
    target_vm_name: LaxStr | None = Field(default=None, description="Name of the restored VM; target_vm_name and name are the same field; null or omitted, the restore context's default")
    name: LaxStr | None = Field(default=None, description="Name of the restored VM; target_vm_name and name are the same field; null or omitted, the restore context's default")
    power_on: LaxBool | None = Field(default=None, description=f"{POWER_ON}; power_on and power_on_after_restore are the same field")
    power_on_after_restore: LaxBool | None = Field(default=None, description=f"{POWER_ON}; power_on and power_on_after_restore are the same field")
    preserve_mac_addresses: LaxBool | None = Field(default=None, description=PRESERVE_MAC)
    preserve_firmware: LaxBool | None = Field(default=None, description=PRESERVE_FIRMWARE)
    connect_nics: LaxBool | None = Field(default=None, description=CONNECT_NICS)
    cluster_role: LaxBool | None = Field(default=None, description=CLUSTER_ROLE)
    disk_provisioning: LaxStr | None = Field(default=None, description="thin, thick or eager-zeroed; disk_provisioning and disk_type are the same field; null or omitted keeps the source's")
    disk_type: LaxStr | None = Field(default=None, description="thin, thick or eager-zeroed; disk_provisioning and disk_type are the same field; null or omitted keeps the source's")
    encryption_key: LaxStr | None = None
    force: LaxBool | None = Field(default=None, description="true authorizes an in-place restore that overwrites the source VM; refused for a restore to a new VM")
    conversion: Annotated[SkipValidation[RestoreConversion] | None, _checked_booleans(RestoreConversion)] = Field(
        default=None,
        description=(
            "Restores the VM as a new one on another platform than the one it was backed up on, with these choices; an "
            "empty object takes the defaults. Needs the target inventory and the right restore.cross_platform"
        ),
    )


class ConversionReportDTO(_LenientModel):
    allowed: DocBool = Field(default=None, description="false when refusals hold something: the restore does not start")
    needs_confirmation: DocBool = Field(
        default=None, description="true when warnings or not_carried hold something: the start needs conversion.accept_warnings"
    )
    disk_only_possible: DocBool = Field(default=None, description="Whether the disks could be restored alone, with mode disk_only")
    refusals: DocObjectArray = Field(default=None, description="What rules the restore out: code and text")
    warnings: DocObjectArray = Field(default=None, description="What to know before the restore: code and text")
    not_carried: DocObjectArray = Field(default=None, description="What the source VM has and the restored one does not get: code and text")
    conversion: DocObject = Field(default=None, description="The platforms and the choices, with the defaults filled in")
    guest: DocObject = Field(
        default=None,
        description=(
            "inspected tells whether the disks were read. Then name, family (windows, linux), version (the build of a "
            "Windows) and architecture are what they hold, otherwise name and family are what the restore point records. "
            "inspection is the session that reads them, or null when the report needs none: its state (running, done or "
            "failed), session_id and message. While it is running, allowed is false with the refusal "
            "guest_inspection_running: ask for the report again"
        ),
    )
    target_vm: DocObject = Field(default=None, description="The VM the restore would make: firmware, CPU, memory, disks and adapters with their targets")


class RestoreStartResult(SessionDTO):
    restore_session_id: DocStr = None
    session_state: DocStr = None
    status: DocStr = None
    restore_mode: DocStr = None
    source_inventory_id: DocStr = None
    source_inventory_name: DocStr = None
    source_vm_id: DocStr = None
    target_inventory_id: DocStr = None
    target_inventory_name: DocStr = None
    target_host_id: DocStr = None
    target_host_name: DocStr = None
    target_datastore_id: DocStr = None
    datastore_name: DocStr = None
    new_name: DocStr = None





class RestoreVmDTO(_LenientModel):
    vm_id: DocStr = None
    vm_name: DocStr = None
    inventory: _Ref | DocObject = None
    restore_available: DocBool = None
    latest_restore_point: RestorePointDTO | DocObject = None


class RestoreVmList(_LenientModel):
    items: list[RestoreVmDTO] | DocArray = None


class RestorePointList(_LenientModel):
    items: list[RestorePointDTO] | DocArray = None






class RestoreContextPointDTO(_LenientModel):
    id: DocStr = None
    type: DocStr = None
    status: DocStr = None
    health: DocStr = None
    available: DocBool = None
    timestamp: DocStr = None
    backup_id: DocStr = None
    job_id: DocStr = None
    job_name: DocStr = None
    inventory_id: DocStr = None
    inventory: _Ref | DocObject = None
    repository_id: DocStr = None
    repository_type: DocStr = None
    repository: _Ref | DocObject = None


class RestoreSourceVmDTO(_LenientModel):
    id: DocStr = None
    name: DocStr = None
    instance_uuid: DocStr = None
    guest_id: DocStr = None
    guest_os: DocStr = None
    firmware: DocStr = None
    cpu_count: DocInt = None
    cores_per_socket: DocInt = Field(default=None, description="Cores per socket the restore point records; null for a point made before they were recorded")
    tpm_enabled: DocBool = Field(default=None, description="Whether the source VM had a vTPM, as the restore point records it; null for a point that does not record it")
    memory_mb: DocInt = None
    disks: DocObjectArray = None
    nics: DocObjectArray = Field(
        default=None,
        description=(
            "The source VM's network adapters: id, label, source_network, connected, model (on VMware vmxnet3, e1000e, e1000, "
            "vmxnet2, vmxnet, pcnet32, sriov or vmxnet3vrdma; the adapter model Proxmox VE records; null when the point "
            "does not record it), mac_address and "
            "mac_address_source (restore_point when the point records it, inventory when it comes from the VM in the "
            "inventory, as for points made before MAC addresses were recorded)"
        ),
    )
    folder: DocStr = None
    original_host: DocStr = None
    original_datastore: DocStr = None
    resource_pool: DocStr = None


class RestoreTargetsDTO(_LenientModel):
    inventories: DocObjectArray = None
    hosts: DocObjectArray = None
    datastores: DocObjectArray = None
    networks: DocObjectArray = None
    folders: DocObjectArray = None
    resource_pools: DocObjectArray = None
    existing_vms: DocObjectArray = None
    other_platform_inventories: DocObjectArray = Field(
        default=None,
        description="Inventories of other platforms, which a restore with conversion can have as its target, in the form of inventories",
    )


class RestoreDefaultsDTO(_LenientModel):
    restore_mode: DocStr = None
    target_inventory_id: DocStr = None
    target_host_id: DocStr = None
    target_datastore_id: DocStr = None
    target_vm_name: DocStr = None
    disk_provisioning: DocStr = None
    power_on_after_restore: DocBool = None
    preserve_mac_addresses: DocBool = None
    preserve_firmware: DocBool = None
    connect_nics: DocBool = None
    network_mappings: DocObjectArray = None
    datastore_mappings: DocObjectArray = None


class RestoreCapabilitiesDTO(_LenientModel):
    supports_in_place_restore: DocBool = None
    supports_network_mapping: DocBool = None
    supports_datastore_mapping: DocBool = None
    supports_disk_provisioning: DocBool = None
    supports_folder_selection: DocBool = None
    supports_resource_pool_selection: DocBool = None
    supports_preserve_mac: DocBool = Field(default=None, description="Whether preserve_mac_addresses can be true for this restore point")
    preserve_mac_unavailable_reason: DocStr = Field(default=None, description="Why preserve_mac_addresses cannot be true for this restore point; null when it can")
    supports_power_on_after_restore: DocBool = None
    supports_connect_nics: DocBool = None


class RestoreContextDTO(_LenientModel):
    restore_point: RestoreContextPointDTO | DocObject = None
    source_vm: RestoreSourceVmDTO | DocObject = None
    targets: RestoreTargetsDTO | DocObject = None
    defaults: RestoreDefaultsDTO | DocObject = None
    capabilities: RestoreCapabilitiesDTO | DocObject = None
    conversion: DocObject = Field(
        default=None,
        description=(
            "With a target_inventory_id of another platform: the choices of a restore to it (disk_controllers, "
            "adapter_models, supports_adapter_vlans), their defaults, whether the MAC addresses can be kept (preserve_mac_problem says why not), "
            "and what rules the restore out (refusals, disk_only_refusals) or is not carried over (not_carried)"
        ),
    )


FLR_VOLUME = "ID of a volume of the session (v1, v2 ...), as GET /restore/files/sessions/{id} lists them"
FLR_PATH = "Path from the volume's root, with forward slashes: / is the root, /etc/hosts a file in it"


class FileSystemOsDTO(_LenientModel):
    id: DocStr = Field(default=None, description="os1, os2 ...: what volumes refer to in os")
    type: DocStr = Field(default=None, description="linux, windows or another type that inspection names")
    distro: DocStr = None
    product: DocStr = None
    version: DocStr = None
    hostname: DocStr = None
    arch: DocStr = None


class FileVolumeDTO(_LenientModel):
    id: str = Field(description="The volume's ID in this session: v1, v2 ...")
    device: DocStr = Field(default=None, description="The device in the restore point, as the guest's disks hold it: /dev/sda1, /dev/vg0/root")
    type: DocStr = Field(default=None, description="File system or volume type: ext4, xfs, btrfs, ntfs, vfat, exfat, crypto_luks, bitlocker ...")
    label: DocStr = None
    uuid: DocStr = None
    size: DocInt = Field(default=None, description="Size of the volume in bytes")
    used: DocIntOrNull = Field(default=None, description="Bytes in use, when the file system tells; null otherwise")
    state: DocStr = Field(default=None, description="mounted (it can be read), locked (encrypted), unsupported, incomplete (a part of it is missing) or unreadable")
    reason: DocStr = Field(default=None, description="Why a volume that is not mounted cannot be read")
    mountpoint: DocStr = Field(default=None, description="Linux volumes the operating system mounts: where, for example / or /home")
    drive: DocStr = Field(default=None, description="Windows volumes with a drive letter: the letter, for example C")
    subvolume: DocStr = Field(default=None, description="btrfs: the subvolume this volume shows")
    os: DocStr = Field(default=None, description="The operating system the volume belongs to, by its id in os")
    notes: DocStrArray = Field(default=None, description="What was done to read it, for example a replayed NTFS log")


class FileBusyDTO(_LenientModel):
    request: DocStr = Field(default=None, description="What holds the session: download, find or size")
    started_at: DocStr = Field(default=None, description="When it started, UTC")
    user: _Ref | DocObject = Field(default=None, description="Who started it")
    seconds: DocInt = Field(default=None, description="find and size: their time limit, after which they stop")
    filename: DocStr = Field(default=None, description="download: the name the archive is offered under")
    format: DocStr = Field(default=None, description="download: tar.gz or zip")
    items: DocInt = Field(default=None, description="download: the number of items selected")
    bytes: DocInt = Field(default=None, description="download: bytes of the archive made so far")


class FileBrowseStateDTO(_LenientModel):
    state: DocStr = Field(default=None, description="starting, ready, closing, ended or failed")
    stage: DocStr = Field(default=None, description="While starting: disks, launch, inspect or mount")
    owner: _Ref | DocObject = Field(default=None, description="The user who opened the session")
    point_created_at: DocStr = Field(default=None, description="When the restore point was taken")
    os: list[FileSystemOsDTO] | DocArray = Field(default=None, description="Operating systems found, once ready")
    volumes: list[FileVolumeDTO] | DocArray = Field(default=None, description="Volumes found, once ready, readable or not")
    kvm: DocBool = Field(default=None, description="true when the session's appliance runs with hardware virtualization; false when it is emulated (TCG), which is slower")
    ready_seconds: DocNum = Field(default=None, description="Seconds the session took to open")
    idle_minutes: DocInt = Field(default=None, description="The session closes after this many minutes without a request")
    lifetime_hours: DocInt = Field(default=None, description="The session closes after this many hours in any case")
    busy: FileBusyDTO | DocObject = Field(default=None, description="null when the session takes requests at once; else the download, search or count that holds it, while other requests wait for a search or a count and are refused with 409 flr_session_busy during a download")


class FileSessionDTO(SessionDTO):
    file_browse: FileBrowseStateDTO | DocObject = None


class FileSessionList(_LenientModel):
    items: list[FileSessionDTO]


class OpenFileSessionRequest(_LenientModel):
    restore_point_id: LaxStr | None = Field(default=None, description="ID of the restore point to open, as GET /restore/points lists it; restore_point_id and point_id are the same field")
    point_id: LaxStr | None = Field(default=None, description="ID of the restore point to open; restore_point_id and point_id are the same field")
    repository_id: LaxStr | None = Field(default=None, description="Read the point from this repository, a backup copy's, by ID, not its name; null or omitted: where the point is")
    repository: LaxStr | None = Field(default=None, description="Read the point from this repository, a backup copy's, by name, not its ID (case-insensitive)")
    encryption_key: LaxStr | None = Field(default=None, description="Decryption key of an encrypted point whose key the server does not hold; a wrong key is refused before the session opens")


class FileEntryDTO(_LenientModel):
    name: DocStr = None
    type: DocStr = Field(default=None, description="file, folder, link, block, char, fifo, socket, or unknown for an entry that cannot be read")
    size: DocInt = Field(default=None, description="Size in bytes")
    mode: DocInt = Field(default=None, description="Permission bits, 0 to 0o7777")
    uid: DocInt = None
    gid: DocInt = None
    mtime_ns: DocInt = Field(default=None, description="Modified, in nanoseconds since 1970-01-01 UTC")
    atime_ns: DocInt = Field(default=None, description="Accessed, in nanoseconds since 1970-01-01 UTC")
    ctime_ns: DocInt = Field(default=None, description="Changed, in nanoseconds since 1970-01-01 UTC")
    link: DocStr = Field(default=None, description="Links only: the target, as the guest sees it")
    unreadable_name: DocBool = Field(default=None, description="true for a name that is not UTF-8: it is shown with replacement characters, cannot be opened alone, and its folder's download still carries it")


class FileListingDTO(_LenientModel):
    volume: DocStr = None
    path: DocStr = None
    total: DocInt = Field(default=None, description="Entries in the whole folder")
    entries: list[FileEntryDTO] | DocArray = Field(default=None, description="This page of the folder, sorted by name")
    next_cursor: DocStrOrNull = Field(default=None, description="Pass as cursor for the next page; null on the last page")


class FileAttributeDTO(_LenientModel):
    name: DocStr = None
    size: DocInt = None
    value: DocStr = Field(default=None, description="Base64 of the value, for values up to 4 KiB")


class FileDetailsDTO(FileEntryDTO):
    volume: DocStr = None
    path: DocStr = None
    nlink: DocInt = None
    inode: DocInt = None
    xattrs: list[FileAttributeDTO] | DocArray = Field(default=None, description="Extended attributes, where the file system has them; NTFS alternate data streams show here as user. attributes")
    acl: DocObject = Field(default=None, description="POSIX ACLs in their text form: access and, for folders, default")
    entries: DocInt = Field(default=None, description="Folders only: the number of entries")


class FindFilesRequest(_LenientModel):
    volume: LaxStr | None = Field(default=None, description=FLR_VOLUME)
    path: LaxStr | None = Field(default=None, description=f"Search below this folder; null or omitted: the root. {FLR_PATH}")
    pattern: LaxStr | None = Field(default=None, description="A name or a glob such as *.conf, without slashes: a name without wildcards finds the names that contain it")
    case_sensitive: LaxBool | None = Field(default=None, description="true matches letters case-sensitively; false, null or omitted ignores case")
    limit: LaxInt = Field(default=None, description="At most this many matches, 1 to 10,000; null or omitted: 1,000")
    seconds: LaxInt = Field(default=None, description="Stop after this many seconds, 1 to 600; null or omitted: 60")


class FileMatchDTO(FileEntryDTO):
    path: DocStr = None


class FindFilesResult(_LenientModel):
    volume: DocStr = None
    path: DocStr = None
    matches: list[FileMatchDTO] | DocArray = None
    truncated: DocStrOrNull = Field(default=None, description="null when the search went through every folder; results or time when it stopped at the limit")
    folders: DocInt = Field(default=None, description="Folders searched")
    unreadable: DocInt = Field(default=None, description="Folders and names that could not be read")
    seconds: DocNum = None


class FileSelectionItem(_LenientModel):
    volume: LaxStr | None = Field(default=None, description=FLR_VOLUME)
    path: LaxStr | None = Field(default=None, description=f"A file or a folder, with everything in it. {FLR_PATH}")


class FileSelectionRequest(_LenientModel):
    items: list[FileSelectionItem] | DocObjectArray = Field(default=None, description="The files and folders, 1 to 10,000, from one volume or several")
    seconds: LaxInt = Field(default=None, description="Stop counting after this many seconds, 1 to 600; null or omitted: 60")


class FileSelectionSizeDTO(_LenientModel):
    files: DocInt = None
    folders: DocInt = None
    links: DocInt = None
    others: DocInt = Field(default=None, description="Devices, pipes and sockets")
    bytes: DocInt = Field(default=None, description="Bytes of data in the files")
    unreadable: DocInt = None
    complete: DocBool = Field(default=None, description="false when counting stopped at its time limit: the numbers are then too low")
    seconds: DocNum = None


class FileDownloadRequest(_LenientModel):
    items: list[FileSelectionItem] | DocObjectArray = Field(default=None, description="The files and folders, 1 to 10,000, from one volume or several")
    format: LaxStr | None = Field(default=None, description="tar.gz (a gzip-compressed pax tar, with owners, modes, times, extended attributes and ACLs) or zip (with times); null or omitted: zip when every item is on a Windows drive, tar.gz otherwise")
    compression: LaxStr | None = Field(default=None, description="zip only: deflate, or store for files that do not compress; null or omitted: deflate")


class FileDownloadLinkDTO(_LenientModel):
    token: str = Field(description="The one-time token; the link holds it")
    url: str = Field(description="GET this path to download: once, without the session token, before expires_at")
    expires_at: str
    format: str
    compression: str
    filename: str = Field(description="The name the download is offered under")
    items: int = Field(description="The number of items selected")


class SystemVersionDTO(_LenientModel):
    product: DocStr = None
    version: DocStr = None
    cli_binary: DocStr = None


class SystemInfoDTO(_LenientModel):
    product: DocStr = None
    version: DocStr = None
    installation: DocStr = Field(
        default=None,
        description=(
            "How the server was installed: appliance when it runs from the appliance image, package when it was "
            "installed from packages on a host"
        ),
        json_schema_extra={"enum": ["appliance", "package"]},
    )
    hostname: DocStr = None
    os: DocStr = None
    kernel: DocStr = None
    uptime_sec: DocNum = None
    cpu_cores: DocInt = None
    memory_gb: DocNum = None
    timezone: DocStr = Field(default=None, description=SERVER_TIMEZONE)
    utc_offset: DocStr = Field(default=None, description=SERVER_UTC_OFFSET)




class TlsCertificateInstallRequest(_LenientModel):
    certificate: LaxStr | None = Field(
        default=None,
        description="PEM certificate: the server certificate first, then any intermediates in order.",
    )
    private_key: LaxStr | None = Field(
        default=None, description="PEM private key (RSA 2048+ or EC P-256/P-384/P-521)."
    )
    passphrase: LaxStr | None = Field(
        default=None, description="Passphrase of an encrypted private key; not stored."
    )


TLS_WARNING_CODES = [
    "expired",
    "expires_soon",
    "no_subject_alternative_names",
    "appliance_names_not_covered",
    "chain_incomplete",
]

DocTlsWarningArray = Annotated[
    Any,
    Field(
        json_schema_extra={
            "type": "array",
            "items": {
                "type": "object",
                "required": ["code", "message"],
                "properties": {
                    "code": {"type": "string", "enum": TLS_WARNING_CODES},
                    "message": {"type": "string"},
                    "days_remaining": {
                        "type": "integer",
                        "description": 'Only on "expires_soon": days left before the certificate expires.',
                    },
                    "appliance_names": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": (
                            'Only on "appliance_names_not_covered": this backup server\'s own host '
                            "names and addresses, none of which the certificate lists."
                        ),
                    },
                    "issuer": {
                        "type": "string",
                        "description": 'Only on "chain_incomplete": the issuer of the server certificate, which is not installed.',
                    },
                },
            },
        }
    ),
]


class TlsCertificateDTO(_LenientModel):
    source: DocStr
    auto_renew: DocBool
    subject: DocStr
    common_name: Any = Field(
        ...,
        json_schema_extra=STR_OR_NULL,
        description="Subject common name, or null when the certificate carries none."
    )
    issuer: DocStr
    issuer_common_name: Any = Field(
        ...,
        json_schema_extra=STR_OR_NULL,
        description="Issuer common name, or null when the issuer carries none."
    )
    self_signed: DocBool
    dns_names: DocStrArray
    ip_addresses: DocStrArray
    serial_number: DocStr
    fingerprint_sha256: DocStr
    key_type: DocStr
    not_before: DocStr
    not_after: DocStr
    days_remaining: DocInt
    expired: DocBool
    chain_length: DocInt
    installed_at: Any = Field(
        ...,
        json_schema_extra=STR_OR_NULL,
        description=(
            "When an administrator installed this certificate, ISO 8601. Null for a "
            'generated certificate, which nobody installed (source "generated", and for '
            "an administrator certificate copied over the files by hand)."
        )
    )
    installed_by: Any = Field(
        ...,
        json_schema_extra=STR_OR_NULL,
        description=(
            "Who installed this certificate. Null for a generated certificate, for one "
            "copied over the files by hand, and when the request carried no user."
        )
    )
    live_reload: DocBool
    warnings: DocTlsWarningArray


class TlsCertificateChangeDTO(TlsCertificateDTO):
    reloaded: DocBool


class SystemHealthDTO(_LenientModel):
    status: DocStr = None
    components: SystemComponentsDTO | DocObject = None
    counts: SystemCountsDTO | DocObject = None


class DeletedResult(_LenientModel):
    id: DocStr = None
    deleted: DocBool = None


class JobDeletedResult(DeletedResult):
    replica_deleted: DocBool = None
    replica_vm_name: DocStr = None
    removed_vms: DocStrArray = None
    kept_vms: DocStrArray = None
    files_left: DocStrArray = None
    message: DocStr = None


class RemovedResult(_LenientModel):
    id: DocStr = None
    removed: DocBool = None
    warnings: DocStrArray = Field(
        default=None,
        description="What could not be cleaned up, such as a Proxmox VE inventory's token and SSH key on a cluster "
        "that did not answer",
    )



class JobStartResult(_LenientModel):
    job: JobRefDTO | DocObject = None
    items: list[SessionDTO] | DocArray = None


class RetentionHoldDTO(_LenientModel):
    point_id: DocStr = None
    until: DocStr = None


class RetentionChainDTO(_LenientModel):
    job_id: DocStr = None
    vm_id: DocStr = None
    vm_name: DocStrOrNull = None
    repository_id: DocStrOrNull = None
    repository_name: DocStrOrNull = None
    points: DocInt = None
    kept: DocInt = None
    removed: DocStrArray = None
    held: list[RetentionHoldDTO] | DocObjectArray = None
    failed: DocStrArray = None
    pending_deletion: DocStrArray = None
    kept_for_chain: DocStrArray = None
    kept_min_fulls: DocStrArray = None
    skipped_reason: DocStrOrNull = None
    clock_blocked: DocStrOrNull = None


class RetentionSummaryDTO(_LenientModel):
    chains: DocInt = None
    points: DocInt = None
    removed: DocInt = None
    held: DocInt = None
    kept_min_fulls: DocInt = None
    failed: DocInt = None
    skipped: DocInt = None


class RetentionRunResult(_LenientModel):
    job_id: DocStr = None
    job_name: DocStr = None
    dry_run: DocBool = None
    clock_blocked: DocStrOrNull = None
    retention_days: DocInt = None
    retention_min_fulls: DocInt = None
    gfs: GfsDTO | DocObject = None
    summary: RetentionSummaryDTO | DocObject = None
    chains: list[RetentionChainDTO] | DocArray = None
    ran_at: DocStr = None



class SessionLogEntryDTO(_LenientModel):
    timestamp: DocStr = None
    level: DocStr = None
    component: DocStr = None
    message: DocStr = None


class SessionLogDTO(_LenientModel):
    id: DocStr = None
    logs: list[SessionLogEntryDTO] | DocArray = None


class StopSessionResult(_LenientModel):
    id: DocStr = None
    state: DocStr = None
    message: DocStr = None



class InventoryTreeResponse(_LenientModel):
    nodes: list[InventoryTreeNodeDTO] | DocArray = None


class BackupTreeResponse(_LenientModel):
    nodes: list[BackupTreeNodeDTO] | DocArray = None


class RepositoryJobDefinitions(_LenientModel):
    repository_id: DocStr = None
    repository_name: DocStr = None
    servers: DocObjectArray = Field(
        default=None,
        description=(
            "The servers that wrote job definitions into the repository, the last written first: server_id, own, "
            "documents (how many are kept) and newest, the newest document with its jobs, inventories, repositories "
            "and restore point states"
        ),
    )


class RepositoryCleanupRequest(_LenientModel):
    orphans: bool | None = Field(default=None, description="Remove orphaned sessions: disk data without a manifest")
    dry_run: bool | None = Field(default=None, description="true, the default, only names what would be removed")
    sessions: list[str] | None = Field(
        default=None, description="Remove only these session folders, as a dry run named them"
    )


class RepositoryCleanupResult(_LenientModel):
    repository_id: DocStr = None
    repository_name: DocStr = None
    dry_run: DocBool = None
    orphans: DocObjectArray = Field(default=None, description="Orphaned sessions: session, disks and bytes")
    orphan_count: DocInt = None
    kept: DocObjectArray = Field(default=None, description="Folders without a manifest that are kept, with why")
    removed: DocStrArray = None
    failed: DocObjectArray = None


class RepositoryRebuildRequest(_LenientModel):
    dry_run: bool | None = Field(default=None, description="Say what the rebuild would register, and change nothing")
    config_backup_password: LaxStr | None = Field(
        default=None,
        description=(
            "The password of the repository's configuration backup. With it the restore points, sessions, jobs and "
            "inventories the backup recorded for the sessions still in the repository come back from it, keys and "
            "credentials included, and only newer sessions are read from their manifests. Needs system.import as well"
        ),
    )
    config_backup: LaxStr | None = Field(default=None, description=f"With config_backup_password: {CONFIG_BACKUP_WHICH}")
    from_server: LaxStr | None = Field(default=None, description=f"With config_backup_password: {CONFIG_BACKUP_SERVER}. adopt_server_id names it as well")
    adopt_server_id: LaxStr | None = Field(
        default=None,
        description=(
            "A server without restore points goes on as this server, whose sessions it then takes as its own, as "
            "when it replaces a lost server; with a configuration backup the server that wrote it is adopted anyway"
        ),
    )
    wait: bool | None = Field(default=None, description="false answers at once with the session ID; the default waits for the report")


class RepositoryRebuildResult(_LenientModel):
    repository_id: DocStr = None
    repository_name: DocStr = None
    dry_run: DocBool = None
    session_id: DocStr = Field(default=None, description="The rebuild session; none for a dry run")
    result: DocStr = Field(default=None, description="running, when the request did not wait for the report")
    sessions_found: DocInt = Field(default=None, description="Session folders the listing found")
    already_registered: DocInt = Field(default=None, description="Of these, the ones the catalog holds already")
    classes: DocObject = Field(
        default=None,
        description=(
            "Sessions by class: complete, partial (registered as missing), orphan (no manifest, or a manifest without "
            "disks), foreign (written by another server, skipped) and unreadable (a manifest the tool cannot read)"
        ),
    )
    registered: DocObject = Field(
        default=None,
        description="Restore points registered: points, from_config_backup, from_manifests, missing and chain_broken",
    )
    manifests_read: DocInt = None
    chains: DocInt = None
    point_ids: DocObject = Field(default=None, description="How the points from manifests got their IDs: manifest, derived or new")
    jobs: DocObjectArray = Field(
        default=None, description="Jobs recreated, each with its source: config-backup, job-definitions or manifest; all disabled"
    )
    inventories: DocObjectArray = Field(default=None, description="Inventories recreated, each with its source, and inventory_backup, the inventory backup whose envelope gave a placeholder its name, cluster and nodes")
    sessions_recovered: DocInt = None
    encrypted_chains_without_keys: DocStrArray = None
    fallback_links: DocObjectArray = Field(default=None, description="Incrementals linked to the newest earlier session of their job and VM, with why")
    broken_links: DocObjectArray = Field(default=None, description="Incrementals no checked parent was found for; registered with a broken chain")
    skipped: DocObjectArray = None
    server: DocObject = Field(default=None, description="own, adopted and foreign: the server IDs of skipped sessions with their counts")
    written_under_repository_ids: DocStrArray = Field(
        default=None, description="Other repository IDs the manifests name; the points are registered under this repository's ID"
    )
    config_backup: DocObject = Field(
        default=None,
        description="The configuration backup the rebuild took from, with used true; or, with used false, servers, how many the repository holds of each server this one could take from, and a hint",
    )
    job_definitions: DocObject = Field(
        default=None, description="Whether job definitions of the repository were used, of which server and from when"
    )
    inventory_backups: DocObject = Field(
        default=None,
        description="inventories, how many inventories the repository holds inventory backups of; used, how many recreated inventories took their name, cluster and nodes from one; problems, envelopes that could not be read",
    )
    repository_settings: DocStrArray = Field(
        default=None, description="What the repository had before and an admin has to give again"
    )
    restore_point_states: DocObject = Field(
        default=None, description="Restore points given their GFS marks (gfs) or recycle bin state (recycle_bin) back"
    )
    seconds: DocNum = None


class RepositoryScanResult(_LenientModel):
    id: DocStr = None
    name: DocStr = None
    status: DocStr = None
    last_scan_at: DocStr = None
    catalog: RepositoryCatalogSummaryDTO | DocObject = None
    restore_points: RestorePointReconcileDTO | DocObject = None
    sessions_not_in_catalog: DocInt = Field(
        default=None,
        description="Backup session folders in the repository's folder that the catalog does not know (local and SMB repositories); absent when there are none",
    )
    import_hint: DocStr = Field(default=None, description="The abr repo rebuild command that registers them")
    pending_manifests: DocObject = Field(
        default=None, description="Manifests the repository had not taken: the restore points saved and failed"
    )
    migrated_manifests: DocObject = Field(
        default=None,
        description="Sessions of 26.11 and earlier given their manifest.abrm: the restore points saved and failed",
    )
    warnings: DocStrArray = Field(
        default=None,
        description="That the folder's mode was changed, and why the backup sessions in it could not be listed",
    )


class S3TestResult(_LenientModel):
    status: DocStr = None
    message: DocStr = None
    checks: list[VerifyCheckDTO] | DocArray = None


class RepositoryVerifyResult(RepositoryDTO):
    message: DocStr = None
    checks: list[VerifyCheckDTO] | DocArray = None
    immutability_effect: ImmutabilityEffectDTO | DocObject = None
    pending_manifests: DocObject = Field(
        default=None, description="Manifests the repository had not taken: the restore points saved and failed"
    )
    migrated_manifests: DocObject = Field(
        default=None,
        description="Sessions of 26.11 and earlier given their manifest.abrm: the restore points saved and failed",
    )
    error: DocStr = None


class RepositoryImmutabilityApplyResult(_LenientModel):
    id: DocStr = None
    name: DocStr = None
    status: DocStr = None
    message: DocStr = None
    immutability: RepositoryImmutabilityDTO | DocObject = None
    actual_retention_days: list[int] | None = None
    restore_point_count: DocInt = None
    updated_restore_points: DocInt = None
    failed_restore_points: DocInt = None
    failures: list[ImmutabilityFailureDTO] | DocArray = None


class InventoryScanResult(_LenientModel):
    id: DocStr = None
    name: DocStr = None
    status: DocStr = None
    last_scan_at: DocStr = None
    discovery: InventoryDiscoveryDTO | DocObject = None


class InventoryTestResult(_LenientModel):
    id: DocStr = None
    name: DocStr = None
    type: DocStr = None
    status: DocStr = None
    code: DocStr = None
    message: DocStr = None
    cluster: DocStr = None
    management_server: DocStr = Field(default=None, description="The vCenter that manages a refused ESXi host")
    vcenter_inventory: DocStr = Field(default=None, description="The inventory that vCenter is registered as here, if it is")
    error: DocStr = None
    warnings: DocStrArray = None


class BackupDeleteResult(_LenientModel):
    id: DocStr = None
    session_id: DocStr = None
    state: DocStr = None
    deleted: DocBool = None
    restore_point_count: DocInt = None
    artifacts_removed: DocBool = None
    recycle_bin: DocObject = Field(default=None, description="When the recycle bin keeps deleted backups: restore_points moved there, keep_days, and purge_after, when the server deletes them for good; their data stays in the repository until then")
    message: DocStr = None


class BackupUndeleteResult(_LenientModel):
    id: DocStr = None
    undeleted_restore_points: DocInt = Field(default=None, description="The restore points brought back from the recycle bin")
    message: DocStr = None
    backup: BackupChainDTO | DocObject = None


class RecycleBinSettingsDTO(_LenientModel):
    keep_days: DocInt = Field(default=None, description="Days a deleted backup chain stays in the recycle bin before the server deletes its data for good; 0 deletes at once, as before the recycle bin")
    updated_at: DocStrOrNull = None
    updated_by: DocStrOrNull = None


class RecycleBinSettingsRequest(_LenientModel):
    keep_days: RawInt | None = Field(default=None, description="A whole number from 0 to 365; 0 turns the recycle bin off. Chains already in it keep their purge date")


class HistoryLimitsDTO(_LenientModel):
    session_days: DocInt = Field(default=None, description="Days a finished session is kept after it ended; 0 turns this limit off")
    session_count: DocInt = Field(default=None, description="The most sessions kept, newest first; 0 turns this limit off")
    audit_days: DocInt = Field(default=None, description="Days an audit record is kept; 0 turns this limit off")
    audit_count: DocInt = Field(default=None, description="The most audit records kept, newest first; 0 turns this limit off")


class HistoryCollectionDTO(_LenientModel):
    records: DocInt = Field(default=None, description="Records kept now")
    oldest_at: DocStrOrNull = Field(default=None, description="When the oldest record kept was made")
    last_sweep_at: DocStrOrNull = Field(default=None, description="When the last history clean-up ran")
    last_removed: DocIntOrNull = Field(default=None, description="How many records the last clean-up removed")
    last_cutoff: DocStrOrNull = Field(default=None, description="Audit only: the last clean-up removed records older than this")


class HistoryCollectionsDTO(_LenientModel):
    sessions: HistoryCollectionDTO | None = None
    audit: HistoryCollectionDTO | None = None
    login_sessions: HistoryCollectionDTO | None = None


class HistoryRemovalDTO(_LenientModel):
    sessions: DocInt = None
    audit: DocInt = None
    login_sessions: DocInt = None


class HistorySettingsDTO(HistoryLimitsDTO):
    defaults: HistoryLimitsDTO | None = Field(default=None, description="The limits in force while none is set")
    is_default: DocBool = Field(default=None, description="True while no limit was ever set, so the defaults apply")
    updated_at: DocStrOrNull = None
    updated_by: DocStrOrNull = None
    sweep_interval_seconds: DocInt = Field(default=None, description="How often the clean-up runs (BACKUPSERVER_HISTORY_PURGE_SECONDS)")
    last_sweep_at: DocStrOrNull = None
    collections: HistoryCollectionsDTO | None = None
    dry_run: DocBool = Field(default=None, description="PUT only: true when nothing was saved")
    to_remove: HistoryRemovalDTO | None = Field(
        default=None, description="PUT only: the records the given limits remove now; without dry_run the clean-up removes them at once"
    )


class HistorySettingsRequest(_LenientModel):
    session_days: RawInt | None = Field(default=None, description="0, or 7 to 3650")
    session_count: RawInt | None = Field(default=None, description="0, or 1000 to 100000; session_days and session_count cannot both be 0")
    audit_days: RawInt | None = Field(default=None, description="0, or 30 to 3650")
    audit_count: RawInt | None = Field(default=None, description="0, or 10000 to 10000000; both audit limits 0 keeps the audit log for good")
    use_defaults: Annotated[Any, Field(json_schema_extra={"type": "boolean"})] = Field(
        default=None, description="true goes back to the defaults; not with the other fields"
    )


class BackupVerifyResult(_LenientModel):
    id: DocStr = None
    session_id: DocStr = None
    state: DocStr = None
    result: DocStr = None
    checked_restore_points: DocInt = None
    checked_artifacts: DocInt = None
    warnings: DocArray = None
    errors: DocArray = None
    quick: bool | None = Field(default=None, description="true for a quick check, which read no data")
    data_not_compared: list[Any] | None = Field(
        default=None,
        description="Quick check: the disks (point_id, disk_key) whose data was not compared, with the reason in message",
    )



class SystemLogsDTO(_LenientModel):
    entries: list[SystemLogEntryDTO] | DocArray = None
    total: DocInt = None
    limit: DocInt = None
    level: DocStrOrNull = Field(
        default=None,
        description="The minimum level the entries were filtered to, or null when none was asked for.",
    )
    has_more: DocBool = None
    files: DocStrArray = None
    searched: DocStrArray = None
    warnings: DocStrArray = None


class CatalogSnapshotRequest(_LenientModel):
    password: LaxStr | None = None
    repo: LaxStr | None = Field(default=None, description=f"{CONFIG_BACKUP_TARGET} by name")
    repo_id: LaxStr | None = Field(default=None, description=f"{CONFIG_BACKUP_TARGET} by ID")


class CatalogRestoreRequest(_LenientModel):
    password: LaxStr | None = None
    archive_base64: LaxStr | None = None
    repo: LaxStr | None = Field(default=None, description=f"{CONFIG_BACKUP_SOURCE} by name, instead of archive_base64")
    repo_id: LaxStr | None = Field(default=None, description=f"{CONFIG_BACKUP_SOURCE} by ID, instead of archive_base64")
    which: LaxStr | None = Field(default=None, description=f"With repo or repo_id: {CONFIG_BACKUP_WHICH}")
    from_server: LaxStr | None = Field(default=None, description=f"With repo or repo_id: {CONFIG_BACKUP_SERVER}")


class CatalogSnapshotResult(_LenientModel):
    manifest: CatalogManifestDTO | DocObject = None
    archive_base64: DocStr = Field(default=None, description="Without a repository: the encrypted archive")
    config_backup: DocObject = Field(default=None, description="With a repository: the name of the configuration backup, where it went, its size, earlier_kept, how many earlier ones of this server stay there, removed, the ones that fell out of the newest 14, and held, the ones of these that Object Lock still holds")


class CatalogRestoreResult(_LenientModel):
    manifest: CatalogManifestDTO | DocObject = None
    restored: DocObject = None
    replaced_users: DocStrArray = None
    sessions_kept: DocStrArray = Field(default=None, description="Sessions the archive holds as queued, running or stopping that this server has: left as the server has them")
    sessions_ended: DocStrArray = Field(default=None, description="Sessions the archive holds as queued, running or stopping that this server does not have: recorded as ended (failed, canceled, stopped, or completed for the config-backup session that wrote the archive)")
    configuration: DocObject = None
    config_backup: DocObject = Field(default=None, description="With a repository: the configuration backup that was imported, its name, time, server and counts")


class ConfigBackupListResult(_LenientModel):
    repository_id: DocStr = None
    repository_name: DocStr = None
    servers: DocObjectArray = Field(default=None, description="The servers whose configuration backups the repository holds, this one first: server_id, server_name, this_server, count and newest_at")
    copies: DocArray = Field(default=None, description="The configuration backups: name, location, time, server_id, server_name, this_server, job_id, job_name, product version, counts and size; or the error that kept one from being read. First those an import takes when no server is named, newest first, whose copy is current for the newest and previous for the one before it; then those of the other servers")
    missing: DocStrArray = Field(default=None, description="current or previous when an import that names no server finds none")


class InventoryBackupDTO(_LenientModel):
    repository_id: DocStr = None
    repository_name: DocStr = None
    name: DocStr = Field(default=None, description="abr-inventory-<inventory ID>-<UTC time>-job-<job ID>, the object's name in the repository's folder .abr-inventory without .abrm")
    location: DocStr = Field(default=None, description="Where the object is: a path in a file repository, an s3:// address in an S3 one")
    inventory_id: DocStr = None
    inventory_name: DocStrOrNull = Field(default=None, description="The inventory's name when the backup was made; without the envelope, its name in the catalog")
    catalog_inventory_name: DocStrOrNull = Field(default=None, description="The inventory's name in the catalog now, or null when the catalog does not hold it")
    inventory_in_catalog: DocBool = None
    created_at: DocStr = Field(default=None, description="When the backup was made, UTC")
    platform: DocStr = Field(default=None, description="proxmox-ve")
    platform_version: DocStrOrNull = None
    product_version: DocStrOrNull = Field(default=None, description="The version of the backup server that made it")
    server_id: DocStrOrNull = Field(default=None, description="The backup server that made it")
    this_server: DocBool = Field(default=None, description="Whether this server made it")
    cluster_name: DocStrOrNull = None
    node_names: DocStrArray = None
    parts: DocStrArray = Field(default=None, description="The parts the backup holds: cluster, and nodes/<name> for each node that answered")
    counts: DocObject = Field(default=None, description="Files, links, guest configurations and nodes")
    sizes: DocObject = Field(default=None, description="content_bytes, the files' sizes, and archive_bytes, the sealed archive's")
    partial: DocBool = Field(default=None, description="true when a node did not answer or a part was cut short")
    opens_with: DocStrArray = Field(default=None, description="password, and recovery_key when the job had a recovery key")
    error: DocStr = Field(default=None, description="Why the envelope could not be read; the other fields from the envelope are then missing")


class InventoryBackupList(_LenientModel):
    items: list[InventoryBackupDTO] | DocArray = Field(default=None, description="Newest first")
    repositories: DocObjectArray = Field(default=None, description="Each repository looked in, with status ok and the number of backups, or unavailable and why")


class InventoryBackupOpenRequest(_LenientModel):
    password: LaxStr | None = Field(default=None, description=INVENTORY_BACKUP_SECRET)
    paths: list[LaxStr] | LaxStr | None = Field(default=None, description="The members to take, each with everything under it, as files names them; omitted: all")


class InventoryBackupDiffRequest(_LenientModel):
    password: LaxStr | None = Field(default=None, description=INVENTORY_BACKUP_SECRET)
    other: LaxStr | None = Field(default=None, description="The backup to compare with, by name; omitted: the newest backup of the same inventory before this one in the same repository")
    other_repository_id: LaxStr | None = Field(default=None, description="The repository of other, by ID; omitted: the same repository")
    other_password: LaxStr | None = Field(default=None, description="The secret of other, when it was made with another; omitted: password")
    content: LaxBool | None = Field(default=None, description="false leaves out the changed lines of text files")
    paths: list[LaxStr] | LaxStr | None = Field(default=None, description="The members to compare, each with everything under it, as files names them, also those that change on every run with their lines; omitted: all")


class InventoryBackupVerifyResult(_LenientModel):
    repository_id: DocStr = None
    repository_name: DocStr = None
    name: DocStr = None
    created_at: DocStr = None
    result: DocStr = Field(default=None, description="ok; problems when the platform's own check found something wrong in an archive that is whole, such as a database copy that does not open; damaged when the archive is not what its manifest says")
    problems: DocStrArray = None
    opened_with: DocStr = Field(default=None, description="password or recovery_key when given, job_password when a password of this server's jobs opened it")
    files: DocInt = None
    links: DocInt = None
    bytes: DocInt = None
    partial: DocBool = None
    warnings: DocStrArray = Field(default=None, description="What the run that made the backup warned about")


class InventoryBackupFilesResult(InventoryBackupVerifyResult):
    manifest: DocObject = Field(default=None, description="What the manifest records beside the members: the cluster, the node outcomes, versions and the files a node skipped")
    items: DocObjectArray = Field(default=None, description="path, type (file or link), size, sha256 or link, mode, uid, gid, mtime, how (restore or reference) and secret, true for a member that holds secrets")


class InventoryBackupDiffResult(_LenientModel):
    from_: DocObject = Field(default=None, alias="from", description="The older backup")
    to: DocObject = Field(default=None, description="The newer backup")
    added: DocObjectArray = Field(default=None, description="Members only the newer holds")
    removed: DocObjectArray = Field(default=None, description="Members only the older holds")
    changed: DocObjectArray = Field(default=None, description="Members in both that differ: what (type, content, link, mode, owner) and, unless secret, sizes, link targets and the changed lines of a text file (diff) and why they are cut or left out (diff_note). each_run is true for a member that changes on every run, such as a node's report; its lines are left out unless paths names it")
    unchanged: DocInt = None


class InventoryBackupGuideRequest(_LenientModel):
    password: LaxStr | None = Field(default=None, description=INVENTORY_BACKUP_SECRET)
    failure: LaxStr | None = Field(default=None, description="The failure the guide is for: node, a lost node while the cluster runs; cluster, a lost cluster or single node; file, a file changed or deleted by mistake; database, a damaged cluster database on one node")
    node: LaxStr | None = Field(default=None, description="The node a node or database guide is about; may be left out for a single node")
    path: LaxStr | None = Field(default=None, description="For a file guide: the member, as files names it, or a folder of members; omitted: how to find it")


class InventoryBackupGuideResult(_LenientModel):
    repository_id: DocStr = None
    repository_name: DocStr = None
    name: DocStr = None
    created_at: DocStr = None
    opened_with: DocStr = Field(default=None, description="password or recovery_key when given, job_password when a password of this server's jobs opened it")
    failures: DocObjectArray = Field(default=None, description="The failures the platform writes guides for: id, title, needs and optional (node, path)")
    failure: DocStr = None
    title: DocStr = None
    summary: DocStrArray = None
    facts: DocObjectArray = Field(default=None, description="Groups of facts from the backup, such as one for the cluster and one for each node: title and facts, each a label and a value")
    warnings: DocStrArray = None
    steps: DocObjectArray = Field(default=None, description="The numbered steps: title, where it runs, text paragraphs, commands (each a whole shell command; lines starting with # are notes) and the members it uses")
    data: DocObject = Field(default=None, description="What the guide was written from: the cluster, its nodes with versions, cards, disks, pools, storages and guests")
    text: DocStr = Field(default=None, description="The guide as text for a terminal")


class SupportBundleResult(_LenientModel):
    manifest: CatalogManifestDTO | DocObject = None
    archive_base64: DocStr = None


class HealthDTO(_LenientModel):
    status: DocStr = None


SESSION_EXPIRES_AT = (
    "When the session ends if it stays idle; for a web session every request the user causes moves it to now plus "
    "its inactivity timeout, a background refresh (X-ABR-Refresh) does not"
)
SESSION_ABSOLUTE_EXPIRES_AT = (
    "When a web session ends whatever the activity (ABR_WEB_SESSION_LIFETIME_SECONDS after sign-in); null when "
    "there is no such limit, and always for CLI sessions"
)


class LoginResult(_LenientModel):
    token: DocStr = None
    expires_at: DocStr = Field(default=None, description=SESSION_EXPIRES_AT)
    absolute_expires_at: DocStrOrNull = Field(default=None, description=SESSION_ABSOLUTE_EXPIRES_AT)
    user: PublicUserDTO | DocObject = None
    permissions: DocStrArray = None
    recovery_codes_left: DocInt = Field(default=None, description="Present when a recovery code signed the user in: how many are left")


class TotpSetupResult(_LenientModel):
    secret: DocStr = Field(default=None, description="The secret as text, for an authenticator app that cannot scan")
    otpauth_uri: DocStr = Field(default=None, description="The otpauth:// URI the QR code holds")
    qr_code: DocStr = Field(default=None, description="The QR code as an SVG image in a data: URI")


class TotpEnableResult(_LenientModel):
    user: PublicUserDTO | DocObject = None
    recovery_codes: DocStrArray = Field(default=None, description="One-time codes for signing in without the authenticator app; never shown again")


class RecoveryCodesResult(_LenientModel):
    recovery_codes: DocStrArray = Field(default=None, description="One-time codes for signing in without the authenticator app; never shown again")


class RoleSummaryDTO(_LenientModel):
    id: DocStr = None
    name: DocStr = None
    description: DocStr = None
    built_in: DocBool = None


class WhoAmIResult(_LenientModel):
    user: PublicUserDTO | DocObject = None
    role: RoleSummaryDTO | None = None
    permissions: DocStrArray = None
    recovery_codes_left: DocInt = Field(default=None, description="With two-factor sign-in on: how many recovery codes are unused")
    expires_at: DocStr = Field(default=None, description=SESSION_EXPIRES_AT)
    absolute_expires_at: DocStrOrNull = Field(default=None, description=SESSION_ABSOLUTE_EXPIRES_AT)


class RolePermissionDTO(_LenientModel):
    function_id: DocStr = None
    allowed: DocBool = None


class RoleSourceDTO(_LenientModel):
    id: DocStr = None
    name: DocStr = None


class RoleDTO(RoleSummaryDTO):
    permissions: list[RolePermissionDTO] | DocArray = None
    allowed_functions: DocStrArray = None
    user_count: DocInt = Field(default=None, description="How many users hold the role")
    created_at: DocStr = None
    updated_at: DocStr = None
    cloned_from: RoleSourceDTO | None = Field(default=None, description="The role a custom role was cloned from")


class RoleList(_LenientModel):
    items: list[RoleDTO]


class FunctionDTO(_LenientModel):
    id: DocStr = None
    name: DocStr = None
    category: DocStr = None
    starts_session: DocBool = None
    always_allowed: DocBool = Field(default=None, description="Every role allows it, a custom one too")


class FunctionList(_LenientModel):
    items: list[FunctionDTO]


class AuditTargetDTO(_LenientModel):
    type: DocStr = None
    id: DocStr = None
    name: DocStr = None


class AuditRecordDTO(_LenientModel):
    id: DocStr = None
    timestamp: DocStr = Field(default=None, description="UTC")
    user: DocStr = None
    user_id: DocStr = None
    role: DocStr = Field(default=None, description="The role the user held at the time")
    function_id: DocStr = None
    target: AuditTargetDTO | None = None
    result: DocStr = Field(default=None, description="allowed, denied or failed")
    session_id: DocStr = Field(default=None, description="The session the command started, if any")
    auth_session_id: DocStr = Field(default=None, description="A reference to the sign-in session")
    interface: DocStr = Field(default=None, description="web, cli, api, scheduler (the server itself) or console (a command on the host)")
    command: DocStr = Field(default=None, description="The CLI command, when it came from the CLI")
    client: DocStr = None
    status: DocInt = None
    error: DocObject = None
    parameters: DocObject = Field(default=None, description="The request, with credentials masked")
    details: DocObject = None


class AuditList(_LenientModel):
    items: list[AuditRecordDTO]
    total: DocInt = None
    limit: DocInt = None
    offset: DocInt = None


class LogoutResult(_LenientModel):
    status: DocStr = None


class ExtendSessionResult(_LenientModel):
    expires_at: DocStr = Field(default=None, description=SESSION_EXPIRES_AT)
    absolute_expires_at: DocStrOrNull = Field(default=None, description=SESSION_ABSOLUTE_EXPIRES_AT)


# ------------------------------------------------------- e-mail notifications --

SECRET_KEPT = "Write-only: omitted or null keeps the stored one, an empty text clears it"


class EmailSmtpRequest(_LenientModel):
    host: SkipValidation[str] | None = Field(default=None, description="SMTP server host name (at most 253 characters) or IP address")
    port: SkipValidation[int] | None = Field(default=None, description="1-65535; usually 587 for starttls, 465 for ssl, 25 for none")
    security: SkipValidation[str] | None = Field(default=None, description="starttls (upgrade to TLS after connecting), ssl (TLS from the start) or none (no encryption)")
    verify_tls: SkipValidation[bool] | None = Field(default=None, description="Check the server certificate against the system trust store (default true)")
    auth: SkipValidation[str] | None = Field(default=None, description="password (user name and password) or none")
    username: SkipValidation[str] | None = Field(default=None, description="password: the account to sign in as")
    password: SkipValidation[str] | None = Field(default=None, description=f"password: the account's password. {SECRET_KEPT}")
    timeout_seconds: SkipValidation[int] | None = Field(default=None, description="5-300 (default 30)")


class EmailSenderRequest(_LenientModel):
    address: SkipValidation[str] | None = Field(default=None, description="The From address")
    name: SkipValidation[str] | None = Field(default=None, description="The From display name: one line, at most 100 characters")


class EmailNotificationSettingsRequest(_LenientModel):
    enabled: SkipValidation[bool] | None = Field(default=None, description="Send notifications; true requires every setting delivery needs")
    smtp: SkipValidation[EmailSmtpRequest] | None = None
    sender: SkipValidation[EmailSenderRequest] | None = None
    recipients: SkipValidation[list[str]] | None = Field(default=None, description="The whole list of recipient addresses (at most 50)")
    events: SkipValidation[dict[str, bool]] | None = Field(default=None, description="Event ID to true or false; events left out keep their setting (GET /notifications/events lists them)")
    repository_space_threshold_percent: SkipValidation[int] | None = Field(default=None, description="repository.low_space fires at this much used space, 50-99 (default 85)")


class EmailTestRequest(_LenientModel):
    settings: SkipValidation[EmailNotificationSettingsRequest] | None = Field(default=None, description="Unsaved changes to test with, over the stored settings; nothing is saved")
    to: SkipValidation[list[str]] | None = Field(default=None, description="Send to these addresses instead of the configured recipients; a list, even of one address")


class NotificationEventDTO(_LenientModel):
    id: DocStr = None
    name: DocStr = None
    description: DocStr = None
    default: DocBool = None
    enabled: DocBool = None


class EmailDeliveryDTO(_LenientModel):
    id: DocStr = None
    event: DocStr = Field(default=None, description="The event ID, or test")
    subject: DocStr = None
    severity: DocStr = None
    recipients: DocStrArray = None
    queued_at: DocStr = None
    sent_at: DocStrOrNull = None
    status: DocStr = Field(default=None, description="queued, retrying, sent, failed or cancelled")
    attempts: DocInt = None
    next_attempt_at: DocStrOrNull = None
    refused: DocStrArray = Field(default=None, description="Recipients the server refused while taking the message for the others")
    error: DocObject = Field(default=None, description="code, message, stage (connect, tls, auth, send, queue) and retryable")


class EmailNotificationSettingsDTO(_LenientModel):
    enabled: DocBool = None
    smtp: DocObject = Field(default=None, description="As in the request, with password_set in place of the password")
    sender: DocObject = None
    recipients: DocStrArray = None
    repository_space_threshold_percent: DocInt = None
    updated_at: DocStrOrNull = None
    updated_by: DocStrOrNull = None
    events: list[NotificationEventDTO] | DocObjectArray = None
    deliveries: list[EmailDeliveryDTO] | DocObjectArray = Field(default=None, description="The latest deliveries, newest first")


class NotificationEventList(_LenientModel):
    items: list[NotificationEventDTO] | DocObjectArray = None


class EmailDeliveryList(_LenientModel):
    items: list[EmailDeliveryDTO] | DocObjectArray = None


class EmailTestResult(_LenientModel):
    status: DocStr = None
    recipients: DocStrArray = None
    refused: DocStrArray = None
    duration_ms: DocInt = None


# ------------------------------------------------ messaging notifications --

class MessagingSettingsRequest(_LenientModel):
    enabled: SkipValidation[bool] | None = Field(default=None, description="Send notifications; true requires every setting the platform needs and Apprise on the backup server, and is refused when Apprise cannot read them")
    bot_token: SkipValidation[str] | None = Field(default=None, description=f"Telegram: the bot's token from @BotFather, 123456789:AAE.... {SECRET_KEPT}")
    chat_ids: SkipValidation[list[str]] | None = Field(default=None, description="Telegram: the whole list of chats to post to (at most 10): a number such as -1001234567890, or a public channel's @name; a forum topic after a colon. The bot must be a member")
    webhook_url: SkipValidation[str] | None = Field(default=None, description=f"Slack: an incoming webhook URL, https://hooks.slack.com/services/.... Discord: a channel's webhook URL, https://discord.com/api/webhooks/.... ntfy: the topic's URL, https://ntfy.sh/<topic> or https://<your server>/<topic>. {SECRET_KEPT}")
    access_token: SkipValidation[str] | None = Field(default=None, description=f"ntfy only: an access token (tk_...) for a server with access control. {SECRET_KEPT}")
    events: SkipValidation[dict[str, bool]] | None = Field(default=None, description="Event ID to true or false; events left out keep their setting. Chosen apart from the events that send e-mail")


class MessagingTestRequest(_LenientModel):
    settings: SkipValidation[MessagingSettingsRequest] | None = Field(default=None, description="Unsaved changes to test with, over the stored settings; nothing is saved")


class AppriseDTO(_LenientModel):
    available: DocBool = Field(default=None, description="false: Apprise (/usr/bin/apprise, the apprise package) is not installed, so nothing can be sent")
    version: DocStrOrNull = Field(default=None, description="Its version, such as 1.9.3")


class ChatDeliveryDTO(_LenientModel):
    id: DocStr = None
    event: DocStr = Field(default=None, description="The event ID, or test")
    subject: DocStr = None
    severity: DocStr = None
    recipients: DocStrArray = Field(default=None, description="Telegram: the chats it goes to")
    delivered_to: DocStrArray = Field(default=None, description="The chats (Telegram) or webhook that got it; a retry goes to the others only")
    queued_at: DocStr = None
    sent_at: DocStrOrNull = None
    status: DocStr = Field(default=None, description="queued, retrying, sent, failed or cancelled")
    attempts: DocInt = None
    next_attempt_at: DocStrOrNull = None
    error: DocObject = Field(default=None, description="code, message, stage (start, connect, tls, send, queue) and retryable")


class MessagingPlatformDTO(_LenientModel):
    id: DocStr = Field(default=None, description="telegram, slack, discord or ntfy")
    name: DocStr = None
    added: DocBool = Field(default=None, description="true once its settings were saved, until it is removed")
    enabled: DocBool = None
    bot_token_set: DocBool = Field(default=None, description="Telegram only")
    bot_id: DocStrOrNull = Field(default=None, description="Telegram only: the number before the colon of the bot token, which names the bot")
    chat_ids: DocStrArray = Field(default=None, description="Telegram only")
    webhook_url_set: DocBool = Field(default=None, description="Slack, Discord and ntfy (its topic URL)")
    webhook_host: DocStrOrNull = Field(default=None, description="Slack, Discord and ntfy: the host of the stored URL")
    access_token_set: DocBool = Field(default=None, description="ntfy only")
    updated_at: DocStrOrNull = None
    updated_by: DocStrOrNull = None
    apprise: AppriseDTO | DocObject = None
    events: list[NotificationEventDTO] | DocObjectArray = None
    deliveries: list[ChatDeliveryDTO] | DocObjectArray = Field(default=None, description="The latest deliveries, newest first")


class MessagingList(_LenientModel):
    apprise: AppriseDTO | DocObject = None
    items: list[MessagingPlatformDTO] | DocObjectArray = None


class ChatDeliveryList(_LenientModel):
    items: list[ChatDeliveryDTO] | DocObjectArray = None


class ChatTestResult(_LenientModel):
    status: DocStr = None
    delivered_to: DocStrArray = None
    duration_ms: DocInt = None


class VsphereTransportAvailabilityDTO(_LenientModel):
    available: DocBool = None
    problem: DocStrOrNull = Field(default=None, description="Why this server cannot use the transport now, or null")


class VsphereHypervisorSettingsDTO(_LenientModel):
    id: DocStr = None
    name: DocStr = None
    api: DocStr = Field(default=None, description="vddk, soap, or inherit")
    vddk_library: DocStrOrNull = Field(default=None, description="The hypervisor's own VDDK library file, or null")
    vddk_library_problem: DocStrOrNull = Field(default=None, description="Why its own VDDK library cannot be used now, or null")
    has_own_settings: DocBool = Field(default=None, description="true when apply_to_existing_hypervisors would hand it back to the server-wide values")


class VsphereSettingsDTO(_LenientModel):
    api: DocStr = Field(default=None, description="The server-wide API, vddk or soap, for every vSphere hypervisor without its own")
    vddk_library: DocStrOrNull = Field(default=None, description="The server-wide VDDK library file, or null when it follows the VDDK directory")
    effective_vddk_library: DocStr = Field(default=None, description="The VDDK library file inventories without their own use")
    vddk_library_source: DocStr = Field(default=None, description="global, or vddk_directory when the library follows the VDDK directory")
    vddk_library_file: DocStrOrNull = Field(default=None, description="The file effective_vddk_library resolves to, e.g. libvixDiskLib.so.9.1.0.0; null when there is none")
    vddk_directory: DocStr = Field(default=None, description="The VDDK directory: ABR_VMDK_TOOL_VDDK_DIR, or the vddk folder next to abr-vmdk-tool")
    vddk_directory_source: DocStr = Field(default=None, description="environment (ABR_VMDK_TOOL_VDDK_DIR) or default")
    default_vddk_library: DocStr = Field(default=None, description="<vddk_directory>/lib64/libvixDiskLib.so, which the library resets to")
    default_vddk_library_file: DocStrOrNull = Field(default=None, description="The file default_vddk_library resolves to, or null when it is missing")
    library_file_supported: DocBool = Field(default=None, description="false when this server's abr-vmdk-tool is too old to take a VDDK library file")
    apis: SkipValidation[dict[str, VsphereTransportAvailabilityDTO]] | None = Field(default=None, description="vddk and soap: whether this server can use each now")
    hypervisors: SkipValidation[list[VsphereHypervisorSettingsDTO]] | None = Field(default=None, description="Every vSphere hypervisor (inventory) with its own values")
    detected_vddk_libraries: DocObjectArray = Field(default=None, description="The VDDK library files found on this server that it can use, {path, kind, file} each; kind is librevddk (the LibreVDDK library next to abr-vmdk-tool, which the value librevddk selects), vmware_vddk (a VMware VDDK bundle in the VDDK directory) or system (a library folder of the system)")
    updated_at: DocStrOrNull = None
    updated_by: DocStrOrNull = None
    updated_hypervisors: DocObjectArray = Field(default=None, description="PUT only: the hypervisors apply_to_existing_hypervisors handed back, {id, name} each")


class VsphereSettingsRequest(_LenientModel):
    api: LaxStr | None = Field(default=None, description="vddk or soap; omitted keeps it")
    vddk_library: LaxStr | None = Field(default=None, description="The full path of a VDDK library file on the backup server, which must export VixDiskLib_InitEx, or librevddk for the LibreVDDK library of the server. null, empty or default resets it to LibreVDDK (to the VDDK directory while LibreVDDK is not installed), and the VDDK directory's own lib64/libvixDiskLib.so follows that directory; omitted keeps it")
    apply_to_existing_hypervisors: LaxBool | None = Field(default=None, description="true removes the API and VDDK library of every vSphere hypervisor that has its own, so they all use these values from now on")
