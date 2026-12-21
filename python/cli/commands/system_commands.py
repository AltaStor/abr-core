# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import os
import sys

from ..compact_help_formatter import CompactHelpFormatter
from ..errors import CliStructuredError
from ..exit_codes import INVALID_STATE, INVALID_USAGE
from ..models.views import human_size
from ..parsing.secret_arguments import confirms, read_secret
from .base import CommandDependencies

PASSWORD_ENV_VAR = "ABR_EXPORT_PASSWORD"
# The names of the configuration backups in the root of a repository, as the server stores them
CONFIG_BACKUP_NAME = "abr-config-backup"
PREVIOUS_CONFIG_BACKUP_NAME = "abr-config-backup-previous"
CATALOG_TABLE_LABELS = {
    "hypervisors": "inventories",
}


def _read_password(prompt: str) -> str:
    try:
        return read_secret(prompt)
    except EOFError as exc:
        raise CliStructuredError(
            code="invalid_argument",
            message=f"No password provided; set {PASSWORD_ENV_VAR} or run interactively",
            exit_code=INVALID_USAGE,
        ) from exc


def _label_counts(counts: dict) -> str:
    return ", ".join(
        f"{CATALOG_TABLE_LABELS.get(name, name)}={count}"
        for name, count in counts.items()
    )


class SystemCommands:
    def __init__(
        self, *, product_name: str, cli_version: str, default_base_url: str
    ) -> None:
        self.product_name = product_name
        self.cli_version = cli_version
        self.default_base_url = default_base_url

    def register(self, registry) -> None:
        group = registry.add_parser(
            "system", help="System information", description="System commands", formatter_class=CompactHelpFormatter
        )
        commands = group.add_subparsers(dest="system_command", required=True)
        version = commands.add_parser(
            "version",
            help="Show installed product version.",
            description="Show installed product version.\n\nExamples:\n  abr system version",
            formatter_class=CompactHelpFormatter,
        )
        version.set_defaults(handler=self.version)
        health = commands.add_parser(
            "health",
            help="Show component health.",
            description="Show component health status.\n\nExamples:\n  abr system health",
            formatter_class=CompactHelpFormatter,
        )
        health.set_defaults(handler=self.health)

        clock = commands.add_parser(
            "clock",
            help="Show or confirm the server clock that retention measures from.",
            description=(
                "Retention deletes nothing after the server clock jumps forward by more than "
                "BACKUPSERVER_CLOCK_JUMP_HOURS, while running or between two runs, until an "
                "Administrator confirms the time is right."
            ),
            formatter_class=CompactHelpFormatter,
        )
        clock_commands = clock.add_subparsers(dest="clock_command", required=True)
        clock_show = clock_commands.add_parser(
            "show",
            help="Show the server time and whether retention is blocked by a clock jump.",
            description=(
                "Show the server time, the last time it was known to be right, and whether retention is "
                "blocked by a forward clock jump. Exits with 4 while it is blocked.\n\n"
                "Examples:\n  abr system clock show"
            ),
            formatter_class=CompactHelpFormatter,
        )
        clock_show.set_defaults(handler=self.clock_show)
        clock_confirm = clock_commands.add_parser(
            "confirm",
            help="Confirm the server time is right so retention deletes expired restore points again.",
            description=(
                "Confirm the current server time is right. Retention takes the restore points' age from it "
                "again, so expired points go on its next pass. Check the time first: a point removed on a "
                "wrong clock cannot be brought back.\n\n"
                "Examples:\n  abr system clock confirm"
            ),
            formatter_class=CompactHelpFormatter,
        )
        clock_confirm.set_defaults(handler=self.clock_confirm)

        export = commands.add_parser(
            "export",
            help="Export DB catalog + configuration to an encrypted archive, a file or a repository",
            description=(
                "Export the server's state (backups, repositories, inventories, jobs, settings) to a single AES-256-encrypted archive. The server "
                f"performs the encryption; set {PASSWORD_ENV_VAR} to script this "
                "non-interactively, or omit it to be prompted.\n\n"
                "With --file the archive is written to a file of this machine. With --repo or --repo-id the server "
                f"stores it in the root of the repository as {CONFIG_BACKUP_NAME}, keeping the copy it replaces as "
                f"{PREVIOUS_CONFIG_BACKUP_NAME}, so the repository holds the current and the previous configuration "
                "backup; abr job create-config-backup does the same on a schedule\n\n"
                "Examples:\n"
                "  abr system export --file /var/backups/altastor-export.enc\n"
                '  abr system export --repo "SMB-Main"'
            ),
            formatter_class=CompactHelpFormatter,
        )
        export_target = export.add_mutually_exclusive_group(required=True)
        export_target.add_argument("--file", help="Path to write the encrypted export archive to")
        export_target.add_argument("--repo", help="Store the archive in the root of this repository, by name")
        export_target.add_argument("--repo-id", dest="repo_id", help="The same, the repository by ID")
        export.set_defaults(handler=self.export)

        import_cmd = commands.add_parser(
            "import",
            help="Import an encrypted archive created by 'abr system export', from a file or a repository",
            description=(
                "Restore DB catalog + configuration onto this (normally freshly installed) server.\n\n"
                "With --repo or --repo-id it imports the configuration backup stored in the root of the repository, "
                "the current one or with --previous the one before it. On a server whose catalog was lost, add the "
                "repository first (abr repo add); its record gives way to the restored record of the same location\n\n"
                "Examples:\n"
                "  abr system import --file /var/backups/altastor-export.enc\n"
                '  abr system import --repo "SMB-Main"\n'
                '  abr system import --repo "SMB-Main" --previous'
            ),
            formatter_class=CompactHelpFormatter,
        )
        import_source = import_cmd.add_mutually_exclusive_group(required=True)
        import_source.add_argument("--file", help="Path to the encrypted export archive")
        import_source.add_argument("--repo", help="Import the configuration backup of this repository, by name")
        import_source.add_argument("--repo-id", dest="repo_id", help="The same, the repository by ID")
        import_cmd.add_argument(
            "--previous",
            action="store_true",
            help="With --repo or --repo-id: the previous configuration backup instead of the current one",
        )
        import_cmd.set_defaults(handler=self.import_)

        config_backups = commands.add_parser(
            "config-backups",
            help="List the configuration backups in the root of a repository",
            description=(
                f"List the configuration backups a repository holds, {CONFIG_BACKUP_NAME} and "
                f"{PREVIOUS_CONFIG_BACKUP_NAME}: when and by which server each was written, and what it holds. "
                "No password is needed\n\n"
                "Examples:\n"
                '  abr system config-backups --repo "SMB-Main"'
            ),
            formatter_class=CompactHelpFormatter,
        )
        config_backup_repo = config_backups.add_mutually_exclusive_group(required=True)
        config_backup_repo.add_argument("--repo", help="Repository name")
        config_backup_repo.add_argument("--repo-id", dest="repo_id", help="Repository ID")
        config_backups.set_defaults(handler=self.config_backups)

        support_bundle = commands.add_parser(
            "get-support-bundle",
            help="Collect log files, configuration, and system info into a ZIP archive.",
            description=(
                "Collect application log files, sanitized configuration, and system "
                "information into a local ZIP support bundle for troubleshooting.\n\n"
                "Examples:\n"
                "  abr system get-support-bundle\n"
                "  abr system get-support-bundle --file /tmp/support-bundle.zip"
            ),
            formatter_class=CompactHelpFormatter,
        )
        support_bundle.add_argument(
            "--file",
            help=(
                "Path to write the support bundle ZIP to (default: "
                "support-bundle-<timestamp>.zip in the current directory, or in "
                "your home directory when the current one is not writable)"
            ),
        )
        support_bundle.set_defaults(handler=self.get_support_bundle)

    def version(self, args) -> int:
        deps = CommandDependencies(args)
        deps.context.print_output(deps.context.api_client.get("api/v1/system/version"))
        return 0

    def health(self, args) -> int:
        deps = CommandDependencies(args)
        payload = deps.context.api_client.get("api/v1/system/health")
        deps.context.print_output(
            payload,
            [("status", "STATUS"), ("components", "COMPONENTS")],
        )
        if isinstance(payload, dict) and payload.get("status") not in (None, "ok"):
            return INVALID_STATE
        return 0

    def clock_show(self, args) -> int:
        deps = CommandDependencies(args)
        payload = deps.context.api_client.get("api/v1/system/clock")
        deps.context.print_output(payload)
        if isinstance(payload, dict) and payload.get("blocked"):
            return INVALID_STATE
        return 0

    def clock_confirm(self, args) -> int:
        deps = CommandDependencies(args)
        payload = deps.context.api_client.post("api/v1/system/clock/confirm")
        if deps.context.output == "table" and isinstance(payload, dict):
            if payload.get("was_blocked"):
                print(f"Server time {payload.get('server_time')} confirmed; retention deletes expired restore points again.")
            else:
                print(f"Server time {payload.get('server_time')} confirmed; retention was not blocked.")
            return 0
        deps.context.print_output(payload)
        return 0

    def export(self, args) -> int:
        deps = CommandDependencies(args)

        password = os.environ.get(PASSWORD_ENV_VAR) or self._prompt_new_password()
        if args.file:
            result = deps.system.export_catalog(file=args.file, password=password)
        else:
            result = deps.system.export_catalog_to_repository(
                repo=args.repo, repo_id=args.repo_id, password=password
            )

        counts = result.get("manifest", {}).get("counts", {})
        configuration_keys = result.get("manifest", {}).get("configuration_keys", [])

        if args.file:
            print(f"Wrote encrypted export to {result['file']}")
        else:
            stored = result.get("config_backup") or {}
            print(
                f"Stored the configuration backup in repository {stored.get('repository_name')} as "
                f"{stored.get('location')} ({human_size(stored.get('size_bytes'))})"
            )
            if stored.get("previous_kept"):
                print(f"The copy it replaced is kept as {stored.get('previous_location')}")
            lock = stored.get("object_lock") or {}
            if lock:
                print(f"Both are held under Object Lock ({lock.get('mode')}) until {lock.get('held_until')}")
            for warning in result.get("warnings") or []:
                print(f"Warning: {warning}", file=sys.stderr)
        if counts:
            print("Included: " + _label_counts(counts))

        if configuration_keys:
            print(
                f"Included server configuration ({len(configuration_keys)} settings): "
                + ", ".join(configuration_keys)
            )

        print(
            "Keep this password safe and separate from the archive: it protects "
            "repository/inventory credentials and server configuration stored in the export. "
            "It CAN`T be recovered"
        )
        return 0

    def import_(self, args) -> int:
        deps = CommandDependencies(args)
        if getattr(args, "previous", False) and args.file:
            raise CliStructuredError(
                code="invalid_argument",
                message="--previous applies to a configuration backup of a repository (--repo or --repo-id)",
                exit_code=INVALID_USAGE,
            )
        password = os.environ.get(PASSWORD_ENV_VAR) or _read_password(
            "Export archive password: "
        )

        if args.file:
            try:
                result = deps.system.import_catalog(file=args.file, password=password)
            except FileNotFoundError:
                print(f"No such file: {args.file}", file=sys.stderr)
                return 1
        else:
            result = deps.system.import_catalog_from_repository(
                repo=args.repo,
                repo_id=args.repo_id,
                password=password,
                which="previous" if args.previous else "current",
            )
            restored_copy = result.get("config_backup") or {}
            print(
                f"Restoring the {restored_copy.get('copy')} configuration backup {restored_copy.get('location')}, "
                f"written {restored_copy.get('created_at')} by server {restored_copy.get('server_id')} "
                f"({restored_copy.get('product_version')})"
            )
            if restored_copy.get("read_through_repository_replaced_by"):
                print(
                    "The repository record added to read it gave way to the restored record of the same location, "
                    f"{restored_copy.get('read_through_repository_replaced_by')}"
                )

        restored = result.get("restored", {})

        print("Import complete. Restored: " + _label_counts(restored))

        replaced_users = result.get("replaced_users") or []
        if replaced_users:
            print(
                f"User(s) {', '.join(replaced_users)} on this server were replaced by the ones from the export, "
                "and their sessions ended: log in again with the password they had on the exported server"
            )

        sessions_kept = result.get("sessions_kept") or []
        if sessions_kept:
            print(
                f"{len(sessions_kept)} session(s) the export holds as queued, running or stopping are left as this "
                f"server has them: {', '.join(sessions_kept)}"
            )
        sessions_ended = result.get("sessions_ended") or []
        if sessions_ended:
            print(
                f"{len(sessions_ended)} session(s) the export holds as queued, running or stopping are not on this "
                f"server and were recorded as ended: {', '.join(sessions_ended)}"
            )

        recovered_configuration_file = result.get("recovered_configuration_file")
        if recovered_configuration_file:
            print(
                f"Recovered server configuration written to {recovered_configuration_file}. "
                "This is NOT applied automatically: review it (storage paths and ports may "
                "differ on this host) and merge what's appropriate into "
                "/etc/altastor-backup/server.conf, then restart the service. Secret settings were not "
                "exported and are left as comments"
            )

        print(
            "Next: run `abr repo verify` for each repository, then `abr restore list` to confirm restore points are visible"
        )
        return 0

    def config_backups(self, args) -> int:
        deps = CommandDependencies(args)
        params = {"repo": args.repo} if args.repo else {"repo_id": args.repo_id}
        payload = deps.context.api_client.get("api/v1/system/config-backups", params=params)
        if deps.context.output != "table":
            deps.context.print_output(payload)
            return 0
        copies = payload.get("copies") or []
        if not copies:
            print(f"Repository {payload.get('repository_name')} holds no configuration backup")
            return 0
        rows = [
            {
                "copy": item.get("copy"),
                "created_at": item.get("created_at") or item.get("error"),
                "server_id": item.get("server_id"),
                "product_version": item.get("product_version"),
                "size": human_size(item.get("size_bytes")) if item.get("size_bytes") else None,
                "holds": _label_counts(item.get("counts") or {}) if item.get("counts") else None,
            }
            for item in copies
        ]
        deps.context.print_output(
            {"items": rows},
            [
                ("copy", "COPY"),
                ("created_at", "WRITTEN"),
                ("server_id", "SERVER"),
                ("product_version", "VERSION"),
                ("size", "SIZE"),
                ("holds", "HOLDS"),
            ],
        )
        return 0

    def get_support_bundle(self, args) -> int:
        deps = CommandDependencies(args)
        result = deps.system.get_support_bundle(file=args.file)
        manifest = result.get("manifest", {})

        summary = f"Wrote support bundle to {result['file']}"
        details = [
            part
            for part in (
                human_size(result.get("size_bytes")) if result.get("size_bytes") else None,
                f"{len(manifest.get('files') or [])} files" if manifest.get("files") else None,
            )
            if part
        ]
        if details:
            summary += f" ({', '.join(details)})"
        print(summary)

        for warning in manifest.get("warnings") or []:
            print(f"Warning: {warning}", file=sys.stderr)

        return 0

    def _prompt_new_password(self) -> str:
        return prompt_new_export_password()


def prompt_new_export_password() -> str:
    """Ask for a new password of an export or a configuration backup, twice."""
    while True:
        password = _read_password("Set export password: ")
        if len(password) < 8:
            print("Password must be at least 8 characters", file=sys.stderr)
            continue

        try:
            matched = confirms("Confirm export password: ", password)
        except EOFError as exc:
            raise CliStructuredError(
                code="invalid_argument",
                message=f"No password provided; set {PASSWORD_ENV_VAR} or run interactively",
                exit_code=INVALID_USAGE,
            ) from exc

        if not matched:
            print("Passwords didn`t match", file=sys.stderr)
            continue

        return password
