# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import logging
from typing import Any

from python.srv.core.disk_sizes import matches_recorded_size
from python.srv.core.mongo_db_wrapper import HYPERVISORS, TASKS
from python.srv.core.utils import utc_now
from python.srv.plugins import build_hypervisor_plugin
from python.srv.plugins.vcenter import vcenter_replica
from python.srv.plugins.vcenter.disk_transport import (
    SOAP,
    tool_environment,
)
from python.srv.services.api_errors import ApiError
from python.srv.services.engine import (
    replica_leftovers,
    replication_session,
    replication_settings,
)

logger = logging.getLogger(__name__)


def _target(settings: dict[str, Any]) -> dict[str, Any]:
    inventory = HYPERVISORS.get(settings["target_inventory_id"])
    if not isinstance(inventory, dict):
        raise replication_session.ReplicationValidationError(
            f"Target environment {settings['target_inventory_name'] or settings['target_inventory_id']} no longer exists"
        )
    return inventory


def _touch(progress_callback: replication_session.ProgressCallback) -> None:
    if progress_callback is not None:
        progress_callback({"replica_touched": True, "log_entry": False})


def disk_key(disk: dict[str, Any], position: int) -> str:
    from python.srv.plugins.vcenter.vcenter_restore import _PLACEHOLDER_DISK_UUIDS

    uuid = str(disk.get("uuid") or "").strip()
    if uuid and uuid.lower() not in _PLACEHOLDER_DISK_UUIDS:
        return f"uuid:{uuid.lower()}"
    for field in ("datastore_path", "slot"):
        value = str(disk.get(field) or "").strip()
        if value:
            return f"{field}:{value.lower()}"
    return f"index:{position}"


def disk_capacity(disk: dict[str, Any]) -> int:
    from python.srv.plugins.vcenter.vcenter_restore import _disk_capacity_gb

    recorded = int(disk.get("capacity_bytes") or 0)
    return recorded or round(_disk_capacity_gb(disk) * 1024**3)


def manifest_disks(point: dict[str, Any]) -> list[dict[str, Any]]:
    from python.srv.services.engine import restore_targets

    manifest = restore_targets._load_restore_manifest_record(point)
    disks = manifest.get("disks") if isinstance(manifest, dict) else None
    if not isinstance(disks, list) or not disks:
        raise replication_session.ReplicationError(f"The manifest of restore point {point.get('id')} lists no disks")
    return [disk for disk in disks if isinstance(disk, dict)]


def replica_disks(
    state: dict[str, Any], source_disks: list[dict[str, Any]], restored: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    by_path = {disk["path"]: disk for disk in state["disks"]}
    by_slot = {disk["slot"]: disk for disk in state["disks"]}
    entries = []
    for position, source in enumerate(source_disks, start=1):
        written = next(
            (
                item
                for item in restored
                if isinstance(item, dict)
                and (int(item.get("index") or 0) == position or (source.get("slot") and item.get("slot") == source.get("slot")))
            ),
            {},
        )
        path = str(written.get("restored_datastore_path") or written.get("path") or "")
        current = by_path.get(path) or by_slot.get(str(source.get("slot") or "")) or (
            state["disks"][position - 1] if len(state["disks"]) >= position else None
        )
        if current is None:
            raise replication_session.ReplicationError(f"Disk {position} of the replica {state['name']} cannot be found after it was written")
        entries.append(
            {
                "key": disk_key(source, position),
                "slot": current["slot"],
                "path": current["path"],
                "size_bytes": current["size_bytes"],
                "source_capacity_bytes": disk_capacity(source),
            }
        )
    return entries


def _snapshot_name(job_id: str, session_id: str) -> str:
    return f"{replication_session.replica_tag(job_id)}-{session_id[:8]}"


def _previous_session(job_id: str, session_id: str) -> dict[str, Any] | None:
    earlier = [
        task
        for task in TASKS.all_known()
        if isinstance(task, dict)
        and str(task.get("job_id") or "") == job_id
        and str(task.get("id") or "") != session_id
        and replication_session.is_replication_task(task)
    ]
    earlier.sort(key=lambda task: str(task.get("created_at") or ""))
    return earlier[-1] if earlier else None


def _changed(job_id: str, state: dict[str, Any], replica: dict[str, Any], node: Any, platform: Any, *, trust_fingerprint: bool) -> str | None:
    if state["powered_on"]:
        return f"{state['name']} is powered on; a replica in use is never updated"
    foreign = [name for name in state["snapshots"] if not replication_session.is_own_snapshot(name, job_id)]
    if foreign:
        return f"{state['name']} has snapshot(s) or checkpoint(s) {', '.join(foreign)} that this job did not take"
    expected = {disk["slot"]: int(disk.get("size_bytes") or 0) for disk in replica.get("disks") or []}
    current = {disk["slot"]: int(disk.get("size_bytes") or 0) for disk in state["disks"]}
    if set(expected) != set(current):
        return f"the disks of {state['name']} ({', '.join(sorted(current)) or 'none'}) are not the ones the last run left ({', '.join(sorted(expected)) or 'none'})"
    resized = [slot for slot, size in current.items() if expected[slot] and size != expected[slot]]
    if resized:
        return f"disk(s) {', '.join(resized)} of {state['name']} changed size since the last run"
    current_start = state.get("start_marker")
    if "start_marker" in replica and current_start is not None:
        recorded_start = replica["start_marker"]
        if recorded_start is None or int(current_start) > int(recorded_start):
            return f"{state['name']} was powered on since the last run"
    probe = getattr(platform, "powered_on_since", None)
    if probe is not None and probe(node, state, str(replica.get("last_success_at") or "")):
        return f"{state['name']} was powered on since the last run"
    if not trust_fingerprint:
        return None
    if replica.get("fingerprint") and state["fingerprint"] != replica["fingerprint"]:
        return f"the configuration or the disks of {state['name']} changed since the last run"
    return None


def _plan(
    target: dict[str, Any], replica: dict[str, Any], repository: dict[str, Any], encryption_key: str
) -> list[dict[str, Any]] | None:
    from python.srv.plugins.vcenter.vcenter_backup import VCenterBackupError

    known = {disk["key"]: disk for disk in replica.get("disks") or [] if disk.get("key")}
    source = manifest_disks(target)
    keys = [disk_key(disk, position) for position, disk in enumerate(source, start=1)]
    if sorted(keys) != sorted(known):
        return None
    plan = []
    for position, (disk, key) in enumerate(zip(source, keys, strict=True), start=1):
        mine = known[key]
        if mine.get("source_capacity_bytes") and not matches_recorded_size(disk, int(mine["source_capacity_bytes"])):
            return None
        try:
            tail = _layers_since(
                target, disk, int(disk.get("index") or position), str(replica.get("point_id") or ""), repository, encryption_key
            )
        except VCenterBackupError:
            return None
        if tail is None or any(layer.get("store_mode") != "incremental" for layer in tail):
            return None
        plan.append({"key": key, "slot": mine["slot"], "layers": tail, "source": disk, "index": int(disk.get("index") or position)})
    return plan


def layer_bytes(layers: list[dict[str, Any]], disk_index: int) -> int:
    from python.srv.plugins.vcenter.vcenter_restore import _backup_point_by_id

    total = 0
    for layer in layers:
        point = _backup_point_by_id(str(layer.get("point_id") or "")) or {}
        artifact = point.get("artifact") if isinstance(point.get("artifact"), dict) else {}
        disks = artifact.get("disks")
        for entry in disks if isinstance(disks, list) else []:
            if isinstance(entry, dict) and int(entry.get("index") or 0) == disk_index:
                total += int(entry.get("logical_bytes") or entry.get("changed_bytes") or 0)
                break
    return total


def _layers_since(
    point: dict[str, Any],
    disk: dict[str, Any],
    disk_index: int,
    replica_point_id: str,
    repository: dict[str, Any],
    encryption_key: str,
    seen: frozenset[str] = frozenset(),
) -> list[dict[str, Any]] | None:
    from python.srv.plugins.vcenter.vcenter_restore import (
        _backup_point_by_id,
        _resolve_abr_restore_layers,
    )

    layers = _resolve_abr_restore_layers(selected_point=point, selected_disk=disk, disk_index=disk_index, repository=repository)
    ids = [str(layer.get("point_id") or "") for layer in layers]
    if replica_point_id in ids:
        return layers[ids.index(replica_point_id) + 1 :]
    if not layers or ids[0] in seen:
        return None
    merged_into = _synthetic_source(ids[0], disk, disk_index, repository, encryption_key)
    if merged_into is None:
        return None
    earlier = _layers_since(merged_into, disk, disk_index, replica_point_id, repository, encryption_key, seen | {ids[0]})
    if earlier is None or not all(_available(_backup_point_by_id(str(layer.get("point_id") or ""))) for layer in earlier):
        return None
    return earlier + layers[1:]


def _synthetic_source(
    synthetic_id: str, disk: dict[str, Any], disk_index: int, repository: dict[str, Any], encryption_key: str
) -> dict[str, Any] | None:
    from python.srv.plugins.vcenter.vcenter_restore import (
        _backup_point_by_id,
        _load_manifest_for_point,
        _resolve_chain_disk_entry,
    )
    from python.srv.services.engine import encryption_keys

    synthetic = _backup_point_by_id(synthetic_id)
    if synthetic is None:
        return None
    manifest = _load_manifest_for_point(synthetic)
    merged = [str(item) for item in manifest.get("merged_restore_point_ids") or [] if item] if manifest.get("synthetic_full") else []
    source = _backup_point_by_id(merged[-1]) if merged else None
    if not _available(source):
        return None
    if str(source.get("repository_id") or "") != str(repository.get("id") or ""):
        return None
    if str(encryption_keys._resolve_restore_encryption_key(source) or "") != encryption_key:
        return None
    merged_disk = _resolve_chain_disk_entry(manifest, selected_disk=disk, disk_index=disk_index) or {}
    source_disk = _resolve_chain_disk_entry(_load_manifest_for_point(source), selected_disk=disk, disk_index=disk_index) or {}
    change_id = _change_id(merged_disk)
    if not change_id or change_id != _change_id(source_disk):
        return None
    return source


def _change_id(disk: dict[str, Any]) -> str:
    return str(disk.get("change_id") or disk.get("next_change_id") or "").strip()


def _available(point: dict[str, Any] | None) -> bool:
    return isinstance(point, dict) and str(point.get("status") or "available").lower() in replication_settings.AVAILABLE_STATUSES


def _repository_and_key(point: dict[str, Any]) -> tuple[dict[str, Any], str]:
    from python.srv.core.credential_encryption import is_encrypted
    from python.srv.core.mongo_db_wrapper import REPOSITORIES
    from python.srv.services.engine import encryption_keys, point_storage

    repository = REPOSITORIES.get(str(point.get("repository_id") or ""))
    if not isinstance(repository, dict):
        raise replication_session.ReplicationValidationError(f"The repository of restore point {point.get('id')} is no longer registered")
    try:
        point_storage._ensure_share_mounted(repository)
    except ApiError as exc:
        raise replication_session.ReplicationError(exc.message) from exc
    key = str(encryption_keys._resolve_restore_encryption_key(point) or "")
    if encryption_keys._point_is_encrypted(point) and (not key or is_encrypted(key)):
        raise replication_session.ReplicationValidationError(
            f"Restore point {point.get('id')} is encrypted and its key cannot be read, so it cannot be replicated"
        )
    return repository, key


def _update_mode_one(
    task: dict[str, Any],
    job_id: str,
    state: dict[str, Any],
    plan: list[dict[str, Any]],
    repository: dict[str, Any],
    encryption_key: str,
    node: Any,
    platform: Any,
    progress_callback: replication_session.ProgressCallback,
) -> dict[str, Any]:
    from python.srv.core.subprocess_util import ProcessCancelled
    from python.srv.core.task_executor import TaskStopRequested, cancel_requested
    from python.srv.plugins.vcenter.vcenter_backup import _disk_tool_progress_reporter

    session_id = str(task["id"])
    name = _snapshot_name(job_id, session_id)
    _touch(progress_callback)
    replication_session.report_progress(progress_callback, 10, f"Taking snapshot {name} of {state['name']} before the update", stage="snapshot")
    snapped = platform.create_snapshot(node, state, name, replication_session.wait_seconds())
    current = {disk["slot"]: disk for disk in snapped["disks"]}
    written = 0
    try:
        for index, item in enumerate(plan, start=1):
            if not item["layers"]:
                continue
            disk = current[item["slot"]]
            base = 15 + int((index - 1) * 70 / len(plan))
            span = max(1, int(70 / len(plan)))
            replication_session.report_progress(
                progress_callback,
                base,
                f"Updating disk {index}/{len(plan)} ({item['slot']}) of {state['name']} with "
                f"{len(item['layers'])} incremental(s): {', '.join(str(layer.get('point_id')) for layer in item['layers'])}",
                stage="transfer",
            )
            report = _disk_tool_progress_reporter(
                progress_callback,
                base_progress=base,
                progress_span=span,
                message_prefix=f"Updating disk {index}/{len(plan)}",
                worker_mode=replication_session.WORKER_MODE,
            )
            outcome = platform.write_increments(
                node,
                snapped,
                disk,
                item["layers"],
                repository,
                encryption_key,
                report=report,
                should_cancel=lambda: cancel_requested(session_id),
                timeout_seconds=None,
                **(
                    {"tool_env": tool_environment(task.get("parameters")), "progress_callback": progress_callback}
                    if platform is vcenter_replica
                    else {}
                ),
            )
            written += int(outcome.get("written_bytes") or 0) or layer_bytes(item["layers"], int(item.get("index") or index))
            if cancel_requested(session_id):
                raise TaskStopRequested("Session stop requested")
    except BaseException as exc:
        stopped = isinstance(exc, (TaskStopRequested, ProcessCancelled))
        replication_session.report_quietly(
            progress_callback,
            90,
            f"{'Stopped' if stopped else 'The update failed'}: reverting {state['name']} to snapshot {name}, so the "
            "replica stays at the restore point it was at",
            stage="revert",
        )
        try:
            platform.revert_snapshot(node, snapped, name, replication_session.wait_seconds())
        except Exception as revert_error:
            logger.exception("Reverting %s to %s failed", state["name"], name)
            raise replication_session.ReplicationError(
                f"{exc}; reverting {state['name']} to snapshot {name} failed too ({revert_error}). The next run reverts it "
                "before anything else"
            ) from exc
        if isinstance(exc, ProcessCancelled):
            raise TaskStopRequested("Session stop requested") from exc
        raise
    replication_session.report_progress(progress_callback, 92, f"Removing snapshot {name}: {state['name']} keeps the update", stage="consolidate")
    platform.remove_snapshot(node, snapped, name, replication_session.wait_seconds())
    applied = [str(layer.get("point_id")) for item in plan for layer in item["layers"]]
    return {"written_bytes": written, "applied": list(dict.fromkeys(applied))}


STAGING_NAME_LIMIT = 80


def staging_name(settings: dict[str, Any], session_id: str) -> str:
    suffix = f"-staging-{session_id[:8]}"
    return f"{settings['replica_name'][: STAGING_NAME_LIMIT - len(suffix)]}{suffix}"


def _next_suffix(job_id: str, state: dict[str, Any]) -> str:
    current_a = any(f"-{replication_session.replica_tag(job_id)}-a" in disk["path"] for disk in state["disks"])
    return "b" if current_a else "a"


def _swap_changes(
    replica: dict[str, Any], state: dict[str, Any], staging: dict[str, Any], new_disks: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    known = {disk["key"]: disk for disk in replica.get("disks") or [] if disk.get("key")}
    current = {disk["slot"]: disk["path"] for disk in state["disks"]}
    changes = []
    for disk in new_disks:
        old = known.get(disk["key"])
        slot = old["slot"] if old else disk["slot"]
        changes.append(
            {
                "key": disk["key"],
                "slot": slot,
                "staging_slot": disk["slot"],
                "old_path": current.get(slot, old["path"] if old else ""),
                "new_path": disk["path"],
                "source_capacity_bytes": disk["source_capacity_bytes"],
            }
        )
    new_keys = {disk["key"] for disk in new_disks}
    for key, old in known.items():
        if key not in new_keys:
            changes.append(
                {
                    "key": key,
                    "slot": old["slot"],
                    "staging_slot": "",
                    "old_path": current.get(old["slot"], old["path"]),
                    "new_path": "",
                    "source_capacity_bytes": 0,
                }
            )
    return changes


def _record_swap_plan(progress_callback: replication_session.ProgressCallback, plan: dict[str, Any] | None) -> None:
    from python.srv.core.task_executor import TaskStopRequested

    if progress_callback is None:
        return
    try:
        progress_callback({"swap_plan": plan or {}, "log_entry": False})
    except TaskStopRequested:
        if plan:
            raise


def _update_mode_two(
    task: dict[str, Any],
    job: dict[str, Any],
    settings: dict[str, Any],
    state: dict[str, Any],
    target: dict[str, Any],
    node: Any,
    platform: Any,
    progress_callback: replication_session.ProgressCallback,
) -> dict[str, Any]:
    from python.srv.core.task_executor import TaskStopRequested
    from python.srv.services.engine import restore_start

    job_id = str(job["id"])
    session_id = str(task["id"])
    replica = replication_settings.replica_of(job)
    name = staging_name(settings, session_id)
    if any(replication_session.disk_folder(disk["path"]).lower().endswith(name.lower()) for disk in state["disks"]):
        raise replication_session.ReplicationError(
            f"The temporary VM name {name} is the folder the disks of {state['name']} live in; the disks are not rebuilt"
        )
    host, datastore = platform.rebuild_location(state, settings)
    staging_settings = dict(settings, replica_name=name, target_host=host, target_datastore=datastore)
    _touch(progress_callback)
    replication_session.report_progress(
        progress_callback,
        6,
        f"Restore point {target['id']} cannot be applied to {state['name']} as incrementals (a new full backup, "
        f"changed disks, or restore points between it and the replica that are no longer kept): rebuilding its {len(state['disks'])} disk(s) next to the current ones through a temporary "
        f"VM {name} on {host}/{datastore}, where the replica is now; the current disks stay as they are until the new "
        "ones are complete",
        stage="rebuild",
    )
    try:
        planned, _point, _summary = restore_start.plan_restore_session(replication_settings.restore_payload(staging_settings, str(target["id"])))
    except ApiError as exc:
        raise replication_session.ReplicationError(f"The replica's disks cannot be rebuilt next to the current ones: {exc.message}") from exc
    parameters = dict(planned["parameters"])
    parameters["replica_marker"] = replication_session.replica_marker(job_id, session_id)
    parameters["temporary_vm"] = True
    parameters["disk_name_suffix"] = f"-{replication_session.replica_tag(job_id)}-{_next_suffix(job_id, state)}"
    restore_task = {**planned, "id": session_id, "job_id": job_id, "parameters": parameters}
    created: dict[str, str] = {}

    def forward(update: dict[str, Any]) -> None:
        vm_id = str(update.get("created_vm_id") or "")
        if vm_id:
            created["vm_id"] = vm_id
            if progress_callback is not None:
                progress_callback({"staging_vm_id": vm_id, "log_entry": False})
        if progress_callback is not None:
            progress_callback(update)

    try:
        result = build_hypervisor_plugin(_target(settings)).restore(restore_task, progress_callback=forward)
        staging_id = str(result.get("target_vm_id") or created.get("vm_id") or "")
        staging = platform.find_replica(node, staging_id) if staging_id else None
        if staging is None:
            raise replication_session.ReplicationError(f"The temporary VM {name} was restored but cannot be found on the target")
    except BaseException:
        leftover = platform.find_replica(node, created["vm_id"]) if created.get("vm_id") else None
        if leftover is not None:
            platform.remove_staging(node, leftover)
        raise

    new_disks = replica_disks(staging, manifest_disks(target), result.get("disks") or [])
    changes = _swap_changes(replica, state, staging, new_disks)
    plan = {
        "replica_vm_id": state["vm_id"],
        "staging_vm_id": staging["vm_id"],
        "staging_name": staging["name"],
        "staging_configuration_location": staging.get("configuration_location", ""),
        "host": staging["host"],
        "point_id": str(target["id"]),
        "point_created_at": str(target.get("created_at") or ""),
        "changes": changes,
    }
    _record_swap_plan(progress_callback, plan)
    try:
        replication_session.report_quietly(progress_callback, 88, f"Switching {state['name']} to its rebuilt disks", stage="swap")
        platform.release_staging_disks(node, staging)
        platform.swap_disks(node, state, staging, changes)
    except BaseException as exc:
        replication_session.report_quietly(
            progress_callback,
            90,
            f"{'Stopped' if isinstance(exc, TaskStopRequested) else 'Switching the disks failed'}: {state['name']} keeps "
            "its current disks; removing the rebuilt ones",
            stage="revert",
        )
        replica_leftovers.undo_swap(node, platform, state, staging, plan)
        _record_swap_plan(progress_callback, None)
        raise
    replica_leftovers.finish_swap(node, platform, plan, progress_callback)
    finished = platform.find_replica(node, state["vm_id"]) or state
    replication_session.save_replica(job_id, replica_leftovers.metadata_after_swap(replica, plan, finished))
    return {
        "mode": "rebuild",
        "state": finished,
        "point": target,
        "processed_bytes": int(result.get("processed_bytes") or 0),
        "written_bytes": int(result.get("transferred_bytes") or 0),
        "warnings": list(result.get("warnings") or []),
        "applied": [str(target["id"])],
    }


def _update_replica(
    task: dict[str, Any],
    job: dict[str, Any],
    settings: dict[str, Any],
    points: list[dict[str, Any]],
    node: Any,
    platform: Any,
    progress_callback: replication_session.ProgressCallback,
    *,
    retrying: bool = False,
) -> dict[str, Any]:
    job_id = str(job["id"])
    session_id = str(task["id"])
    replica = replication_settings.replica_of(job)
    found_change = replica.get("changed") if isinstance(replica.get("changed"), dict) else None
    if found_change:
        raise replication_session.ReplicationValidationError(
            f"Replica was changed: {found_change.get('reason')} (found by the run of {found_change.get('at')}; the job does "
            "not update the replica after that, even once the change is undone). Create a new Replication Job"
        )
    state = platform.find_replica(node, replica["vm_id"])
    if state is None:
        raise replication_session.ReplicationError(
            f"Replica {replica.get('vm_name') or replica['vm_id']} is not on {settings['target_inventory_name']} any "
            "more. Replica not found. Create a new Replication Job"
        )
    if replica.get("host") and state["host"] and state["host"].lower() != str(replica["host"]).lower():
        replication_session.report_progress(
            progress_callback,
            2,
            f"Replica {state['name']} moved from host {replica['host']} to {state['host']}; it is updated where it is now",
            log_level="warn",
        )
    state, swapped = replica_leftovers.finish_interrupted_swap(job, session_id, state, node, platform, progress_callback, retrying=retrying)
    if swapped:
        replica = replication_settings.replica_of(replication_session.load_job(job_id))
    state, found = replica_leftovers.clean_update_leftovers(job_id, state, node, platform, progress_callback)
    found = found or swapped
    previous = _previous_session(job_id, session_id)
    interrupted = retrying or bool(
        previous
        and (previous.get("result") or {}).get("replica_touched")
        and str(previous.get("status") or "") != "completed"
    )
    reason = _changed(job_id, state, replica, node, platform, trust_fingerprint=not (found or interrupted))
    if reason:
        replication_session.save_replica(job_id, {**replication_settings.replica_of(replication_session.load_job(job_id)), "changed": {"reason": reason, "at": utc_now()}})
        raise replication_session.ReplicationValidationError(f"Replica was changed: {reason}. Create a new Replication Job")

    target = points[-1]
    if str(target["id"]) == str(replica.get("point_id") or ""):
        return {"mode": "up_to_date", "state": state, "point": target, "written_bytes": 0, "applied": []}
    repository, encryption_key = _repository_and_key(target)
    if str((task.get("parameters") or {}).get("vsphere_transport") or "") == SOAP:
        replication_session.report_progress(
            progress_callback,
            5,
            f"{settings.get('target_inventory_name') or 'The target inventory'} reads and writes disks over the vSphere SOAP API, "
            "which cannot write into a disk that has a snapshot, so the replica is rebuilt from the restore point instead "
            "of updated with its incrementals",
            stage="rebuild",
        )
        return _update_mode_two(task, job, settings, state, target, node, platform, progress_callback)
    plan = _plan(target, replica, repository, encryption_key)
    if plan is None:
        return _update_mode_two(task, job, settings, state, target, node, platform, progress_callback)
    if not any(item["layers"] for item in plan):
        replication_session.save_replica(
            job_id,
            {
                **replica,
                "point_id": str(target["id"]),
                "point_created_at": str(target.get("created_at") or ""),
                "last_success_at": utc_now(),
            },
        )
        return {"mode": "up_to_date", "state": state, "point": target, "written_bytes": 0, "applied": []}
    outcome = _update_mode_one(task, job_id, state, plan, repository, encryption_key, node, platform, progress_callback)
    finished = platform.find_replica(node, state["vm_id"]) or state
    disks = {disk["slot"]: disk for disk in finished["disks"]}
    replication_session.save_replica(
        job_id,
        {
            **replica,
            "vm_name": finished["name"],
            "host": finished["host"],
            "point_id": str(target["id"]),
            "point_created_at": str(target.get("created_at") or ""),
            "last_success_at": utc_now(),
            "fingerprint": finished["fingerprint"],
            "start_marker": finished.get("start_marker"),
            "disks": [
                {**disk, "path": disks.get(disk["slot"], {}).get("path", disk["path"]), "size_bytes": disks.get(disk["slot"], {}).get("size_bytes", disk["size_bytes"])}
                for disk in replica.get("disks") or []
            ],
        },
    )
    return {"mode": "incremental", "state": finished, "point": target, **outcome}
