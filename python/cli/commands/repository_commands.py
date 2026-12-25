# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import argparse
import os
import sys
from urllib.parse import urlparse

import requests

from ..compact_help_formatter import CompactHelpFormatter
from ..errors import CliError, CliStructuredError, cli_error_from_response
from ..exit_codes import GENERAL_ERROR, INVALID_STATE, INVALID_USAGE, NOT_FOUND
from ..models.views import human_size
from ..parsing.common_arguments import add_name_or_id_selector
from ..parsing.secret_arguments import (
    REPO_HOST_PASSWORD_ENV_VAR,
    REPO_PASSWORD_ENV_VAR,
    REPO_SECRET_KEY_ENV_VAR,
    add_secret_argument,
    read_secret,
    resolve_secret,
)
from ..progress_watch import run_with_elapsed_indicator
from .base import CommandDependencies
from .system_commands import FROM_SERVER_HELP, server_label

IMMUTABILITY_MODES = ("none", "governance", "compliance")
# The password of a configuration backup, as abr system import takes it
CONFIG_PASSWORD_ENV_VAR = "ABR_EXPORT_PASSWORD"
REBUILD_TIMEOUT_SECONDS = 86400
DEFAULT_REPOSITORY_TIMEOUT_SECONDS = 300
IMMUTABILITY_VALIDATION_TIMEOUT_SECONDS = 21600
STORAGE_VALIDATION_TIMEOUT_SECONDS = 900
# An edit of these reruns the repository check, which in lock mode probes a session on the share.
SMB_CONNECTION_FIELDS = ("path", "server", "share", "username", "password", "host_username", "host_password")
SHARE_COLUMNS = [
    ("name", "NAME"),
    ("path", "PATH"),
    ("shared", "SHARED"),
    ("network_path", "NETWORK PATH"),
    ("username", "ACCOUNT"),
    ("protected", "PROTECTED"),
]


def _repository_type(value: str) -> str:
    if value.strip().lower() == "nfs":
        raise argparse.ArgumentTypeError(
            "NFS repositories are not supported: mount the export on this server and add its folder as a local "
            "repository with --type local --path <mount point>"
        )
    return value


def _parse_remote_address(repo_type: str, address: str | None) -> dict[str, str]:
    if not address:
        return {}
    if repo_type == "smb":
        cleaned = address.replace("\\", "/").lstrip("/")
        parts = cleaned.split("/", 1)
        if len(parts) == 2:
            return {"server": parts[0], "share": parts[1]}
    return {"path": address}


def _configures_immutability(args: argparse.Namespace) -> bool:
    return any(
        getattr(args, name, None) is not None
        for name in ("immutable", "immutability_days", "immutability_retention")
    )


def _build_immutability_payload(args: argparse.Namespace) -> dict[str, object]:
    payload: dict[str, object] = {}
    mode = getattr(args, "immutable", None)
    days = getattr(args, "immutability_days", None)
    if mode is not None:
        payload["mode"] = str(mode).strip().lower()
    if days is not None:
        payload["retention_days"] = int(days)
    scope = getattr(args, "immutability_retention", None)
    if scope is not None:
        payload["retention_scope"] = "job_retention" if str(scope) == "job" else "minimum_only"
    return payload


def _build_s3_payload(args: argparse.Namespace) -> dict[str, object]:
    payload: dict[str, object] = {}
    for source_name, target_name in (
        ("bucket", "bucket"),
        ("prefix", "prefix"),
        ("region", "region"),
        ("endpoint_url", "endpoint_url"),
        ("access_key", "access_key"),
        ("secret_key", "secret_key"),
        ("profile", "profile"),
        ("description", "description"),
    ):
        value = getattr(args, source_name, None)
        if value is not None:
            payload[target_name] = value
    if getattr(args, "path_style", None) is not None:
        payload["path_style"] = bool(args.path_style)
    if getattr(args, "verify_tls", None) is not None:
        payload["verify_tls"] = bool(args.verify_tls)
    immutability = _build_immutability_payload(args)
    if immutability:
        payload["immutability"] = immutability
    return payload


def _current_immutability(current: dict[str, object] | None) -> tuple[str, int]:
    stored = (current or {}).get("immutability")
    stored = stored if isinstance(stored, dict) else {}
    try:
        days = int(stored.get("retention_days") or 0)
    except (TypeError, ValueError):
        days = 0
    return str(stored.get("mode") or "none").strip().lower(), days


def _validate_immutability_args(
    args: argparse.Namespace,
    *,
    repo_type: str,
    current: dict[str, object] | None = None,
) -> None:
    mode = getattr(args, "immutable", None)
    days = getattr(args, "immutability_days", None)
    scope = getattr(args, "immutability_retention", None)
    if mode is None and days is None and scope is None:
        return
    if repo_type != "s3":
        raise ValueError(
            "--immutable, --immutability-days and --immutability-retention are only available for s3 repositories"
        )
    if days is not None and int(days) < 1:
        raise ValueError("--immutability-days must be at least 1")

    current_mode, current_days = _current_immutability(current)
    effective_mode = str(mode).strip().lower() if mode is not None else current_mode
    effective_days = int(days) if days is not None else current_days

    if effective_mode == "none":
        if mode is not None and days is not None:
            raise ValueError("--immutable none cannot be combined with --immutability-days")
        if days is not None:
            raise ValueError("--immutability-days requires --immutable governance or --immutable compliance")
        if scope is not None:
            raise ValueError("--immutability-retention requires --immutable governance or --immutable compliance")
        return
    if effective_days < 1:
        raise ValueError(f"--immutable {effective_mode} requires --immutability-days")


def _validate_create_args(args: argparse.Namespace) -> None:
    repo_type = str(args.type or "").lower()
    _validate_immutability_args(args, repo_type=repo_type)
    if getattr(args, "create_bucket", None) and repo_type != "s3":
        raise ValueError("--create-bucket is only available for s3 repositories")
    if repo_type == "local":
        if not getattr(args, "path", None):
            raise ValueError("local repositories require --path")
        if getattr(args, "server", None) or getattr(args, "share", None):
            raise ValueError("local repositories have no SMB share: use --type smb for a folder Hyper-V hosts reach")
        return
    if repo_type != "smb" and (getattr(args, "host_username", None) or getattr(args, "host_password", None)):
        raise ValueError("--host-user and --host-password are only available for smb repositories")
    if repo_type == "smb":
        if not getattr(args, "address", None) and not (getattr(args, "server", None) and getattr(args, "share", None)):
            raise ValueError("smb repositories require --address \\\\server\\share, or --server and --share")
        if getattr(args, "host_username", None) and not getattr(args, "username", None):
            raise ValueError("--host-user needs --username, the account this server keeps for itself")
        return
    if repo_type == "s3":
        s3_payload = _build_s3_payload(args)
        if not str(s3_payload.get("bucket") or "").strip():
            raise ValueError("s3 repositories require --bucket")
        if not str(s3_payload.get("region") or "").strip():
            raise ValueError("s3 repositories require --region")
        endpoint_url = str(s3_payload.get("endpoint_url") or "").strip()
        if endpoint_url:
            parsed = urlparse(endpoint_url)
            if parsed.scheme not in {"http", "https"} or not parsed.netloc:
                raise ValueError("s3 repositories require a valid --endpoint-url")
        access_key = str(s3_payload.get("access_key") or "").strip()
        secret_key = str(s3_payload.get("secret_key") or "")
        if bool(access_key) != bool(secret_key):
            raise ValueError("s3 repositories require both --access-key and --secret-key, or neither")
        return

    address = getattr(args, "address", None)
    server = getattr(args, "server", None)
    share = getattr(args, "share", None)
    if not address and not (server and share):
        raise ValueError(f"{repo_type} repositories require --address or --server and --share")


def _validate_edit_args(current: dict[str, object], args: argparse.Namespace) -> None:
    repo_type = str(current.get("type") or "").lower()
    _validate_immutability_args(args, repo_type=repo_type, current=current)
    if getattr(args, "create_bucket", None) and repo_type != "s3":
        raise ValueError("--create-bucket is only available for s3 repositories")
    if repo_type != "smb" and any(
        getattr(args, name, None) for name in ("host_username", "host_password", "no_host_user")
    ):
        raise ValueError("--host-user, --host-password and --no-host-user are only available for smb repositories")
    if getattr(args, "no_host_user", None) and getattr(args, "host_password", None):
        raise ValueError("--no-host-user removes the host account and its password: give it without --host-password")
    if repo_type != "s3":
        return
    s3_payload = _build_s3_payload(args)
    if not s3_payload:
        return
    endpoint_url = str(s3_payload.get("endpoint_url") or "").strip()
    if endpoint_url:
        parsed = urlparse(endpoint_url)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ValueError("s3 repositories require a valid --endpoint-url")


def _read_config_password() -> str:
    try:
        return read_secret("Configuration backup password: ")
    except EOFError as exc:
        raise CliStructuredError(
            code="invalid_argument",
            message=f"No password provided; set {CONFIG_PASSWORD_ENV_VAR} or run interactively",
            exit_code=INVALID_USAGE,
        ) from exc


def _unparsed_error(exc: requests.HTTPError) -> CliError:
    try:
        body = exc.response.json()
    except ValueError:
        body = exc.response.text
    code, exit_code = {404: ("not_found", NOT_FOUND), 409: ("invalid_state", INVALID_STATE)}.get(
        exc.response.status_code, ("runtime_error", GENERAL_ERROR)
    )
    return CliError(code=code, message=f"Request failed: {exc}: {body}", exit_code=exit_code)


def _print_rebuild_report(report: dict) -> None:
    """The rebuild's report as lines a person reads: what came back, from where, and what needs a hand."""
    name = report.get("repository_name")
    if report.get("result") == "running":
        print(f"Rebuilding repository {name} in session {report.get('session_id')}")
        return
    dry = bool(report.get("dry_run"))
    registered = report.get("registered") or {}
    classes = report.get("classes") or {}
    verb = "Would register" if dry else "Registered"
    print(
        f"Repository {name}: {report.get('sessions_found', 0)} session folder(s), "
        f"{report.get('already_registered', 0)} already in the catalog"
    )
    print(
        f"{verb} {registered.get('points', 0)} restore point(s) in {report.get('chains', 0)} chain(s): "
        f"{registered.get('from_config_backup', 0)} from the configuration backup, "
        f"{registered.get('from_manifests', 0)} from {report.get('manifests_read', 0)} manifest(s) read"
    )
    if registered.get("missing") or registered.get("chain_broken"):
        print(f"  {registered.get('missing', 0)} missing a disk backup, {registered.get('chain_broken', 0)} with a broken chain")
    skipped = {key: value for key, value in classes.items() if key not in {"complete", "partial"} and value}
    if skipped:
        print("Skipped: " + ", ".join(f"{value} {key}" for key, value in skipped.items()))
    config = report.get("config_backup") or {}
    if config.get("used"):
        print(
            f"Configuration backup: {config.get('name')} by server "
            f"{server_label({**config, 'this_server': False})} gave {config.get('points', 0)} restore point(s)"
        )
    elif config.get("hint"):
        print(f"Note: {config['hint']}; run again with --use-config-backup")
    server = report.get("server") or {}
    if server.get("adopted"):
        print(f"This server {'would go' if dry else 'goes'} on as server {server['adopted']}, which wrote the sessions")
    for server_id, count in (server.get("foreign") or {}).items():
        print(
            f"Note: {count} session(s) of server {server_id} were skipped; if this server replaces it and holds no "
            f"restore points yet, run again with --adopt-server {server_id}"
        )
    definitions = report.get("job_definitions") or {}
    if definitions.get("used"):
        print(f"Job definitions of server {definitions.get('server_id')}, written {definitions.get('created_at')}, were used")
    for problem in definitions.get("problems") or []:
        print(f"Warning: {problem}", file=sys.stderr)
    states = report.get("restore_point_states") or {}
    if states.get("gfs") or states.get("recycle_bin"):
        print(
            f"{states.get('gfs', 0)} restore point(s) {'would get' if dry else 'got'} their GFS marks back and "
            f"{states.get('recycle_bin', 0)} went back to the recycle bin"
        )
    sources = {"config-backup": "the configuration backup", "job-definitions": "the job definitions"}
    for hint in report.get("repository_settings") or []:
        print(f"Note: {hint}")
    for job in report.get("jobs") or []:
        source = sources.get(job.get("source"), "the manifests")
        print(f"Job {job.get('name')} ({job.get('id')}) {'would come' if dry else 'came'} back from {source}, disabled")
    for inventory in report.get("inventories") or []:
        if inventory.get("source") == "config-backup":
            print(f"Inventory {inventory.get('name')} ({inventory.get('id')}) came back from the configuration backup")
        elif inventory.get("source") == "job-definitions":
            print(
                f"Inventory {inventory.get('name')} ({inventory.get('id')}, {inventory.get('kind')}) "
                f"{'would be' if dry else 'is'} recreated without credentials: give them with abr inventory edit"
            )
        else:
            print(
                f"Inventory {inventory.get('name')} ({inventory.get('id')}, {inventory.get('kind')}) "
                f"{'would be' if dry else 'is'} recreated without address and credentials: complete it with abr inventory edit"
            )
    for chain in report.get("encrypted_chains_without_keys") or []:
        print(f"Encrypted backup {chain} has no key in the catalog")
    for link in report.get("fallback_links") or []:
        print(f"Linked {link.get('session')} to restore point {link.get('parent_point_id')} by time: {link.get('reason')}")
    for link in report.get("broken_links") or []:
        print(f"No parent for {link.get('session')}: {link.get('reason')}", file=sys.stderr)
    for item in report.get("skipped") or []:
        print(f"  {item.get('class')}: {item.get('session')}: {item.get('reason')}", file=sys.stderr)
    if report.get("written_under_repository_ids"):
        print(
            "The sessions were written under repository ID(s) "
            + ", ".join(report["written_under_repository_ids"])
            + "; they are registered under this repository's ID"
        )
    if not dry and report.get("jobs"):
        print(
            "Complete the inventories, give the jobs a full backup schedule, retention and keys, then enable them with "
            "abr job edit --enabled"
        )


def _print_orphans(result: dict) -> None:
    orphans = result.get("orphans") or []
    print(f"Repository {result.get('repository_name')}: {len(orphans)} orphaned session folder(s)")
    for item in orphans:
        size = human_size(item.get("bytes")) if item.get("bytes") is not None else "size not known"
        print(f"  {item.get('session')}: {len(item.get('disks') or [])} disk backup(s), {size}")
    for item in result.get("kept") or []:
        print(f"Kept {item.get('session')}: {item.get('reason')}", file=sys.stderr)


def _job_definition_text(job: dict, inventories: dict, repositories: dict) -> str:
    """What one job of the definitions backs up, where to, and what it keeps, in the words of its type."""
    inventory = inventories.get(str(job.get("inventory_id"))) or {}
    inventory_name = inventory.get("name") or job.get("inventory_name") or "-"

    def names(ids: list) -> str:
        return ", ".join(str((repositories.get(str(value)) or {}).get("name") or value) for value in ids) or "-"

    if job.get("job_type") == "inventory-backup":
        settings = job.get("inventory_backup") or {}
        return (
            f"configuration of {inventory_name} to {names(settings.get('repository_ids') or [])}, "
            f"the newest {settings.get('keep') or '-'} kept"
        )
    if job.get("job_type") == "config-backup":
        settings = job.get("config_backup") or {}
        kept = f", the newest {settings['keep']} kept" if settings.get("keep") else ""
        return f"the server's catalog to {names(settings.get('repository_ids') or [])}{kept}"
    repository = repositories.get(str(job.get("repo_id"))) or {}
    return (
        f"{len(job.get('vm_ids') or [])} VM(s) of {inventory_name} "
        f"to {repository.get('name') or job.get('repo_name') or '-'}, "
        f"retention {job.get('retention_days', '-')} day(s)"
    )


def _print_job_definitions(result: dict) -> None:
    """The newest job definitions of each server that wrote some into the repository."""
    servers = result.get("servers") or []
    if not servers:
        print(f"Repository {result.get('repository_name')} holds no job definitions")
        return
    for server in servers:
        document = server.get("newest") or {}
        whose = "this server" if server.get("own") else f"server {server_label(server)}"
        print(f"Job definitions of {whose}, written {document.get('created_at')} ({server.get('documents')} kept)")
        inventories = {str(item.get("id")): item for item in document.get("inventories") or []}
        repositories = {str(item.get("id")): item for item in document.get("repositories") or []}
        for job in document.get("jobs") or []:
            state = "enabled" if job.get("enabled") else "disabled"
            print(
                f"  Job {job.get('name')} ({job.get('job_type')}, {state}): "
                f"{_job_definition_text(job, inventories, repositories)}"
            )
        for inventory in document.get("inventories") or []:
            print(f"  Inventory {inventory.get('name')} ({inventory.get('kind')}) at {inventory.get('address') or '-'}")


def _print_manifest_outcomes(result: object) -> None:
    """What a rescan or verify did about manifests the repository did not hold."""
    if not isinstance(result, dict):
        return
    for key, what in (("pending_manifests", "pending manifest(s)"), ("migrated_manifests", "manifest(s) of older sessions")):
        outcome = result.get(key)
        if not isinstance(outcome, dict):
            continue
        if outcome.get("saved"):
            print(f"Saved {len(outcome['saved'])} {what} into the repository", file=sys.stderr)
        for item in outcome.get("failed") or []:
            where = item.get("session") or item.get("point_id") or "the repository"
            print(f"Warning: no manifest stored for {where}: {item.get('message')}", file=sys.stderr)


def _print_repository_warnings(result: object) -> None:
    if not isinstance(result, dict):
        return
    for warning in result.get("warnings") or []:
        print(f"Warning: {warning}", file=sys.stderr)


def _print_immutability_effect(result: object) -> None:
    if not isinstance(result, dict):
        return
    effect = result.get("immutability_effect")
    if not isinstance(effect, dict):
        return
    current = effect.get("current") if isinstance(effect.get("current"), dict) else {}
    mode = str(current.get("mode") or "none")
    days = int(current.get("retention_days") or 0)
    headline = "disabled" if mode == "none" or days < 1 else f"{mode}, {days} day(s)"
    print(f"Immutability: {headline}", file=sys.stderr)
    for line in effect.get("effect") or []:
        print(f"  {line}", file=sys.stderr)
    for line in effect.get("limitations") or []:
        print(f"  Limitation: {line}", file=sys.stderr)
    for line in effect.get("warnings") or []:
        print(f"  Warning: {line}", file=sys.stderr)


def _print_immutability_checks(result: object) -> None:
    if not isinstance(result, dict):
        return
    for check in result.get("checks") or []:
        if not isinstance(check, dict):
            continue
        message = str(check.get("message") or "").strip()
        suffix = f": {message}" if message else ""
        print(f"  [{check.get('status')}] {check.get('name')}{suffix}", file=sys.stderr)


class RepositoryCommands:
    def register(self, registry) -> None:
        repo = registry.add_parser("repo", help="Repository management", description="Repository commands", formatter_class=CompactHelpFormatter)
        commands = repo.add_subparsers(dest="repo_command", required=True)

        add = commands.add_parser(
            "add",
            help="Add backup repository.",
            description=(
                "Add backup repository.\n\n"
                "An SMB repository without --path is a share this server mounts itself, at "
                "/run/altastor-backup-mounts/<repository id>, with --username (user, DOMAIN\\user or user@domain) and "
                "--password; --address may name a folder inside the share. With --path it is a share mounted by hand at "
                "that folder.\n\n"
                "--host-user and --host-password give an SMB repository a second account for the Hyper-V hosts and "
                "Proxmox VE nodes, with share permission Change and Read on the folder; --username then stays on this "
                "server, and each backup session is locked against the hosts once its backup is written.\n\n"
                "A local repository is shared over SMB from this server right away, so Hyper-V hosts can back up "
                "into it: a hidden share and an account the server generates (see abr repo share). --no-share adds it "
                "unshared; when sharing fails it is added unshared with a warning.\n\n"
                f"The SMB password is read from {REPO_PASSWORD_ENV_VAR}, the host account's from "
                f"{REPO_HOST_PASSWORD_ENV_VAR} and the S3 secret key from {REPO_SECRET_KEY_ENV_VAR}, or prompted for "
                "when they are not set; avoid --password VALUE and --secret-key VALUE, which show them to every local "
                "user.\n\n"
                "Examples:\n"
                '  abr repo add --name "Local-Repo-1" --type local --path /mnt/backups/repo1\n'
                '  abr repo add --name "NAS" --type smb --address \'\\\\nas\\backups\\vm\' '
                '--username "backup@corp.local"\n'
                '  abr repo add --name "NAS-Locked" --type smb --address \'\\\\nas\\AbrBackups\' '
                '--username "CORP\\abr-core" --host-user "CORP\\abr-hosts"\n'
                '  abr repo add --name "SMB-Repo" --type smb --path /mnt/hv --address \'\\\\fileserver\\hv\' '
                '--username "CORP\\backupsvc"\n'
                "  abr repo add --name \"SMB-Repo-2\" --type smb --path /mnt/hv2 --server backup01 --share hv2\n"
                '  abr repo add --name "S3-Repo" --type s3 --bucket altastor-backups --region us-east-1 '
                "--access-key AKIA...\n"
                f'  {REPO_SECRET_KEY_ENV_VAR}=... abr repo add --name "S3-WORM" --type s3 --bucket altastor-objectlock '
                "--region us-east-1 --access-key AKIA... --immutable governance --immutability-days 30"
            ),
            formatter_class=CompactHelpFormatter,
        )
        add.add_argument("--name", required=True, help="Repository name")
        add.add_argument("--type", required=True, type=_repository_type, choices=("local", "smb", "s3"), help="Repository type")
        add.add_argument(
            "--path",
            help="Folder of a local repository, or the folder an SMB repository's share is mounted at by hand "
            "(without it, this server mounts the share itself)",
        )
        add.add_argument("--address", help="The share of an SMB repository: \\\\server\\share")
        add.add_argument("--server", help="The server of an SMB repository's share")
        add.add_argument("--share", help="An SMB repository's share (and folder)")
        add.add_argument(
            "--username",
            help="Repository username; for an SMB repository, the account this server mounts its share with, which "
            "Hyper-V hosts and Proxmox VE nodes open it with too unless --host-user is given: user, DOMAIN\\user or "
            "user@domain. A share mounted by hand (--path) may lack one, and then only vSphere jobs use it",
        )
        add_secret_argument(add, "--password", env_var=REPO_PASSWORD_ENV_VAR, help_text="Repository password")
        add.add_argument(
            "--host-user",
            dest="host_username",
            help="SMB: the account Hyper-V hosts and Proxmox VE nodes get instead of --username, with share permission "
            "Change; with it each backup session is locked against the hosts once its backup is written",
        )
        add_secret_argument(
            add, "--host-password", env_var=REPO_HOST_PASSWORD_ENV_VAR, help_text="SMB: the host account's password"
        )
        add.add_argument("--description", help="Repository description: free text in any script, one line")
        add.add_argument(
            "--force",
            action="store_true",
            help="Add a location another server wrote into within the last two days, as when this server replaces it",
        )
        add.add_argument("--bucket", help="S3 bucket name")
        add.add_argument("--prefix", help="S3 key prefix inside the bucket")
        add.add_argument("--region", help="S3 region")
        add.add_argument("--endpoint-url", dest="endpoint_url", help="Custom S3-compatible endpoint URL")
        add.add_argument("--access-key", dest="access_key", help="S3 access key")
        add_secret_argument(add, "--secret-key", env_var=REPO_SECRET_KEY_ENV_VAR, help_text="S3 secret key")
        add.add_argument("--profile", help="AWS profile name")
        add_path_style = add.add_mutually_exclusive_group()
        add_path_style.add_argument("--path-style", dest="path_style", action="store_true", default=None, help="Use path-style S3 addressing")
        add_path_style.add_argument("--virtual-host-style", dest="path_style", action="store_false", help="Use virtual-hosted style S3 addressing")
        add_tls = add.add_mutually_exclusive_group()
        add_tls.add_argument("--verify-tls", dest="verify_tls", action="store_true", default=None, help="Verify TLS certificates for S3 endpoints")
        add_tls.add_argument("--no-verify-tls", dest="verify_tls", action="store_false", help="Disable TLS verification for S3 endpoints")
        add.add_argument(
            "--immutable",
            choices=IMMUTABILITY_MODES,
            help="S3 Object Lock mode applied to new backups (s3 repositories only)",
        )
        add.add_argument(
            "--immutability-days",
            dest="immutability_days",
            type=int,
            help=(
                "Minimum days S3 Object Lock holds each new backup. The period actually written "
                "follows the job's full-backup cycle and its retention, and is never shorter than "
                "this. Required with --immutable governance/compliance."
            ),
        )
        add.add_argument(
            "--immutability-retention",
            dest="immutability_retention",
            choices=("job", "minimum"),
            help=(
                "Whether the Object Lock period runs to the end of the job's full-backup cycle, so one "
                "chain shares one date (job, the default), or is only --immutability-days counted from "
                "each backup (minimum)"
            ),
        )
        add.add_argument(
            "--create-bucket",
            dest="create_bucket",
            action="store_true",
            default=None,
            help=(
                "Create the S3 bucket when it does not exist. Without this the repository is refused. "
                "A bucket created this way cannot hold immutable backups, because Object Lock is only "
                "settable while a bucket is being created"
            ),
        )
        add.add_argument(
            "--no-share",
            dest="shared",
            action="store_false",
            default=None,
            help=(
                "Add a local repository without sharing it. Without this a local repository is shared over SMB "
                "from this server right away (see abr repo share)"
            ),
        )
        add.set_defaults(handler=self.create)

        share = commands.add_parser(
            "share",
            help="Share local repositories over SMB from this server, list, check or remove the shares.",
            description=(
                "Share a local repository's folder over SMB from this server, for example for Hyper-V hosts.\n\n"
                "add makes a hidden share (abr-xxxxxxxx$) open only to a Samba account the server generates; "
                "its password is kept encrypted and never shown. The repository is an SMB repository from then on. "
                "del removes the share and the account and keeps the backups; it is refused while Hyper-V jobs back up "
                "into the repository. show lists the local repositories and their shares, check writes, reads back "
                "and deletes a test file through a share. protect on moves a share to the protected mode, in which "
                "the hosts may write only into the session of a running backup and each session is locked against "
                "them once its backup is written; protect off moves it back.\n\n"
                "Examples:\n"
                "  abr repo share show\n"
                '  abr repo share add --name "Local-Repo-1"\n'
                '  abr repo share check --name "Local-Repo-1"\n'
                '  abr repo share protect on --name "Local-Repo-1"\n'
                '  abr repo share del --name "Local-Repo-1"'
            ),
            formatter_class=CompactHelpFormatter,
        )
        share_commands = share.add_subparsers(dest="share_command", required=True)
        share_show = share_commands.add_parser(
            "show",
            help="List the local repositories and their shares.",
            description="List the local repositories and their shares.\n\nExamples:\n  abr repo share show",
            formatter_class=CompactHelpFormatter,
        )
        share_show.set_defaults(handler=self.share_show)
        for name, help_text, handler in (
            ("add", "Share a local repository over SMB.", self.share_add),
            ("del", "Remove a repository's share and its account; the backups stay.", self.share_del),
            ("check", "Write, read back and delete a test file through a repository's share.", self.share_check),
        ):
            parser = share_commands.add_parser(
                name,
                help=help_text,
                description=f'{help_text}\n\nExamples:\n  abr repo share {name} --name "Local-Repo-1"\n  abr repo share {name} --id <repo-id>',
                formatter_class=CompactHelpFormatter,
            )
            add_name_or_id_selector(parser, name_help="Repository name", id_help="Repository ID")
            parser.set_defaults(handler=handler)
        protect = share_commands.add_parser(
            "protect",
            help="Lock the backup sessions of a share against the hosts (on), or stop doing so (off).",
            description=(
                "on moves a share of this server to the protected mode: the hosts open it as its own account, which "
                "keeps Read on every backup and may write only into the session of a running backup, and each session "
                "is locked once its backup is written. The sessions already there are locked right away, and the share "
                "is checked with a probe session; a share that fails the check stays as it was. The repository's file "
                "system must keep POSIX ACLs. off moves the share back: its account then acts as this server's account "
                "on the folder again, and may change and delete every backup. Both are refused while sessions use the "
                "repository.\n\n"
                "Examples:\n"
                '  abr repo share protect on --name "Local-Repo-1"\n'
                '  abr repo share protect off --name "Local-Repo-1"'
            ),
            formatter_class=CompactHelpFormatter,
        )
        protect.add_argument("state", choices=("on", "off"), help="on to protect the share, off to stop")
        add_name_or_id_selector(protect, name_help="Repository name", id_help="Repository ID")
        protect.set_defaults(handler=self.share_protect)

        list_parser = commands.add_parser(
            "list",
            help="List backup repositories.",
            description="List backup repositories.\n\nExamples:\n  abr repo list",
            formatter_class=CompactHelpFormatter,
        )
        list_parser.set_defaults(handler=self.list)

        for name, help_text, handler in (
            ("info", "Show repository details.", self.info),
            ("remove", "Remove/unlink a repository from ABR management.", self.remove),
            ("rescan", "Refresh repository metadata/catalog state, and say how many session folders in the repository the catalog does not know, with the abr backup import command that registers them.", self.rescan),
            ("verify", "Verify repository availability and integrity.", self.verify),
        ):
            description = (
                f"{help_text}\n\n"
                "Examples:\n"
                f'  abr repo {name} --name "Local-Repo-1"\n'
                f"  abr repo {name} --id <repo-id>"
            )
            parser = commands.add_parser(name, help=help_text, description=description, formatter_class=CompactHelpFormatter)
            add_name_or_id_selector(parser, name_help="Repository name", id_help="Repository ID")
            parser.set_defaults(handler=handler)

        rebuild = commands.add_parser(
            "rebuild",
            help=(
                "Register the sessions of a repository that the catalog does not hold, under the restore point, job and "
                "session IDs their manifests name, and bring back the jobs and inventories they refer to."
            ),
            description=(
                "Register the sessions of a repository that the catalog does not hold, as after the loss of the "
                "catalog database. Each restore point keeps the ID, job ID and session ID its manifest names; a point "
                "of 26.11 and earlier gets an ID derived from the repository and the session. Chains are built by job "
                "and VM, and every link is checked disk by disk.\n\n"
                "With --use-config-backup the password of a configuration backup of the repository is asked for, or "
                f"taken from {CONFIG_PASSWORD_ENV_VAR}: the newest one of this server, or the one --previous, --backup "
                "and --from-server name, as for abr system import. The restore points, sessions, jobs and "
                "inventories it recorded for the sessions still in the repository then come back from it, keys and "
                "credentials included, and only newer sessions are read from their manifests. Jobs that came back from it are disabled until you "
                "enable them. This also needs system.import, as abr system import does.\n\n"
                "A job or inventory that neither the catalog nor the configuration backup holds is recreated from the "
                "manifests: the inventory without address and credentials, the job without a schedule and disabled. "
                "Its retention deletes nothing until you enable it with abr job edit --enabled, after giving the inventory "
                "its address and credentials and the job its retention.\n\n"
                "Sessions written by another server are skipped, unless this server holds no restore points yet and "
                "goes on as that server: the one that wrote the configuration backup, or the one --adopt-server names. "
                "The rebuild writes nothing into the repository, and a second run adds only what is still missing.\n\n"
                "Examples:\n"
                '  abr repo rebuild --name "SMB-Main" --dry-run\n'
                '  abr repo rebuild --name "SMB-Main"\n'
                '  abr repo rebuild --name "S3-Offsite" --use-config-backup\n'
                "  abr repo rebuild --all --dry-run"
            ),
            formatter_class=CompactHelpFormatter,
        )
        add_name_or_id_selector(rebuild, name_help="Repository name", id_help="Repository ID")
        rebuild.add_argument("--all", action="store_true", help="Rebuild every repository, one after another")
        rebuild.add_argument("--dry-run", dest="dry_run", action="store_true", help="Say what would be registered, and change nothing")
        rebuild.add_argument(
            "--use-config-backup",
            dest="use_config_backup",
            action="store_true",
            help=f"Take what the repository's configuration backup recorded; its password is asked for, or read from {CONFIG_PASSWORD_ENV_VAR} (needs system.import)",
        )
        rebuild_which = rebuild.add_mutually_exclusive_group()
        rebuild_which.add_argument(
            "--previous",
            action="store_true",
            help="With --use-config-backup: the configuration backup before the newest one",
        )
        rebuild_which.add_argument(
            "--backup", metavar="NAME", help="With --use-config-backup: the configuration backup of this name"
        )
        rebuild.add_argument(
            "--from-server", dest="from_server", metavar="SERVER", help=f"With --use-config-backup: {FROM_SERVER_HELP}"
        )
        rebuild.add_argument(
            "--adopt-server",
            dest="adopt_server_id",
            help="A server without restore points goes on as this server ID, and takes its sessions as its own",
        )
        rebuild.set_defaults(handler=self.rebuild)

        show_jobs = commands.add_parser(
            "show-jobs",
            help="Show the job definitions a repository holds: the jobs, inventories and repositories of its server.",
            description=(
                "Show the job definitions the server writes into every repository: its jobs with their VMs, schedules "
                "and policies, its inventories and repositories, without keys, credentials or user names. abr repo "
                "rebuild gives the jobs it recreates their settings from them.\n\n"
                "Examples:\n"
                '  abr repo show-jobs --name "SMB-Main"\n'
                '  abr repo show-jobs --name "SMB-Main" --output json'
            ),
            formatter_class=CompactHelpFormatter,
        )
        add_name_or_id_selector(show_jobs, name_help="Repository name", id_help="Repository ID")
        show_jobs.set_defaults(handler=self.show_jobs)

        cleanup = commands.add_parser(
            "cleanup",
            help="Remove orphaned sessions: disk backup data that has no manifest.",
            description=(
                "Remove what an interrupted backup left in a repository: session folders that hold disk data and no "
                "manifest. They are listed first, and the removal asks before it deletes, unless --yes.\n\n"
                "A folder is removed only when it is named as a session is, holds no manifest.abrm or manifest.json, "
                "no restore point refers to it, no queued or running session writes it and nothing in it changed for "
                "a day. Nothing is removed while another server writes into the repository. A session whose manifest "
                "cannot be read is never taken for an orphan.\n\n"
                "Examples:\n"
                '  abr repo cleanup --name "SMB-Main" --orphans --dry-run\n'
                '  abr repo cleanup --name "SMB-Main" --orphans'
            ),
            formatter_class=CompactHelpFormatter,
        )
        add_name_or_id_selector(cleanup, name_help="Repository name", id_help="Repository ID")
        cleanup.add_argument("--orphans", action="store_true", required=True, help="Remove orphaned sessions")
        cleanup.add_argument("--dry-run", dest="dry_run", action="store_true", help="List them and remove nothing")
        cleanup.add_argument("--yes", action="store_true", help="Remove without asking first")
        cleanup.set_defaults(handler=self.cleanup)

        edit = commands.add_parser(
            "edit",
            help="Edit repository settings.",
            description=(
                "Edit repository settings.\n\n"
                "Examples:\n"
                '  abr repo edit --name "Local-Repo-1" --description "Primary on-prem repository"\n'
                '  abr repo edit --name "SMB-Repo" --server backup01 --share repo1 --username "CORP\\backupsvc" '
                "--password\n"
                '  abr repo edit --name "SMB-Repo" --host-user "CORP\\abr-hosts" --host-password\n'
                '  abr repo edit --name "SMB-Repo" --no-host-user\n'
                '  abr repo edit --id <repo-id> --new-name "Local-Repo-1-Renamed"\n'
                '  abr repo edit --name "Local-Repo-1" --new-disk\n'
                '  abr repo edit --name "S3-Repo" --default\n'
                '  abr repo edit --name "S3-WORM" --immutable governance --immutability-days 30\n'
                '  abr repo edit --name "S3-WORM" --immutable none'
            ),
            formatter_class=CompactHelpFormatter,
        )
        add_name_or_id_selector(edit, name_help="Repository name", id_help="Repository ID")
        edit.add_argument("--new-name", help="Updated repository name")
        edit.add_argument("--path", help="Updated folder of a local repository, or where an SMB repository's share is mounted")
        edit.add_argument(
            "--new-disk",
            dest="new_disk",
            action="store_true",
            default=None,
            help="Take the folder of a local repository as it is now, after its disk was replaced for good",
        )
        edit.add_argument("--address", help="Updated remote repository address, or an SMB repository's \\\\server\\share")
        edit.add_argument("--server", help="Updated remote repository server, or the server of an SMB repository's share")
        edit.add_argument("--share", help="Updated remote repository share/export, or an SMB repository's share")
        edit.add_argument(
            "--username",
            help="Updated repository username; for an SMB repository, the account this server opens its share with",
        )
        add_secret_argument(edit, "--password", env_var=REPO_PASSWORD_ENV_VAR, help_text="Updated repository password")
        edit_host = edit.add_mutually_exclusive_group()
        edit_host.add_argument(
            "--host-user",
            dest="host_username",
            help="SMB: give the repository a host account, which the Hyper-V hosts and Proxmox VE nodes get instead of "
            "--username, or another one; each backup session is then locked against the hosts once it is written",
        )
        edit_host.add_argument(
            "--no-host-user",
            dest="no_host_user",
            action="store_true",
            default=None,
            help="SMB: remove the host account; the hosts get the repository's account again, which may change and "
            "delete every backup: new sessions are not locked, and those already locked are no longer protected",
        )
        add_secret_argument(
            edit, "--host-password", env_var=REPO_HOST_PASSWORD_ENV_VAR, help_text="SMB: the host account's password"
        )
        edit.add_argument("--description", help="Updated repository description: free text in any script, one line")
        edit.add_argument("--bucket", help="Updated S3 bucket name")
        edit.add_argument("--prefix", help="Updated S3 key prefix")
        edit.add_argument("--region", help="Updated S3 region")
        edit.add_argument("--endpoint-url", dest="endpoint_url", help="Updated custom S3 endpoint URL")
        edit.add_argument("--access-key", dest="access_key", help="Updated S3 access key")
        add_secret_argument(edit, "--secret-key", env_var=REPO_SECRET_KEY_ENV_VAR, help_text="Updated S3 secret key")
        edit.add_argument("--profile", help="Updated AWS profile name")
        edit_path_style = edit.add_mutually_exclusive_group()
        edit_path_style.add_argument("--path-style", dest="path_style", action="store_true", default=None, help="Use path-style S3 addressing")
        edit_path_style.add_argument("--virtual-host-style", dest="path_style", action="store_false", help="Use virtual-hosted style S3 addressing")
        edit_tls = edit.add_mutually_exclusive_group()
        edit_tls.add_argument("--verify-tls", dest="verify_tls", action="store_true", default=None, help="Verify TLS certificates for S3 endpoints")
        edit_tls.add_argument("--no-verify-tls", dest="verify_tls", action="store_false", help="Disable TLS verification for S3 endpoints")
        edit.add_argument(
            "--immutable",
            choices=IMMUTABILITY_MODES,
            help="Updated S3 Object Lock mode applied to new backups (s3 repositories only)",
        )
        edit.add_argument(
            "--immutability-days",
            dest="immutability_days",
            type=int,
            help=(
                "Updated minimum days S3 Object Lock holds each new backup; the period actually "
                "written follows the job's backup cycle and is never shorter than this"
            ),
        )
        edit.add_argument(
            "--immutability-retention",
            dest="immutability_retention",
            choices=("job", "minimum"),
            help=(
                "Updated rule for the Object Lock period: run to the end of the full-backup cycle (job) "
                "or only --immutability-days counted from each backup (minimum)"
            ),
        )
        edit.add_argument(
            "--create-bucket",
            dest="create_bucket",
            action="store_true",
            default=None,
            help=(
                "Create the S3 bucket when it does not exist. Without this the repository is refused. "
                "A bucket created this way cannot hold immutable backups, because Object Lock is only "
                "settable while a bucket is being created"
            ),
        )
        edit_default = edit.add_mutually_exclusive_group()
        edit_default.add_argument(
            "--default",
            dest="default",
            action="store_true",
            default=None,
            help="Make this the default repository, where a new backup job stores when none is named",
        )
        edit_default.add_argument(
            "--no-default",
            dest="default",
            action="store_false",
            help="Stop this being the default repository (then none is)",
        )
        edit.set_defaults(handler=self.edit)

        verify_immutability = commands.add_parser(
            "verify-immutability",
            help="Validate that an S3 repository can hold immutable backups.",
            description=(
                "Validate that an S3 repository can hold immutable backups.\n\n"
                "Checks Object Lock, versioning and permissions, then proves them by writing a small locked test\n"
                "backup and confirming the storage refuses to delete it. The probe stays until its lock expires.\n\n"
                "Examples:\n"
                '  abr repo verify-immutability --name "S3-WORM"\n'
                "  abr repo verify-immutability --id <repo-id>"
            ),
            formatter_class=CompactHelpFormatter,
        )
        add_name_or_id_selector(verify_immutability, name_help="Repository name", id_help="Repository ID")
        verify_immutability.set_defaults(handler=self.verify_immutability)

        apply_immutability = commands.add_parser(
            "apply-immutability",
            help="Put stored backups under the repository's current immutability setting.",
            description=(
                "Put stored backups under the repository's current immutability setting.\n\n"
                "Applies it to every restore point already stored, counting the period from now. Object Lock\n"
                "cannot be lifted, so this cannot be undone; refusals are reported per restore point.\n\n"
                "Examples:\n"
                '  abr repo apply-immutability --name "S3-WORM"\n'
                "  abr repo apply-immutability --id <repo-id>"
            ),
            formatter_class=CompactHelpFormatter,
        )
        add_name_or_id_selector(apply_immutability, name_help="Repository name", id_help="Repository ID")
        apply_immutability.set_defaults(handler=self.apply_immutability)

    @staticmethod
    def _resolve(deps: CommandDependencies, args: argparse.Namespace) -> dict[str, object]:
        return deps.context.api_client.get("api/v1/repositories", params={"name": getattr(args, "name", None), "id": getattr(args, "id", None)})

    @staticmethod
    def _resolve_id(deps: CommandDependencies, args: argparse.Namespace) -> str:
        if getattr(args, "id", None):
            if getattr(args, "name", None):
                items = deps.context.api_client.get("api/v1/repositories").get("items", [])
                matches = [item for item in items if str(item.get("name") or "").lower() == str(args.name).lower()]
                if not matches or str(matches[0].get("id")) != str(args.id):
                    raise ValueError("Repository selector mismatch: --name and --id refer to different records")
            return str(args.id)
        if not getattr(args, "name", None):
            raise ValueError("Repository selection requires --name or --id")
        items = deps.context.api_client.get("api/v1/repositories").get("items", [])
        matches = [item for item in items if str(item.get("name") or "").lower() == str(args.name).lower()]
        if not matches:
            raise ValueError(f"Repository not found: {args.name}")
        if len(matches) > 1:
            raise ValueError(f"Multiple repositories matched name: {args.name}")
        return str(matches[0]["id"])

    def create(self, args: argparse.Namespace) -> int:
        deps = CommandDependencies(args)
        repo_type = str(args.type or "").lower()
        args.password = resolve_secret(
            getattr(args, "password", None),
            env_var=REPO_PASSWORD_ENV_VAR,
            prompt="Repository password",
            needed=repo_type == "smb" and bool(getattr(args, "username", None)),
        )
        args.host_password = resolve_secret(
            getattr(args, "host_password", None),
            env_var=REPO_HOST_PASSWORD_ENV_VAR,
            prompt="Host account password",
            needed=repo_type == "smb" and bool(getattr(args, "host_username", None)),
        )
        args.secret_key = resolve_secret(
            getattr(args, "secret_key", None),
            env_var=REPO_SECRET_KEY_ENV_VAR,
            prompt="S3 secret key",
            needed=repo_type == "s3" and bool(str(getattr(args, "access_key", None) or "").strip()),
        )
        _validate_create_args(args)
        payload = {
            "name": args.name,
            "type": args.type,
            "path": args.path,
            "server": args.server,
            "share": args.share,
            "username": args.username,
            "password": args.password,
            "description": args.description,
        }
        if getattr(args, "host_username", None):
            payload["host_username"] = args.host_username
            payload["host_password"] = args.host_password
        payload.update({k: v for k, v in _parse_remote_address(args.type, args.address).items() if payload.get(k) in {None, ""}})
        if getattr(args, "shared", None) is False:
            payload["shared"] = False
        if getattr(args, "force", False):
            payload["force"] = True
        if args.type == "s3":
            payload["s3"] = _build_s3_payload(args)
            if getattr(args, "create_bucket", None):
                payload["create_bucket"] = True
        if args.type == "s3":
            immutability = _configures_immutability(args)
            result = run_with_elapsed_indicator(
                lambda: deps.context.api_client.post(
                    "api/v1/repositories",
                    json=payload,
                    timeout=(
                        IMMUTABILITY_VALIDATION_TIMEOUT_SECONDS
                        if immutability
                        else STORAGE_VALIDATION_TIMEOUT_SECONDS
                    ),
                ),
                label=(
                    "Validating repository immutability"
                    if immutability
                    else "Validating repository storage"
                ),
            )
        elif repo_type == "local" and payload.get("shared") is not False:
            # Sharing the new folder runs smbpasswd and a Samba reload through the shares broker.
            result = deps.context.api_client.post(
                "api/v1/repositories", json=payload, timeout=DEFAULT_REPOSITORY_TIMEOUT_SECONDS
            )
        else:
            result = run_with_elapsed_indicator(
                lambda: deps.context.api_client.post(
                    "api/v1/repositories", json=payload, timeout=STORAGE_VALIDATION_TIMEOUT_SECONDS
                ),
                label="Validating repository storage",
            )
        deps.context.print_output(result, [("id", "ID"), ("name", "NAME"), ("type", "TYPE"), ("path", "PATH"), ("status", "STATUS")])
        _print_repository_warnings(result)
        if isinstance(result, dict) and isinstance(result.get("found"), dict):
            print(f"Note: {result['found'].get('summary')}", file=sys.stderr)
        _print_immutability_effect(result)
        if isinstance(result, dict) and result.get("support_hyperv"):
            share = f"\\\\{result.get('server')}\\{result.get('share')}"
            print(f"{result.get('name')} is shared as {share}, account {result.get('username')}.", file=sys.stderr)
        return 0

    def share_show(self, args: argparse.Namespace) -> int:
        deps = CommandDependencies(args)
        deps.context.print_output(deps.context.api_client.get("api/v1/repositories/shares"), SHARE_COLUMNS)
        return 0

    def share_add(self, args: argparse.Namespace) -> int:
        deps = CommandDependencies(args)
        result = deps.context.api_client.post(
            f"api/v1/repositories/{self._resolve_id(deps, args)}/share", timeout=DEFAULT_REPOSITORY_TIMEOUT_SECONDS
        )
        deps.context.print_output(result, SHARE_COLUMNS)
        print(f"{result.get('name')} is shared as {result.get('network_path')}, account {result.get('username')}.", file=sys.stderr)
        return 0

    def share_del(self, args: argparse.Namespace) -> int:
        deps = CommandDependencies(args)
        result = deps.context.api_client.delete(
            f"api/v1/repositories/{self._resolve_id(deps, args)}/share", timeout=DEFAULT_REPOSITORY_TIMEOUT_SECONDS
        )
        deps.context.print_output(result, SHARE_COLUMNS)
        print(f"{result.get('name')} is not shared any more; its backups stay.", file=sys.stderr)
        return 0

    def share_check(self, args: argparse.Namespace) -> int:
        deps = CommandDependencies(args)
        result = deps.context.api_client.post(
            f"api/v1/repositories/{self._resolve_id(deps, args)}/share/check", timeout=DEFAULT_REPOSITORY_TIMEOUT_SECONDS
        )
        deps.context.print_output(result, [*SHARE_COLUMNS, ("message", "RESULT")])
        return 0

    def share_protect(self, args: argparse.Namespace) -> int:
        deps = CommandDependencies(args)
        repository_id = self._resolve_id(deps, args)
        protected = args.state == "on"
        result = run_with_elapsed_indicator(
            lambda: deps.context.api_client.put(
                f"api/v1/repositories/{repository_id}/share/protection",
                json={"protected": protected},
                timeout=STORAGE_VALIDATION_TIMEOUT_SECONDS,
            ),
            label="Protecting the share" if protected else "Moving the share out of the protected mode",
        )
        deps.context.print_output(result, SHARE_COLUMNS)
        if isinstance(result, dict):
            if result.get("message"):
                print(result["message"], file=sys.stderr)
            for warning in result.get("warnings") or []:
                print(f"Warning: {warning}", file=sys.stderr)
        return 0

    def list(self, args: argparse.Namespace) -> int:
        deps = CommandDependencies(args)
        payload = deps.context.api_client.get("api/v1/repositories")
        deps.context.print_output(
            payload,
            [("id", "ID"), ("name", "NAME"), ("type", "TYPE"), ("path", "PATH"), ("default", "DEFAULT"), ("status", "STATUS")],
        )
        return 0

    def info(self, args: argparse.Namespace) -> int:
        deps = CommandDependencies(args)
        deps.context.print_output(deps.context.api_client.get(f"api/v1/repositories/{self._resolve_id(deps, args)}"))
        return 0

    def edit(self, args: argparse.Namespace) -> int:
        deps = CommandDependencies(args)
        repo_id = self._resolve_id(deps, args)
        current = deps.context.api_client.get(f"api/v1/repositories/{repo_id}")
        args.password = resolve_secret(
            getattr(args, "password", None), env_var=REPO_PASSWORD_ENV_VAR, prompt="Repository password"
        )
        args.host_password = resolve_secret(
            getattr(args, "host_password", None),
            env_var=REPO_HOST_PASSWORD_ENV_VAR,
            prompt="Host account password",
            needed=bool(getattr(args, "host_username", None)),
        )
        args.secret_key = resolve_secret(
            getattr(args, "secret_key", None), env_var=REPO_SECRET_KEY_ENV_VAR, prompt="S3 secret key"
        )
        _validate_edit_args(current, args)
        payload = {key: value for key, value in {
            "name": args.new_name,
            "path": args.path,
            "server": args.server,
            "share": args.share,
            "username": args.username,
            "password": args.password,
            "description": args.description,
            "default": getattr(args, "default", None),
            "new_disk": getattr(args, "new_disk", None),
            "host_username": "" if getattr(args, "no_host_user", None) else getattr(args, "host_username", None),
            "host_password": getattr(args, "host_password", None),
        }.items() if value is not None}
        if args.address:
            payload.update(_parse_remote_address(str(current.get("type") or ""), args.address))
        if str(current.get("type") or "").lower() == "s3":
            s3_payload = _build_s3_payload(args)
            if s3_payload:
                payload["s3"] = s3_payload
            if getattr(args, "create_bucket", None):
                payload["create_bucket"] = True
        changes_connection = any(key != "description" for key in payload.get("s3") or {})
        if str(current.get("type") or "").lower() == "smb":
            changes_connection = any(key in payload for key in SMB_CONNECTION_FIELDS)
        if _configures_immutability(args) or (changes_connection and _current_immutability(current)[0] != "none"):
            result = run_with_elapsed_indicator(
                lambda: deps.context.api_client.patch(
                    f"api/v1/repositories/{repo_id}", json=payload, timeout=IMMUTABILITY_VALIDATION_TIMEOUT_SECONDS
                ),
                label="Validating repository immutability",
            )
        elif changes_connection:
            result = run_with_elapsed_indicator(
                lambda: deps.context.api_client.patch(
                    f"api/v1/repositories/{repo_id}", json=payload, timeout=STORAGE_VALIDATION_TIMEOUT_SECONDS
                ),
                label="Validating repository storage",
            )
        else:
            result = deps.context.api_client.patch(f"api/v1/repositories/{repo_id}", json=payload)
        deps.context.print_output(result, [("id", "ID"), ("name", "NAME"), ("type", "TYPE"), ("path", "PATH"), ("status", "STATUS")])
        _print_repository_warnings(result)
        _print_immutability_effect(result)
        return 0

    def remove(self, args: argparse.Namespace) -> int:
        deps = CommandDependencies(args)
        deps.context.print_output(deps.context.api_client.delete(f"api/v1/repositories/{self._resolve_id(deps, args)}"), [("id", "ID"), ("removed", "REMOVED")])
        return 0

    def rescan(self, args: argparse.Namespace) -> int:
        deps = CommandDependencies(args)
        path = f"api/v1/repositories/{self._resolve_id(deps, args)}/rescan"
        result = run_with_elapsed_indicator(
            lambda: deps.context.api_client.post(path, timeout=REBUILD_TIMEOUT_SECONDS), label="Rescanning repository"
        )
        deps.context.print_output(result, [("id", "ID"), ("name", "NAME"), ("status", "STATUS"), ("last_scan_at", "LAST SCAN")])
        _print_repository_warnings(result)
        _print_manifest_outcomes(result)
        if isinstance(result, dict) and result.get("import_hint"):
            print(f"Note: {result['import_hint']}", file=sys.stderr)
        return 0

    def rebuild(self, args: argparse.Namespace) -> int:
        deps = CommandDependencies(args)
        if (args.previous or args.backup or args.from_server) and not args.use_config_backup:
            raise CliStructuredError(
                code="invalid_argument",
                message="--previous, --backup and --from-server go with --use-config-backup",
                exit_code=INVALID_USAGE,
            )
        if args.all and (getattr(args, "name", None) or getattr(args, "id", None)):
            raise CliStructuredError(
                code="invalid_argument", message="Name one repository with --name or --id, or all with --all", exit_code=INVALID_USAGE
            )
        if args.all:
            repositories = [
                (str(item.get("id")), str(item.get("name") or item.get("id")))
                for item in deps.context.api_client.get("api/v1/repositories").get("items", [])
            ]
        else:
            repository_id = self._resolve_id(deps, args)
            repositories = [(repository_id, str(getattr(args, "name", None) or repository_id))]
        payload: dict = {"dry_run": bool(args.dry_run)}
        if args.use_config_backup:
            payload["config_backup_password"] = os.environ.get(CONFIG_PASSWORD_ENV_VAR) or _read_config_password()
            payload["config_backup"] = args.backup or ("previous" if args.previous else "current")
            if args.from_server:
                payload["from_server"] = args.from_server
        if args.adopt_server_id:
            payload["adopt_server_id"] = args.adopt_server_id
        status = 0
        failed: list[str] = []
        failure = 0
        for repository_id, label in repositories:
            try:
                result = run_with_elapsed_indicator(
                    lambda repository_id=repository_id: deps.context.api_client.post(
                        f"api/v1/repositories/{repository_id}/rebuild", json=payload, timeout=REBUILD_TIMEOUT_SECONDS
                    ),
                    label=f"{'Checking' if args.dry_run else 'Rebuilding'} repository {label}",
                )
            except requests.HTTPError as exc:
                if not args.all or exc.response is None or exc.response.status_code in {401, 403}:
                    raise
                error = cli_error_from_response(exc.response, str(exc)) or _unparsed_error(exc)
                error.details = {**error.details, "repository_id": repository_id, "repository_name": label}
                failed.append(label)
                failure = failure or error.exit_code
                if deps.context.output != "table":
                    print(error.to_json(), file=sys.stderr)
                else:
                    print(
                        f"Error: Repository {label} was not {'checked' if args.dry_run else 'rebuilt'}: {error.message}",
                        file=sys.stderr,
                    )
                continue
            if result.get("classes", {}).get("unreadable") or result.get("broken_links"):
                status = INVALID_STATE
            if deps.context.output != "table":
                deps.context.print_output(result, [("repository_name", "REPOSITORY")])
                continue
            _print_rebuild_report(result)
        if failed and deps.context.output == "table":
            verb = "checked" if args.dry_run else "rebuilt"
            print(
                f"{verb.capitalize()} {len(repositories) - len(failed)} of {len(repositories)} repositories; "
                f"not {verb}: {', '.join(failed)}",
                file=sys.stderr,
            )
        return failure or status

    def cleanup(self, args: argparse.Namespace) -> int:
        deps = CommandDependencies(args)
        path = f"api/v1/repositories/{self._resolve_id(deps, args)}/cleanup"

        def post(payload: dict) -> dict:
            return run_with_elapsed_indicator(
                lambda: deps.context.api_client.post(path, json=payload, timeout=REBUILD_TIMEOUT_SECONDS),
                label="Looking for orphaned sessions" if payload["dry_run"] else "Removing orphaned sessions",
            )

        found = post({"orphans": True, "dry_run": True})
        orphans = found.get("orphans") or []
        if args.dry_run or not orphans:
            self._print_cleanup(deps, found)
            return 0
        if not args.yes:
            _print_orphans(found)
            question = f"Remove {len(orphans)} orphaned session folder(s) for good?"
            if not sys.stdin.isatty():
                raise CliStructuredError(
                    code="confirmation_required",
                    message=f"{question} There is no terminal to ask in: add --yes to remove without asking",
                    exit_code=INVALID_USAGE,
                )
            try:
                answer = input(f"{question} [y/N] ")
            except EOFError:
                answer = ""
            if answer.strip().lower() not in ("y", "yes"):
                raise CliStructuredError(code="cancelled", message="Nothing was removed", exit_code=INVALID_USAGE)
        result = post({"orphans": True, "dry_run": False, "sessions": [item["session"] for item in orphans]})
        self._print_cleanup(deps, result)
        return INVALID_STATE if result.get("failed") else 0

    @staticmethod
    def _print_cleanup(deps: CommandDependencies, result: dict) -> None:
        if deps.context.output != "table":
            deps.context.print_output(result, [("repository_name", "REPOSITORY")])
            return
        if result.get("dry_run"):
            _print_orphans(result)
            return
        print(f"Removed {len(result.get('removed') or [])} orphaned session folder(s)")
        for item in result.get("failed") or []:
            print(f"Not removed: {item.get('session')}: {item.get('message')}", file=sys.stderr)

    def show_jobs(self, args: argparse.Namespace) -> int:
        deps = CommandDependencies(args)
        repository_id = self._resolve_id(deps, args)
        result = run_with_elapsed_indicator(
            lambda: deps.context.api_client.get(f"api/v1/repositories/{repository_id}/job-definitions"),
            label="Reading the job definitions",
        )
        if deps.context.output != "table":
            deps.context.print_output(result, [("repository_name", "REPOSITORY")])
            return 0
        _print_job_definitions(result)
        return 0

    def verify(self, args: argparse.Namespace) -> int:
        deps = CommandDependencies(args)
        repository_id = self._resolve_id(deps, args)
        result = run_with_elapsed_indicator(
            lambda: deps.context.api_client.post(f"api/v1/repositories/{repository_id}/verify", timeout=21600),
            label="Verifying repository",
        )
        deps.context.print_output(result, [("id", "ID"), ("name", "NAME"), ("status", "STATUS"), ("message", "MESSAGE")])
        _print_repository_warnings(result)
        _print_manifest_outcomes(result)
        if isinstance(result, dict) and result.get("status") == "error":
            return INVALID_STATE
        return 0

    def apply_immutability(self, args: argparse.Namespace) -> int:
        deps = CommandDependencies(args)
        repository_id = self._resolve_id(deps, args)
        result = run_with_elapsed_indicator(
            lambda: deps.context.api_client.post(
                f"api/v1/repositories/{repository_id}/apply-immutability",
                timeout=IMMUTABILITY_VALIDATION_TIMEOUT_SECONDS,
            ),
            label="Applying immutability to stored backups",
        )
        deps.context.print_output(
            result,
            [
                ("id", "ID"),
                ("name", "NAME"),
                ("status", "STATUS"),
                ("updated_restore_points", "UPDATED"),
                ("failed_restore_points", "FAILED"),
                ("message", "MESSAGE"),
            ],
        )
        if isinstance(result, dict):
            for failure in result.get("failures") or []:
                print(
                    f"  {failure.get('restore_point_id')} / {failure.get('backup_name')}: {failure.get('message')}",
                    file=sys.stderr,
                )
            if result.get("status") == "error":
                return INVALID_STATE
        return 0

    def verify_immutability(self, args: argparse.Namespace) -> int:
        deps = CommandDependencies(args)
        repository_id = self._resolve_id(deps, args)
        result = run_with_elapsed_indicator(
            lambda: deps.context.api_client.post(
                f"api/v1/repositories/{repository_id}/verify-immutability", timeout=21600
            ),
            label="Validating repository immutability",
        )
        deps.context.print_output(result, [("id", "ID"), ("name", "NAME"), ("status", "STATUS"), ("message", "MESSAGE")])
        _print_immutability_checks(result)
        _print_immutability_effect(result)
        if isinstance(result, dict) and result.get("status") == "error":
            return INVALID_STATE
        return 0
