# Read commands of the abr CLI

Every command here only reads. Each needs a read function of the signed-in user's role; `abr <command> --help` names
it on its last line. Give `--output json` and pick fields with `jq`. Times are UTC, sizes are bytes.

## Signed-in user

`abr --output json auth whoami`

- `user`: `name`, `fullName`, `role`, `enabled`, `totpEnabled`.
- `role`: `id`, `name`, `description`.
- `permissions`: the function IDs the role allows, such as `job.view` or `job.start`.
- `expires_at`: when the sign-in ends unless another command comes first.

## Server

`abr --output json system version`

- `product`, `version` (such as 26.11).

`abr --output json system health`

- `status`: ok, or degraded; the command exits 4 when it is not ok and still prints the answer.
- `components`: `api`, `database`, `scheduler`, `task_pool`, `clock`, `inventories`, `repositories`, each ok or what
  is wrong.
- `counts`: how many `inventories`, `jobs`, `repositories`, `restore_points` and `sessions` the server holds.

`abr --output json system clock show`

- `server_time`, `timezone`, `utc_offset`.
- `blocked`: true while a forward jump of the clock blocks retention; the command then exits 4. `jump_seconds`,
  `detected_at`, `confirmed_at` and `confirmed_by` describe the last jump and who confirmed the time.

`abr --output json settings history show`

- How long finished sessions (`session_days`, `session_count`) and audit records (`audit_days`, `audit_count`) are
  kept; 0 is no limit. A session older than that is gone, and `session info` answers 3 (`session_not_found`).

`abr --output json settings recycle-bin show`

- `keep_days`: how long a deleted backup chain stays in the recycle bin; 0 means deleted backups go at once.

`abr --output json settings vsphere show`

- The vSphere API (vddk or soap) and VDDK library the server uses, and each vSphere inventory's own.

`abr --output json notification show`

- The e-mail notification settings, the events that send mail and the last delivery; secrets appear only as set or
  not set. Needs `notification.view` (Administrator, Auditor).

## Jobs

`abr --output json job list`

`items[]`, one per job:

- `name`, `id`, `job_type` (backup, backup-copy, replication, config-backup, inventory-backup), `description`.
- `enabled`, `status` (active, disabled), `schedule_state` (enabled, manual, disabled).
- `schedule_summary` describes the regular schedule only, such as "Daily at 22:00 (Europe/Berlin)", or "Manual only"
  when there is none. A job may still have full backup and verify schedules of its own (`active_full_schedule`,
  `synthetic_full_schedule`, `verify_schedule`), so a "Manual only" job can run by itself. `next_run_at` is the
  earliest next start of all of them; `next_incremental_run_at`, `active_full_next_run_at`,
  `synthetic_full_next_run_at` and `verify_next_run_at` give each one.
- `last_result`: how the last run went over all its VMs: "Success", "Warning (1 of 3 VMs with warnings)",
  "Failed (2 of 3 VMs failed)", "Stopped ...", or "Running"; null for a job that has not run.
- `last_run_at`, and `last_run`: `id` (the run ID for `session list --run`), `trigger` (manual, schedule, ...),
  `result`, `started_at`, `finished_at`, the counts `succeeded`, `warning`, `failed`, `stopped`, `running`, and
  `vms[]` with `vm_name`, `result`, `message` and `session_ids`.
- `inventory` and `repository`: `id` and `name`. `vm_names`, `vm_ids`, `vm_count`.
- `retention_days`, `retention_min_fulls`, `gfs` (`weekly`, `monthly`, `yearly`), `encryption.enabled`,
  `compression_level`, `retry` (`count`, `interval_minutes`).
- `active_session_count`, `active_sessions`: what the job runs now.
- By type: `backup_copy` (sources, mode, copy window), `replication` (source job, target, replica), `config_backup`
  and `inventory_backup` (repositories and the last outcome per repository); null for other types.

`abr --output json job info --name <job>` gives the same fields for one job.

## Sessions

`abr --output json session list [--job <job>] [--run <run id>] [--since <ISO time>] [--limit <n>] [--offset <n>]`

Newest first. `total` is how many sessions match; `items[]`, one per session:

- `id`, `type` (backup, backup-copy, replication, config-backup, inventory-backup, restore, verify, delete,
  file_browse, guest_inspection, repository-rebuild), `state` (queued, running, stopping, completed, failed, stopped,
  canceled).
- `vm_name`, `vm_id`, `source_vm_name` (for a restore, the VM the point was taken of).
- `job`: `id` and `name`, with `deleted: true` once the job is gone; null for work without a job, such as a restore.
- `repository`: `id`, `name` and `exists`.
- `started_at`, `finished_at`, `progress` (percent), `message` (what it does now, or how it ended).
- `errors[]` (`message`): why it failed; empty unless the state is failed. `failure_kind`: runtime, validation or
  refused.
- `warnings[]`: `code`, `message`, `vm_name`.
- `triggered_by` (manual, schedule, retry, ...), `run_id`, `resolved_backup_type` (ActiveFull, Incremental,
  SyntheticFull), `restore_point_id` (the point it made or restored), `processed_bytes`, `transferred_bytes`.

`abr --output json session info --id <session>` gives the same fields for one session, with `consistency` and
`consistency_reason` (how consistent the backup is: quiesced, application, filesystem or crash, and why not more).

`abr --output json session log --id <session>`

- `logs[]`: `timestamp`, `level` (info, warn, error), `component`, `message`. Select the lines that are not info to
  find the cause, then read the lines around them.

## Backups and restore points

`abr --output json backup list [--repo <repository>]`

`items[]`, one per backup chain:

- `id` (such as `backup::<job id>::<VM id>::<repository id>`), `name` ("job / VM / repository").
- `vm`, `job`, `inventory`: `id` and `name`; `repository`: `id`, `name`, `type`.
- `status` (available, corrupt, ...), `corrupt`, `restore_point_count`, `last_restore_point_at`,
  `latest_execution_type`, `gfs_protected`, `pending_deletion`, `recycle_bin`.

`abr --output json backup info --id <chain>` adds every restore point of the chain: `id`, `taken_at`, `created_at`,
`execution_type`, `status`, `size_bytes`, `logical_size_bytes`, `compression_ratio`, `encryption_enabled`,
`consistency`, `gfs_marks`, `immutability_expires_at` (until when S3 Object Lock holds it), `parent_point_id`,
`session_lock`.

`abr --output json restore list [--vm <name or id>] [--job <job>] [--inventory <inventory>] [--backup <chain id>]`

`items[]`, one per restore point:

- `id`, `vm_name`, `vm_id`, `job_name`, `job_type`, `repository_name`, `inventory_name`, `backup_id`.
- `taken_at`: when the VM was in this state; for a backup copy, the time of the point it was copied from.
  `created_at`: when the point was written; `copied_at`: when a copy was made.
- `point_type` (full, incremental), `execution_type` (ActiveFull, SyntheticFull, Incremental).
- `status` (available, corrupt, missing, chain_broken, deleting, deleted) and `available`.
- `consistency`, `size_bytes`, `gfs_marks` (`weekly`, `monthly`, `yearly`), `immutability_expires_at`.

`abr --output json restore point list --vm-id <VM id>` lists the restore points of one VM by its ID.

`abr --output json restore context --restore-point <id>` shows where a point could be restored: `restore_point`,
`source_vm` (its disks and network adapters), `targets` (hosts, datastores or storages, networks), `defaults` and
`capabilities`. It only reads; it restores nothing. `targets.other_platform_inventories` names the inventories of other
platforms, and `--target-inventory <name>` with one of them adds `conversion`: what a restore there can choose, and in
`refusals` what rules it out.

## Repositories

`abr --output json repo list`

`items[]`, one per repository:

- `name`, `id`, `type` (local, smb, s3), `location`, `default`.
- `status` (available, unavailable) and `warnings`.
- `capacity_bytes`, `used_bytes`, `free_bytes` of the storage under it.
- `backup_chain_count`, `restore_point_count`, `jobs_count`.
- `immutability`: null, or `mode` (none, governance, compliance), `retention_days`, `retention_scope`.
- `last_verify`: `status`, `message`, `checked_at`; `last_scan_at`.

`abr --output json repo info --name <repository>` gives the same fields for one, with `storage` (`available`,
`error`, `permissions`).

`abr --output json repo show-jobs --name <repository>` shows the job definitions the repository keeps.

## Inventories and VMs

`abr --output json inventory list`

`items[]`, one per inventory:

- `name`, `id`, `kind` (vsphere, hyper-v, proxmox-ve), `address`.
- `status` (available, unavailable), `status_error`, `status_checked_at`, `last_scan_at`, `last_scan_error`.
- `vm_count`, `host_count`, `cluster_count`, `jobs_count`, `active_sessions`.

`abr --output json inventory info --name <inventory>` gives the same fields for one.

`abr --output json inventory list-vms --name <inventory> [--filter <part of a name>]`

`items[]`, one per VM: `label` (the VM's name), `vm_id`, `power_state`, `host_name`, `cluster_name`, `guest_os`,
`cpu_count`, `memory_mb`, `disk_capacity_bytes`, `ip_address`, `connection_state`; `proxmox` for a Proxmox VE VM.

## Audit log

`abr --output json audit list [--user <name>] [--function <function id or area.>] [--result allowed|denied|failed] [--since <ISO time>] [--until <ISO time>] [--limit <n>] [--offset <n>]`

Newest first. `total` is how many records match; `items[]`: `timestamp`, `user`, `role`, `function_id`, `result`
(allowed, denied, failed), `interface` (cli, web, api, scheduler, console), `client`, `status`. Runs the server starts
on its own, by a schedule or after another job, are there too, as user `system` with interface `scheduler`. Interface
`console` is the command on the server's own host that confirms the clock, which the console of the AltaStor Appliance
uses. Needs `audit.view` (Administrator, Auditor).

## Users and roles

Need `user.view` and `role.view` (Administrator, Auditor).

- `abr --output json user list`: `name`, `fullName`, `role`, `enabled`, `totpEnabled`.
- `abr --output json role list`: `id`, `name`, `description`, `built_in`, `user_count`, `allowed_functions`.
- `abr --output json role functions`: every function ID with its category.

## Inventory backups

`abr --output json inventory-backup list [--inventory <inventory>]` lists the configuration backups of Proxmox VE
clusters: time, inventory, cluster, nodes, whether partial, size and repository. Needs `inventory_backup.view`
(Administrator). The other inventory-backup commands open the encrypted backups and are not for the agent.
