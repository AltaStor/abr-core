# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

from fastapi import Body, Query, Request

from python.srv.services import (
    clock_guard,
    deleted_backups,
    history_retention,
    support_bundle_service,
    system_log_service,
    tls_certificate_service,
    vsphere_access,
)
from python.srv.services.engine import catalog_snapshots, server_time
from python.srv.services.engine import system_info as engine_system_info

from ._routing import build_router, register
from .schemas import (
    CatalogRestoreRequest,
    CatalogRestoreResult,
    CatalogSnapshotRequest,
    CatalogSnapshotResult,
    ConfigBackupListResult,
    HistorySettingsDTO,
    HistorySettingsRequest,
    RecycleBinSettingsDTO,
    RecycleBinSettingsRequest,
    SupportBundleResult,
    SystemClockDTO,
    SystemHealthDTO,
    SystemInfoDTO,
    SystemLogsDTO,
    SystemVersionDTO,
    TlsCertificateChangeDTO,
    TlsCertificateDTO,
    TlsCertificateInstallRequest,
    VsphereSettingsDTO,
    VsphereSettingsRequest,
    unset_excluded,
)

router = build_router("/system", tag="system")


def system_version() -> SystemVersionDTO:
    return engine_system_info.system_version()


def system_info() -> SystemInfoDTO:
    return engine_system_info.system_info()


def system_health() -> SystemHealthDTO:
    """Report per-component health.

    Always answers 200, including while a dependency is down: `status` is "ok"
    or "degraded", and `components` names the state of each part (the catalog
    database reports "ok", "unavailable", or "not_configured"). Monitoring can
    branch on `status` alone; a non-200 from this endpoint means the API itself
    is unreachable, never that a dependency is.
    """
    return engine_system_info.system_health()


def system_clock() -> SystemClockDTO:
    return {**clock_guard.status(), **server_time.server_timezone()}


def confirm_system_clock(request: Request) -> SystemClockDTO:
    result = clock_guard.confirm(getattr(request.state, "user_name", None))
    audit = getattr(request.state, "audit", None)
    if audit is not None:
        audit.details["was_blocked"] = result["was_blocked"]
        audit.details["confirmed_time"] = result["server_time"]
    return {**result, **server_time.server_timezone()}


def system_logs(
    limit: int | None = Query(
        default=None,
        ge=1,
        le=system_log_service.MAX_LIMIT,
        description=f"How many of the newest lines, 1 to {system_log_service.MAX_LIMIT} ({system_log_service.DEFAULT_LIMIT} when omitted)",
    ),
    level: str | None = Query(
        default=None,
        pattern="^(debug|info|warn|error)$",
        description="Lowest level returned: debug, info, warn or error (warn answers warnings and errors)",
    ),
) -> SystemLogsDTO:
    """Newest-first tail of the backup server's own server log.

    This is the server's log (`server.log`), not a session's: a session's lines
    come from GET /sessions/{id}/log. `level` is a floor, so `warn` answers
    warnings and errors together. The response names the files it actually read
    and, when nothing was found, the directories it looked in -- a log the API
    cannot reach is a deployment fact worth reporting rather than an empty list.
    """
    return system_log_service.read_system_log(limit=limit, level=level)


def export_catalog_snapshot(
    payload: CatalogSnapshotRequest = Body(default_factory=CatalogSnapshotRequest),
) -> CatalogSnapshotResult:
    return catalog_snapshots.export_catalog_snapshot(unset_excluded(payload))


def import_catalog_snapshot(
    payload: CatalogRestoreRequest = Body(default_factory=CatalogRestoreRequest),
) -> CatalogRestoreResult:
    return catalog_snapshots.import_catalog_snapshot(unset_excluded(payload))


def list_config_backups(
    repo: str | None = Query(default=None, description="The repository by name"),
    repo_id: str | None = Query(default=None, description="The repository by ID"),
) -> ConfigBackupListResult:
    """The configuration backups a repository holds, of every server that wrote some, without their archives."""
    return catalog_snapshots.list_catalog_snapshots({"repo": repo, "repo_id": repo_id})


def get_support_bundle() -> SupportBundleResult:
    return support_bundle_service.generate_support_bundle()


def get_tls_certificate() -> TlsCertificateDTO:
    """The certificate the console and API are served over HTTPS with.

    `source` is "generated" for the backup server's own self-signed certificate
    (renewed automatically) or "administrator" for one installed with PUT or
    placed over the certificate files by hand (never renewed or replaced by the
    backup server). `warnings` lists what a browser would object to, such as an
    approaching expiry or none of the backup server's names being in the certificate.
    """
    return tls_certificate_service.get_certificate()


def install_tls_certificate(
    request: Request,
    payload: TlsCertificateInstallRequest = Body(default_factory=TlsCertificateInstallRequest),
) -> TlsCertificateChangeDTO:
    """Replace the HTTPS certificate and private key.

    Everything is validated before anything on disk changes: the PEM parses, the
    key belongs to the certificate, the certificate is currently valid and
    issued for TLS servers, and any intermediates are in order. The new pair is
    loaded into the running server, so new connections get it without a
    restart (`reloaded`). The passphrase of an encrypted key is used once to
    read it and is not stored.
    """
    body = unset_excluded(payload)
    return tls_certificate_service.install_certificate(
        body.get("certificate"),
        body.get("private_key"),
        body.get("passphrase"),
        installed_by=getattr(request.state, "user_name", None),
    )


def revert_tls_certificate(request: Request) -> TlsCertificateChangeDTO:
    """Remove the administrator's certificate and go back to a self-signed one.

    A new key and self-signed certificate are generated and loaded into the
    running server. Answers with the current certificate unchanged when it is
    already the backup server's own.
    """
    return tls_certificate_service.revert_to_generated_certificate(
        requested_by=getattr(request.state, "user_name", None),
    )


def get_vsphere_settings() -> VsphereSettingsDTO:
    """The server-wide vSphere API (vddk or soap) and VDDK library, which every vSphere hypervisor (inventory)
    without its own uses, with the VDDK directory the library falls back to, whether this server can use each
    API, and the hypervisors that have their own values."""
    return vsphere_access.settings_dto()


def update_vsphere_settings(
    request: Request, payload: VsphereSettingsRequest = Body(default_factory=VsphereSettingsRequest)
) -> VsphereSettingsDTO:
    """Change the server-wide vSphere API and VDDK library. A library is checked on this server: a full path to
    a readable file that exports VixDiskLib_InitEx (422 invalid_vddk_library, the problem in
    `error.details.fields.vddk_library`). An API this server cannot use is refused (503 transport_unavailable,
    the problem in `error.details.fields.api`). Running sessions keep what they started with."""
    settings, changed, updated = vsphere_access.update_settings(
        unset_excluded(payload), updated_by=getattr(request.state, "user_name", None)
    )
    request.state.audit.details["changed"] = changed
    if updated:
        request.state.audit.details["updated_hypervisors"] = [item["name"] for item in updated]
    return {**settings, "updated_hypervisors": updated}


def get_recycle_bin_settings() -> RecycleBinSettingsDTO:
    """How long a deleted backup chain stays in the recycle bin before the server deletes its data for good."""
    return deleted_backups.settings_view()


def update_recycle_bin_settings(
    request: Request, payload: RecycleBinSettingsRequest
) -> RecycleBinSettingsDTO:
    """Set the days a deleted backup chain stays in the recycle bin, 0 to 365 (422 invalid_deleted_backups_settings
    otherwise); 0 deletes at once. Chains already in the recycle bin keep the purge date they got."""
    body = unset_excluded(payload)
    settings = deleted_backups.set_keep_days(body.get("keep_days"), user=getattr(request.state, "user_name", None))
    request.state.audit.details["keep_days"] = settings["keep_days"]
    return settings


def get_history_settings() -> HistorySettingsDTO:
    """The session history and audit log limits in force and their defaults, and for sessions, audit records and
    login sessions: the records kept, the oldest one, the last clean-up and how many records it removed."""
    return history_retention.settings_view()


def update_history_settings(
    request: Request,
    payload: HistorySettingsRequest,
    dry_run: bool = Query(default=False, description="Only report how many records the given limits remove now; save nothing"),
) -> HistorySettingsDTO:
    """Set the limits; fields left out keep their value, use_defaults goes back to the defaults. A value outside its
    range gets 422 invalid_history_settings naming the range. A record is removed when it breaks either limit of
    its kind; sessions still needed are kept whatever their age. Without dry_run the clean-up runs at once."""
    view, old, new = history_retention.change_limits(
        unset_excluded(payload), user=getattr(request.state, "user_name", None), dry_run=dry_run
    )
    request.state.audit.details.update({"old": old, "new": new, "dry_run": dry_run, "to_remove": view["to_remove"]})
    return view


register(router, [
    ("/version", system_version, ["GET"], "system.view"),
    ("/info", system_info, ["GET"], "system.view"),
    ("/health", system_health, ["GET"], "system.view"),
    ("/clock", system_clock, ["GET"], "system.view"),
    ("/clock/confirm", confirm_system_clock, ["POST"], "system.clock_confirm"),
    ("/logs", system_logs, ["GET"], "system.logs"),
    ("/catalog-snapshot", export_catalog_snapshot, ["POST"], "system.export"),
    ("/catalog-restore", import_catalog_snapshot, ["POST"], "system.import"),
    ("/config-backups", list_config_backups, ["GET"], "system.export"),
    ("/support-bundle", get_support_bundle, ["POST"], "system.support_bundle"),
    ("/tls-certificate", get_tls_certificate, ["GET"], "tls.view"),
    ("/tls-certificate", install_tls_certificate, ["PUT"], "tls.edit"),
    ("/tls-certificate", revert_tls_certificate, ["DELETE"], "tls.edit"),
    ("/vsphere", get_vsphere_settings, ["GET"], "inventory.view"),
    ("/vsphere", update_vsphere_settings, ["PUT"], "inventory.edit"),
    ("/recycle-bin", get_recycle_bin_settings, ["GET"], "backup.view"),
    ("/recycle-bin", update_recycle_bin_settings, ["PUT"], "system.recycle_bin"),
    ("/history", get_history_settings, ["GET"], "system.view"),
    ("/history", update_history_settings, ["PUT"], "system.history"),
])
