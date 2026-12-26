# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import sys
from datetime import datetime, timezone

from ..compact_help_formatter import CompactHelpFormatter
from ..errors import CliStructuredError
from ..exit_codes import INVALID_USAGE
from .base import CommandDependencies

VSPHERE_PATH = "api/v1/system/vsphere"
RECYCLE_BIN_PATH = "api/v1/system/recycle-bin"
HISTORY_PATH = "api/v1/system/history"
HISTORY_OPTIONS = (
    ("sessions_keep_days", "session_days"),
    ("sessions_keep_count", "session_count"),
    ("audit_keep_days", "audit_days"),
    ("audit_keep_count", "audit_count"),
)
HISTORY_COLUMNS = [
    ("history", "HISTORY"),
    ("keep_days", "KEEP DAYS"),
    ("keep_count", "KEEP COUNT"),
    ("records", "RECORDS"),
    ("oldest_at", "OLDEST"),
    ("last_sweep_at", "LAST CLEAN-UP"),
    ("last_removed", "LAST REMOVED"),
]
HISTORY_LIMITS = (
    "Defaults: sessions 90 days or 10,000 sessions, audit records 365 days or 500,000 records. A record is removed "
    "when it breaks either limit of its kind; 0 turns a limit off. Sessions take 0 or 7-3650 days and 0 or "
    "1,000-100,000 sessions, and keep at least one limit, or their history would grow without end. Audit records take "
    "0 or 30-3650 days and 0 or 10,000-10,000,000 records; both 0 keeps the audit log for good."
)
LIB64_NOTE = (
    "A VMware VDDK library must stay in the lib64 folder of its bundle: its transport plugins are found only "
    "through that folder."
)


class SettingsCommands:
    """Server-wide settings: abr settings vsphere|recycle-bin|history show|set."""

    def register(self, registry) -> None:
        group = registry.add_parser(
            "settings",
            help="Server-wide settings",
            description="Server-wide settings commands",
            formatter_class=CompactHelpFormatter,
        )
        commands = group.add_subparsers(dest="settings_command", required=True)
        vsphere = commands.add_parser(
            "vsphere",
            help="Show or change the server-wide vSphere API and VDDK library.",
            description=(
                "Every vSphere hypervisor (inventory) without its own API or VDDK library uses these; inventory "
                "add/edit --api and --vddk-lib set its own. Sessions keep what they started with."
            ),
            formatter_class=CompactHelpFormatter,
        )
        vsphere_commands = vsphere.add_subparsers(dest="vsphere_command", required=True)
        show = vsphere_commands.add_parser(
            "show",
            help="Show the server-wide vSphere API and VDDK library.",
            description=(
                "Show the server-wide API and VDDK library, the VDDK directory a library left at its default "
                "follows, the file the library resolves to, whether this server can use each API, and which "
                "vSphere hypervisors have their own values. abr inventory info shows a hypervisor's own values, "
                "the values in effect and where each comes from.\n\n"
                "Examples:\n  abr settings vsphere show"
            ),
            formatter_class=CompactHelpFormatter,
        )
        show.set_defaults(handler=self.vsphere_show)
        set_parser = vsphere_commands.add_parser(
            "set",
            help="Change the server-wide vSphere API and VDDK library.",
            description=(
                "Change the server-wide API and VDDK library. The library is checked on the backup server: a full "
                "path to a readable file that exports VixDiskLib_InitEx. Options left out keep their value; at "
                "least one is needed. A new server starts on vddk with the LibreVDDK library when it is installed. "
                + LIB64_NOTE + "\n\n"
                "Examples:\n"
                "  abr settings vsphere set --vddk-lib librevddk\n"
                "  abr settings vsphere set --vddk-lib /opt/vmware-vix-disklib/lib64/libvixDiskLib.so.9.1.0.0\n"
                "  abr settings vsphere set --vddk-lib default\n"
                "  abr settings vsphere set --api soap --update-existing-hypervisors --yes"
            ),
            formatter_class=CompactHelpFormatter,
        )
        set_parser.add_argument("--api", choices=("vddk", "soap"), help="vddk (the VMware VDDK) or soap (the vSphere SOAP API)")
        set_parser.add_argument(
            "--vddk-lib",
            metavar="PATH|librevddk|default",
            help="The full path of the VDDK library file; librevddk takes the LibreVDDK library installed on the backup "
            "server; default also takes LibreVDDK, and follows the VDDK directory only while LibreVDDK is not installed",
        )
        set_parser.add_argument(
            "--update-existing-hypervisors",
            action="store_true",
            help="Remove the API and VDDK library of every vSphere hypervisor that has its own, so all of them use "
            "the server-wide values from now on; asks first, unless --yes",
        )
        set_parser.add_argument(
            "--yes", action="store_true", help="Do not ask before --update-existing-hypervisors changes hypervisors"
        )
        set_parser.set_defaults(handler=self.vsphere_set)

        recycle_bin = commands.add_parser(
            "recycle-bin",
            help="Show or change how long deleted backups stay in the recycle bin.",
            description=(
                "abr backup delete moves a chain to the recycle bin for this many days: its data stays in the "
                "repository, abr backup undelete brings it back, and then the server deletes it for good. 0 deletes "
                "at once."
            ),
            formatter_class=CompactHelpFormatter,
        )
        recycle_bin_commands = recycle_bin.add_subparsers(dest="recycle_bin_command", required=True)
        recycle_show = recycle_bin_commands.add_parser(
            "show",
            help="Show the days deleted backups stay in the recycle bin.",
            description="Show the days deleted backups stay in the recycle bin.\n\nExamples:\n  abr settings recycle-bin show",
            formatter_class=CompactHelpFormatter,
        )
        recycle_show.set_defaults(handler=self.recycle_bin_show)
        recycle_set = recycle_bin_commands.add_parser(
            "set",
            help="Set the days deleted backups stay in the recycle bin.",
            description=(
                "Set the days deleted backups stay in the recycle bin, 0 to 365; 0 deletes at once. Chains already "
                "in the recycle bin keep the date they got.\n\n"
                "Examples:\n  abr settings recycle-bin set --keep-days 14\n  abr settings recycle-bin set --keep-days 0"
            ),
            formatter_class=CompactHelpFormatter,
        )
        recycle_set.add_argument("--keep-days", required=True, type=int, metavar="DAYS", help="0 to 365; 0 turns the recycle bin off")
        recycle_set.set_defaults(handler=self.recycle_bin_set)

        history = commands.add_parser(
            "history",
            help="Show or change how long session history and audit records are kept.",
            description=(
                "The server removes finished sessions and audit records beyond these limits once an hour, and at once "
                "after a change; sessions still needed (running ones, each job's last run, the newest session of each "
                "job and VM, sessions with cleanup still to come) stay whatever their age. " + HISTORY_LIMITS
            ),
            formatter_class=CompactHelpFormatter,
        )
        history_commands = history.add_subparsers(dest="history_command", required=True)
        history_show = history_commands.add_parser(
            "show",
            help="Show the history limits and what is kept now.",
            description=(
                "Show the limits in force, marking those that are defaults, and for sessions, audit records and login "
                "sessions: the records kept now, the oldest one, the last clean-up and how many records it removed. "
                + HISTORY_LIMITS + "\n\nExamples:\n  abr settings history show\n  abr settings history show --output json"
            ),
            formatter_class=CompactHelpFormatter,
        )
        history_show.set_defaults(handler=self.history_show)
        history_set = history_commands.add_parser(
            "set",
            help="Change the history limits.",
            description=(
                "Change the history limits. Options left out keep their value; at least one is needed. When the new "
                "limits delete records now, the command says how many and asks first, unless --yes. " + HISTORY_LIMITS
                + "\n\nExamples:\n"
                "  abr settings history set --sessions-keep-days 30 --dry-run\n"
                "  abr settings history set --audit-keep-days 0 --audit-keep-count 0 --yes\n"
                "  abr settings history set --defaults"
            ),
            formatter_class=CompactHelpFormatter,
        )
        history_set.add_argument("--sessions-keep-days", type=int, metavar="DAYS", help="Days a finished session is kept, 0 or 7-3650; 0 turns the day limit off")
        history_set.add_argument("--sessions-keep-count", type=int, metavar="N", help="The most sessions kept, 0 or 1000-100000; 0 turns the count limit off")
        history_set.add_argument("--audit-keep-days", type=int, metavar="DAYS", help="Days an audit record is kept, 0 or 30-3650; 0 turns the day limit off")
        history_set.add_argument("--audit-keep-count", type=int, metavar="N", help="The most audit records kept, 0 or 10000-10000000; 0 turns the count limit off")
        history_set.add_argument("--defaults", action="store_true", help="Go back to the defaults")
        history_set.add_argument("--dry-run", action="store_true", help="Print how many records the new limits would delete now; change nothing")
        history_set.add_argument("--yes", action="store_true", help="Do not ask before records are deleted")
        history_set.set_defaults(handler=self.history_set)

    def recycle_bin_show(self, args) -> int:
        deps = CommandDependencies(args)
        deps.context.print_output(deps.context.api_client.get(RECYCLE_BIN_PATH))
        return 0

    def recycle_bin_set(self, args) -> int:
        deps = CommandDependencies(args)
        deps.context.print_output(deps.context.api_client.put(RECYCLE_BIN_PATH, json={"keep_days": args.keep_days}))
        return 0

    @staticmethod
    def _limit(value, default) -> str:
        if value is None:
            return "-"
        text = "off" if value == 0 else f"{value:,}" if isinstance(value, int) else str(value)
        return f"{text} (default)" if value == default else text

    @classmethod
    def _history_rows(cls, payload: dict) -> list[dict]:
        defaults = payload.get("defaults") if isinstance(payload.get("defaults"), dict) else {}
        collections = payload.get("collections") if isinstance(payload.get("collections"), dict) else {}
        rows = []
        for name, label, prefix in (("sessions", "sessions", "session"), ("audit", "audit records", "audit"), ("login_sessions", "login sessions", None)):
            kept = collections.get(name) if isinstance(collections.get(name), dict) else {}
            row = {
                "history": label,
                "keep_days": cls._limit(payload.get(f"{prefix}_days"), defaults.get(f"{prefix}_days")) if prefix else "until they expire",
                "keep_count": cls._limit(payload.get(f"{prefix}_count"), defaults.get(f"{prefix}_count")) if prefix else "-",
            }
            for key in ("records", "last_removed"):
                row[key] = f"{kept[key]:,}" if isinstance(kept.get(key), int) else kept.get(key)
            for key in ("oldest_at", "last_sweep_at"):
                row[key] = cls._when(kept.get(key))
            rows.append(row)
        return rows

    @staticmethod
    def _when(value):
        try:
            moment = datetime.fromisoformat(str(value))
        except ValueError:
            return value
        moment = moment.replace(tzinfo=timezone.utc) if moment.tzinfo is None else moment.astimezone(timezone.utc)
        return moment.strftime("%Y-%m-%dT%H:%M:%SZ")

    def _print_history(self, deps, payload) -> None:
        if deps.context.output == "table" and isinstance(payload, dict):
            deps.context.print_output({"items": self._history_rows(payload)}, HISTORY_COLUMNS)
            return
        deps.context.print_output(payload)

    @staticmethod
    def _removal_text(counts: dict, *, with_logins: bool) -> str:
        kinds = [("sessions", "session"), ("audit", "audit record")] + ([("login_sessions", "expired login session")] if with_logins else [])
        parts = []
        for key, noun in kinds:
            number = int(counts.get(key) or 0)
            parts.append(f"{number:,} {noun}" + ("" if number == 1 else "s"))
        return ", ".join(parts[:-1]) + " and " + parts[-1]

    @staticmethod
    def _deletes(counts: dict) -> bool:
        return bool(int(counts.get("sessions") or 0) or int(counts.get("audit") or 0))

    def history_show(self, args) -> int:
        deps = CommandDependencies(args)
        self._print_history(deps, deps.context.api_client.get(HISTORY_PATH))
        return 0

    @staticmethod
    def _history_body(args) -> dict:
        body = {field: getattr(args, option) for option, field in HISTORY_OPTIONS if getattr(args, option) is not None}
        if args.defaults and body:
            raise CliStructuredError(
                code="invalid_argument",
                message="--defaults goes back to all the defaults; give it without the other limits",
                exit_code=INVALID_USAGE,
            )
        if args.defaults:
            return {"use_defaults": True}
        if not body:
            raise CliStructuredError(
                code="invalid_argument",
                message="Give --sessions-keep-days, --sessions-keep-count, --audit-keep-days, --audit-keep-count or --defaults",
                exit_code=INVALID_USAGE,
            )
        return body

    def history_set(self, args) -> int:
        body = self._history_body(args)
        deps = CommandDependencies(args)
        client = deps.context.api_client
        if args.dry_run:
            payload = client.put(HISTORY_PATH, json=body, params={"dry_run": "true"})
            if deps.context.output == "table" and isinstance(payload, dict):
                print(f"{self._removal_text(payload.get('to_remove') or {}, with_logins=True)} would be deleted now. Nothing was changed.")
                return 0
            deps.context.print_output(payload)
            return 0
        if not args.yes:
            preview = client.put(HISTORY_PATH, json=body, params={"dry_run": "true"})
            counts = (preview or {}).get("to_remove") or {}
            if self._deletes(counts):
                self._confirm_removal(self._removal_text(counts, with_logins=False))
        payload = client.put(HISTORY_PATH, json=body)
        self._print_history(deps, payload)
        removing = payload.get("to_remove") if isinstance(payload, dict) and isinstance(payload.get("to_remove"), dict) else {}
        if deps.context.output == "table" and self._deletes(removing):
            print(f"{self._removal_text(removing, with_logins=False)} are being deleted now.")
        return 0

    @staticmethod
    def _confirm_removal(counts: str) -> None:
        question = f"{counts} will be deleted now. Continue? [y/N] "
        if not sys.stdin.isatty():
            raise CliStructuredError(
                code="confirmation_required",
                message=f"{counts} would be deleted now. Add --yes to change the limits without asking",
                exit_code=INVALID_USAGE,
            )
        sys.stderr.write(question)
        sys.stderr.flush()
        answer = sys.stdin.readline()
        if answer.strip().lower() not in ("y", "yes"):
            raise CliStructuredError(code="cancelled", message="Nothing was changed", exit_code=INVALID_USAGE)

    def vsphere_show(self, args) -> int:
        deps = CommandDependencies(args)
        deps.context.print_output(deps.context.api_client.get(VSPHERE_PATH))
        return 0

    def vsphere_set(self, args) -> int:
        deps = CommandDependencies(args)
        client = deps.context.api_client
        changes: dict = {}
        if args.api:
            changes["api"] = args.api
        if args.vddk_lib is not None:
            changes["vddk_library"] = self._library_value(client, args.vddk_lib)
        if args.update_existing_hypervisors:
            changes["apply_to_existing_hypervisors"] = True
            own = [
                str(item.get("name") or item.get("id"))
                for item in (client.get(VSPHERE_PATH) or {}).get("hypervisors") or []
                if item.get("has_own_settings")
            ]
            if own and not args.yes:
                self._confirm(own)
        if not changes:
            raise CliStructuredError(
                code="invalid_argument",
                message="Give --api, --vddk-lib or --update-existing-hypervisors",
                exit_code=INVALID_USAGE,
            )
        payload = client.put(VSPHERE_PATH, json=changes)
        if deps.context.output == "table" and isinstance(payload, dict):
            deps.context.print_output({key: value for key, value in payload.items() if key != "updated_hypervisors"})
            updated = [str(item.get("name") or item.get("id")) for item in payload.get("updated_hypervisors") or []]
            if args.update_existing_hypervisors:
                print(
                    f"Hypervisors whose own API and VDDK library were removed: {', '.join(updated)}"
                    if updated
                    else "No hypervisor had its own API or VDDK library."
                )
            return 0
        deps.context.print_output(payload)
        return 0

    @staticmethod
    def _library_value(client, text: str) -> str | None:
        value = text.strip()
        if value.lower() == "default":
            return None
        if value.lower() == "librevddk":
            found = [item for item in (client.get(VSPHERE_PATH) or {}).get("detected_vddk_libraries") or [] if item.get("kind") == "librevddk"]
            if not found:
                raise CliStructuredError(code="invalid_argument", message="LibreVDDK is not installed on the backup server", exit_code=INVALID_USAGE)
            return str(found[0]["path"])
        return value

    @staticmethod
    def _confirm(names: list[str]) -> None:
        question = (
            f"{len(names)} hypervisor(s) have their own API or VDDK library: {', '.join(names)}. "
            "Remove them, so they use the server-wide values? [y/N] "
        )
        if not sys.stdin.isatty():
            raise CliStructuredError(
                code="confirmation_required",
                message=f"{question.split('. Remove')[0]}. Add --yes to remove them without asking",
                exit_code=INVALID_USAGE,
            )
        try:
            answer = input(question)
        except EOFError:
            answer = ""
        if answer.strip().lower() not in ("y", "yes"):
            raise CliStructuredError(code="cancelled", message="Nothing was changed", exit_code=INVALID_USAGE)
