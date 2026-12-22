# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""abr inventory-backup: the inventory backups in the repositories, read on the server without a node.

A backup is named as list shows it, or found as the newest one of an inventory.
Opening one takes the password of the job that made it or its recovery key; without either the server tries the
passwords of its own jobs of the inventory.
"""

from __future__ import annotations

import argparse
import functools
import os
import re
import sys
import tarfile
import tempfile
from pathlib import Path
from typing import Any, Callable

import requests

from ..compact_help_formatter import CompactHelpFormatter
from ..errors import CliStructuredError
from ..exit_codes import INVALID_STATE, INVALID_USAGE, NOT_FOUND, VALIDATION_FAILED
from ..models.views import human_size
from ..parsing.secret_arguments import add_secret_argument, resolve_secret
from .base import CommandDependencies

PASSWORD_ENV_VAR = "ABR_INVENTORY_BACKUP_PASSWORD"
OPEN_TIMEOUT_SECONDS = 1800
_NAME = re.compile(r"^abr-inventory-(?P<inventory>.+)-(?P<time>[0-9]{8}T[0-9]{6}Z)(?:-job-(?P<job>.+))?$")
GUIDE_FAILURES = ("node", "cluster", "file", "database")
SECRET_HELP = (
    "The password of the job that made the backup, or its recovery key (abrk1-...); without this flag the server "
    "tries the passwords of its own inventory-backup jobs of the inventory"
)
# The server's answers that it has no password that opens a backup
PASSWORD_ERRORS = frozenset({"password_required", "wrong_password"})
PASSWORD_HINT = f"Give it with --password, which reads {PASSWORD_ENV_VAR} or asks for it."


def _usage(message: str) -> CliStructuredError:
    return CliStructuredError(code="invalid_argument", message=message, exit_code=INVALID_USAGE)


def _api_path(item: dict[str, Any], action: str = "") -> str:
    path = f"api/v1/inventory-backups/{item['repository_id']}/{item['name']}"
    return f"{path}/{action}" if action else path


def _add_backup_selector(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--name", help="The backup, abr-inventory-<inventory ID>-<time>-job-<job ID>, as list shows it")
    parser.add_argument("--inventory", help="Without --name: the newest backup of this inventory, by name")
    parser.add_argument(
        "--inventory-id", dest="inventory_id", help="Without --name: the newest backup of this inventory, by ID"
    )
    parser.add_argument("--repo", help="The repository the backup is in, by name; without it, the first that holds it")
    parser.add_argument("--repo-id", dest="repo_id", help="The repository by ID")


def _add_repository_filter(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--repo", help="Only this repository, by name")
    parser.add_argument("--repo-id", dest="repo_id", help="Only this repository, by ID")


def _secret_body(
    args: argparse.Namespace, flag: str = "password", prompt: str = "Password or recovery key"
) -> dict[str, Any]:
    secret = resolve_secret(getattr(args, flag, None), env_var=PASSWORD_ENV_VAR, prompt=prompt)
    return {"password": secret} if secret else {}


def _hint_password(handler: Callable[[argparse.Namespace], int]) -> Callable[[argparse.Namespace], int]:
    """Name the flag that gives a password when the server found none that opens the backup.

    The server's words serve every client, so the flag is named here; a password that was given and is wrong
    needs no hint.
    """

    @functools.wraps(handler)
    def run(args: argparse.Namespace) -> int:
        try:
            return handler(args)
        except requests.HTTPError as exc:
            error = _api_error(exc)
            given = getattr(args, "password", None) or getattr(args, "other_password", None)
            if given or error.get("code") not in PASSWORD_ERRORS:
                raise
            raise CliStructuredError(
                code=str(error["code"]),
                message=f"{str(error.get('message') or '').rstrip('.')}. {PASSWORD_HINT}",
                exit_code=INVALID_USAGE,
            ) from None

    return run


def _api_error(exc: requests.HTTPError) -> dict[str, Any]:
    """The code and message of an API error, or nothing when the answer has none."""
    try:
        body = exc.response.json() if exc.response is not None else None
    except ValueError:
        return {}
    if not isinstance(body, dict):
        return {}
    detail = body.get("error") if isinstance(body.get("error"), dict) else body.get("detail")
    return detail if isinstance(detail, dict) else {}


def _unavailable(listing: dict[str, Any]) -> None:
    for repository in listing.get("repositories") or []:
        if repository.get("status") != "ok":
            print(
                f"Warning: repository {repository.get('name')} could not be listed: {repository.get('error')}",
                file=sys.stderr,
            )


class InventoryBackupCommands:
    def register(self, registry) -> None:
        group = registry.add_parser(
            "inventory-backup",
            help="Inventory backups: the configuration of a cluster",
            description=(
                "Inventory backups hold the configuration of a cluster, as an inventory-backup job makes them "
                "(abr job create-inventory-backup). They are read on the backup server; no node is needed."
            ),
            formatter_class=CompactHelpFormatter,
        )
        commands = group.add_subparsers(dest="inventory_backup_command", required=True)

        list_parser = commands.add_parser(
            "list",
            help="List the inventory backups in the repositories.",
            description=(
                "List the inventory backups in the folder .abr-inventory of every repository, or of the one named, "
                "newest first, with "
                "the cluster, its nodes, whether a backup is partial, its size and the server that made it. A "
                "backup a job stored in several repositories is listed once for each.\n\n"
                "Examples:\n"
                "  abr inventory-backup list\n"
                '  abr inventory-backup list --inventory "PVE-Lab" --repo "S3-Offsite"'
            ),
            formatter_class=CompactHelpFormatter,
        )
        list_parser.add_argument("--inventory", help="Only the backups of this inventory, by name")
        list_parser.add_argument(
            "--inventory-id",
            dest="inventory_id",
            help="Only the backups of this inventory, by ID; also one the catalog no longer holds",
        )
        _add_repository_filter(list_parser)
        list_parser.add_argument(
            "--brief", action="store_true", help="Answer from the objects' names alone, without reading their envelopes"
        )
        list_parser.set_defaults(handler=self.list)

        show = commands.add_parser(
            "show",
            help="Show what the envelope of a backup says.",
            description=(
                "Show what the envelope of a backup says, which needs no password: the inventory, the platform and "
                "its version, the cluster and node names, the parts, counts and sizes, and the secrets that open "
                "it.\n\n"
                "Examples:\n"
                '  abr inventory-backup show --inventory "PVE-Lab"\n'
                '  abr inventory-backup show --name abr-inventory-<id>-20261215T020000Z-job-<job id> --repo "SMB-Main"'
            ),
            formatter_class=CompactHelpFormatter,
        )
        _add_backup_selector(show)
        show.set_defaults(handler=self.show)

        verify = commands.add_parser(
            "verify",
            help="Open a backup and check every file against its manifest.",
            description=(
                "Open a backup, check every file against its manifest and let the platform check its own parts, such "
                "as the database copy of a Proxmox VE cluster. Exits 6 when the backup is damaged or the check finds "
                "a problem.\n\n"
                "Examples:\n"
                '  abr inventory-backup verify --inventory "PVE-Lab"\n'
                "  abr inventory-backup verify --name abr-inventory-<id>-20261215T020000Z-job-<job id> "
                '--repo "S3-Offsite" --password'
            ),
            formatter_class=CompactHelpFormatter,
        )
        _add_backup_selector(verify)
        add_secret_argument(verify, "--password", env_var=PASSWORD_ENV_VAR, help_text=SECRET_HELP)
        verify.set_defaults(handler=_hint_password(self.verify))

        files = commands.add_parser(
            "files",
            help="List the files of a backup.",
            description=(
                "Open a backup and list its files, all or those under --path, with their sizes, modes, owners, "
                "whether a restore copies them back or keeps them for reference, and which hold secrets.\n\n"
                "Examples:\n"
                '  abr inventory-backup files --inventory "PVE-Lab"\n'
                '  abr inventory-backup files --inventory "PVE-Lab" --path cluster/pve/nodes'
            ),
            formatter_class=CompactHelpFormatter,
        )
        _add_backup_selector(files)
        add_secret_argument(files, "--password", env_var=PASSWORD_ENV_VAR, help_text=SECRET_HELP)
        files.add_argument(
            "--path", dest="paths", action="append", help="Only this member and what is under it; repeat for more"
        )
        files.set_defaults(handler=_hint_password(self.files))

        extract = commands.add_parser(
            "extract",
            help="Download files of a backup into a folder or as a tar.gz.",
            description=(
                "Download the files of a backup, all or those under --path, and unpack them into a folder (--target) "
                "or keep them as a tar.gz (--archive). Unpacking keeps every file inside the folder: a name or link "
                "that leads out of it is left out and named. The files hold the cluster's keys: keep them where "
                "only root reads them.\n\n"
                "Examples:\n"
                '  abr inventory-backup extract --inventory "PVE-Lab" --target /root/pve-config\n'
                '  abr inventory-backup extract --inventory "PVE-Lab" --path nodes/pve1 --archive pve1.tar.gz'
            ),
            formatter_class=CompactHelpFormatter,
        )
        _add_backup_selector(extract)
        add_secret_argument(extract, "--password", env_var=PASSWORD_ENV_VAR, help_text=SECRET_HELP)
        extract.add_argument(
            "--path", dest="paths", action="append", help="Only this member and what is under it; repeat for more"
        )
        where = extract.add_mutually_exclusive_group(required=True)
        where.add_argument("--target", help="The folder to unpack into; made when it is not there")
        where.add_argument("--archive", help="The tar.gz file to write, as the server sends it")
        extract.add_argument("--force", action="store_true", help="Replace the --archive file when it exists")
        extract.set_defaults(handler=_hint_password(self.extract))

        diff = commands.add_parser(
            "diff",
            help="Compare a backup with another, by default the one before it.",
            description=(
                "Compare a backup with another, from the older to the newer: the files added, removed and changed. "
                "For a file that holds secrets only what changed about it is shown; for other text files the changed "
                "lines too, unless --no-content. A file that changes on every run, such as a node's report, is "
                "named without its lines; --path shows them.\n\n"
                "Examples:\n"
                '  abr inventory-backup diff --inventory "PVE-Lab"\n'
                "  abr inventory-backup diff --name abr-inventory-<id>-20261215T020000Z-job-<job id> --with "
                'abr-inventory-<id>-20261201T020000Z-job-<job id> --repo "SMB-Main"'
            ),
            formatter_class=CompactHelpFormatter,
        )
        _add_backup_selector(diff)
        add_secret_argument(diff, "--password", env_var=PASSWORD_ENV_VAR, help_text=SECRET_HELP)
        diff.add_argument(
            "--with", dest="other", help="The backup to compare with; default the one before it in the same repository"
        )
        diff.add_argument("--with-repo", dest="other_repo", help="The repository of --with, by name; default the same")
        diff.add_argument("--with-repo-id", dest="other_repo_id", help="The repository of --with, by ID")
        add_secret_argument(
            diff,
            "--with-password",
            env_var=PASSWORD_ENV_VAR,
            dest="other_password",
            help_text="The secret of --with when it differs from --password",
        )
        diff.add_argument(
            "--path", dest="paths", action="append", help="Only this member and what is under it; repeat for more"
        )
        diff.add_argument("--no-content", dest="content", action="store_false", help="Leave out the changed lines")
        diff.set_defaults(handler=_hint_password(self.diff))

        guide = commands.add_parser(
            "guide",
            help="Show the restore guide for a failure, written from a backup.",
            description=(
                "Show the restore guide for a failure, written from the backup with the cluster's own names, "
                "addresses, disks, pools and files: what to do, where, and the commands to type. The administrator "
                "does the restore.\n\n"
                "Failures:\n"
                "  node      a node is lost and the rest of the cluster runs (--node)\n"
                "  cluster   the whole cluster, or a single node without a cluster, is lost\n"
                "  file      a setting or a guest configuration was changed or deleted by mistake (--path)\n"
                "  database  the cluster database of a node is damaged (--node)\n\n"
                "Examples:\n"
                '  abr inventory-backup guide node --node pve2 --inventory "PVE-Lab"\n'
                '  abr inventory-backup guide cluster --inventory "PVE-Lab" --repo "S3-Offsite" --password\n'
                '  abr inventory-backup guide file --inventory "PVE-Lab" --path cluster/pve/storage.cfg'
            ),
            formatter_class=CompactHelpFormatter,
        )
        guide.add_argument("failure", choices=GUIDE_FAILURES, help="The failure the guide is for")
        _add_backup_selector(guide)
        add_secret_argument(guide, "--password", env_var=PASSWORD_ENV_VAR, help_text=SECRET_HELP)
        guide.add_argument("--node", help="The node the guide is about; may be left out for a single node")
        guide.add_argument(
            "--path", help="For file: the member or folder, as files lists it; without it, how to find the file"
        )
        guide.set_defaults(handler=_hint_password(self.guide))

    # ---- finding a backup --------------------------------------------------------------------------------------

    @staticmethod
    def _locate(deps: CommandDependencies, args: argparse.Namespace) -> dict[str, Any]:
        """The backup the options name, as the listing describes it: by name, or the newest of an inventory."""
        params: dict[str, Any] = {"details": "false"}
        if args.repo:
            params["repo"] = args.repo
        if args.repo_id:
            params["repo_id"] = args.repo_id
        name = str(args.name or "").strip().removesuffix(".abrm")
        if name:
            found = _NAME.match(name)
            if not found:
                raise _usage(
                    f"{name} is not the name of an inventory backup, which is "
                    "abr-inventory-<inventory ID>-<time>-job-<job ID>"
                )
            params["inventory_id"] = found.group("inventory")
        elif args.inventory or args.inventory_id:
            params.update(
                {
                    key: value
                    for key, value in (("inventory", args.inventory), ("inventory_id", args.inventory_id))
                    if value
                }
            )
        else:
            raise _usage(
                "Name the backup with --name, or its inventory with --inventory or --inventory-id for its newest backup"
            )
        listing = deps.context.api_client.get("api/v1/inventory-backups", params=params)
        _unavailable(listing)
        items = [item for item in listing.get("items") or [] if not name or item.get("name") == name]
        if not items:
            what = name or f"inventory {args.inventory or args.inventory_id}"
            raise CliStructuredError(
                code="inventory_backup_not_found",
                message=f"No repository looked in holds an inventory backup of {what}",
                exit_code=NOT_FOUND,
            )
        chosen = items[0]
        others = sorted(
            {str(item.get("repository_name")) for item in items if item.get("name") == chosen["name"]}
            - {str(chosen.get("repository_name"))}
        )
        if others and not (args.repo or args.repo_id):
            print(
                f"Reading {chosen['name']} from repository {chosen.get('repository_name')}; it is also in "
                f"{', '.join(others)}",
                file=sys.stderr,
            )
        return chosen

    @staticmethod
    def _repository_id(deps: CommandDependencies, name: str | None, record_id: str | None) -> str | None:
        if record_id:
            return record_id
        if not name:
            return None
        matches = [
            item
            for item in deps.context.api_client.get("api/v1/repositories").get("items", [])
            if str(item.get("name") or "").lower() == name.lower()
        ]
        if len(matches) != 1:
            raise _usage(
                f"Repository not found: {name}" if not matches else f"Multiple repositories matched name: {name}"
            )
        return str(matches[0]["id"])

    # ---- the commands ------------------------------------------------------------------------------------------

    def list(self, args: argparse.Namespace) -> int:
        deps = CommandDependencies(args)
        params = {
            key: value
            for key, value in (
                ("inventory", args.inventory),
                ("inventory_id", args.inventory_id),
                ("repo", args.repo),
                ("repo_id", args.repo_id),
            )
            if value
        }
        if args.brief:
            params["details"] = "false"
        listing = deps.context.api_client.get("api/v1/inventory-backups", params=params)
        if deps.context.output != "table":
            deps.context.print_output(listing)
            return 0
        _unavailable(listing)
        rows = [
            {
                "created_at": item.get("created_at"),
                "inventory": item.get("inventory_name") or item.get("inventory_id"),
                "cluster": item.get("cluster_name") or "-",
                "nodes": ", ".join(item.get("node_names") or []) or "-",
                "partial": "yes" if item.get("partial") else "no" if "partial" in item else "-",
                "size": human_size((item.get("sizes") or {}).get("archive_bytes")) if item.get("sizes") else "-",
                "server": "this" if item.get("this_server") else (item.get("server_id") or "-"),
                "repository": item.get("repository_name"),
                "name": item.get("name") + (f" ({item['error']})" if item.get("error") else ""),
            }
            for item in listing.get("items") or []
        ]
        if not rows:
            print("No inventory backups found")
            return 0
        deps.context.print_output(
            {"items": rows},
            [
                ("created_at", "CREATED"),
                ("inventory", "INVENTORY"),
                ("cluster", "CLUSTER"),
                ("nodes", "NODES"),
                ("partial", "PARTIAL"),
                ("size", "SIZE"),
                ("server", "SERVER"),
                ("repository", "REPOSITORY"),
                ("name", "NAME"),
            ],
        )
        return 0

    def show(self, args: argparse.Namespace) -> int:
        deps = CommandDependencies(args)
        item = self._locate(deps, args)
        deps.context.print_output(deps.context.api_client.get(_api_path(item)))
        return 0

    def verify(self, args: argparse.Namespace) -> int:
        deps = CommandDependencies(args)
        item = self._locate(deps, args)
        result = deps.context.api_client.post(
            _api_path(item, "verify"), json=_secret_body(args), timeout=OPEN_TIMEOUT_SECONDS
        )
        if deps.context.output != "table":
            deps.context.print_output(result)
        elif result.get("result") == "damaged":
            print(f"Inventory backup {result.get('name')} in repository {result.get('repository_name')} is damaged")
        else:
            print(
                f"Inventory backup {result.get('name')} in repository {result.get('repository_name')}: "
                f"{result.get('files')} files and {result.get('links')} links, {human_size(result.get('bytes'))}, "
                f"match the manifest{'; the backup is partial' if result.get('partial') else ''}"
            )
        if deps.context.output == "table":
            for problem in result.get("problems") or []:
                print(f"Problem: {problem}", file=sys.stderr)
            for warning in result.get("warnings") or []:
                print(f"Warning from the run that made it: {warning}", file=sys.stderr)
        return 0 if result.get("result") == "ok" else VALIDATION_FAILED

    def files(self, args: argparse.Namespace) -> int:
        deps = CommandDependencies(args)
        item = self._locate(deps, args)
        body = {**_secret_body(args), **({"paths": args.paths} if args.paths else {})}
        result = deps.context.api_client.post(_api_path(item, "files"), json=body, timeout=OPEN_TIMEOUT_SECONDS)
        if deps.context.output != "table":
            deps.context.print_output(result)
            return 0
        rows = [
            {
                "path": entry.get("path") + (f" -> {entry['link']}" if entry.get("type") == "link" else ""),
                "size": entry.get("size") if entry.get("type") == "file" else "-",
                "mode": f"{entry['mode']:04o}" if isinstance(entry.get("mode"), int) else "-",
                "owner": f"{entry.get('uid')}:{entry.get('gid')}" if entry.get("uid") is not None else "-",
                "how": entry.get("how") or "-",
                "secret": "yes" if entry.get("secret") else "",
            }
            for entry in result.get("items") or []
        ]
        deps.context.print_output(
            {"items": rows},
            [
                ("path", "PATH"),
                ("size", "SIZE"),
                ("mode", "MODE"),
                ("owner", "OWNER"),
                ("how", "HOW"),
                ("secret", "SECRET"),
            ],
        )
        return 0

    def extract(self, args: argparse.Namespace) -> int:
        deps = CommandDependencies(args)
        item = self._locate(deps, args)
        body = {**_secret_body(args), **({"paths": args.paths} if args.paths else {})}
        if args.archive:
            target = Path(args.archive)
            if target.exists() and not args.force:
                raise _usage(f"{target} exists: give --force to replace it, or another --archive")
            written = self._download(deps, item, body, target)
            outcome = {"archive": str(target), "bytes": written, "name": item["name"]}
        else:
            folder = Path(args.target)
            folder.mkdir(mode=0o700, parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(dir=folder, prefix=".abr-download-") as kept:
                download = Path(kept) / "backup.tar.gz"
                self._download(deps, item, body, download)
                outcome = {"folder": str(folder), "name": item["name"], **self._unpack(download, folder)}
        deps.context.print_output(outcome)
        return 0

    @staticmethod
    def _download(deps: CommandDependencies, item: dict[str, Any], body: dict[str, Any], target: Path) -> int:
        """Write the server's tar.gz into target, whole or not at all."""
        partial = target.with_name(f".{target.name}.part")
        written = 0
        try:
            descriptor = os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with deps.context.api_client.post_stream(
                _api_path(item, "extract"), json=body, timeout=OPEN_TIMEOUT_SECONDS
            ) as response, os.fdopen(descriptor, "wb") as out:
                for chunk in response.iter_content(1 << 20):
                    out.write(chunk)
                    written += len(chunk)
            os.replace(partial, target)
        except requests.HTTPError:
            partial.unlink(missing_ok=True)
            raise
        except requests.RequestException as exc:
            partial.unlink(missing_ok=True)
            raise CliStructuredError(
                code="download_broke_off", message=f"The download broke off: {exc}", exit_code=INVALID_STATE
            ) from None
        except BaseException:
            partial.unlink(missing_ok=True)
            raise
        return written

    @staticmethod
    def _unpack(download: Path, folder: Path) -> dict[str, Any]:
        """Unpack inside folder only; the data filter refuses names and links that lead out, and special files."""
        files, left_out = 0, []
        with tarfile.open(download, mode="r:gz") as archive:
            for member in archive:
                try:
                    archive.extract(member, folder, filter="data")
                    files += 1
                except tarfile.FilterError as exc:
                    left_out.append(member.name)
                    print(f"Left out {member.name}: {exc}", file=sys.stderr)
        return {"entries": files, "left_out": left_out}

    def diff(self, args: argparse.Namespace) -> int:
        deps = CommandDependencies(args)
        item = self._locate(deps, args)
        body: dict[str, Any] = {**_secret_body(args)}
        other = _secret_body(args, "other_password", "Password or recovery key of --with")
        if other:
            body["other_password"] = other["password"]
        if args.other:
            body["other"] = str(args.other).strip().removesuffix(".abrm")
        other_repository = self._repository_id(deps, args.other_repo, args.other_repo_id)
        if other_repository:
            if not args.other:
                raise _usage("--with-repo and --with-repo-id name the repository of --with")
            body["other_repository_id"] = other_repository
        if args.paths:
            body["paths"] = args.paths
        if not args.content:
            body["content"] = False
        result = deps.context.api_client.post(_api_path(item, "diff"), json=body, timeout=OPEN_TIMEOUT_SECONDS)
        if deps.context.output != "table":
            deps.context.print_output(result)
            return 0
        self._print_diff(result)
        return 0

    @staticmethod
    def _print_diff(result: dict[str, Any]) -> None:
        older, newer = result.get("from") or {}, result.get("to") or {}
        print(f"From {older.get('name')} ({older.get('repository_name')})")
        print(f"to   {newer.get('name')} ({newer.get('repository_name')})")
        for title, entries in (("Added", result.get("added") or []), ("Removed", result.get("removed") or [])):
            if entries:
                print(f"\n{title} ({len(entries)}):")
                for entry in entries:
                    print(f"  {entry.get('path')}{' (secret)' if entry.get('secret') else ''}")
        changed = result.get("changed") or []
        if changed:
            print(f"\nChanged ({len(changed)}):")
            for entry in changed:
                notes = list(entry.get("what") or [])
                if entry.get("mode_from") or entry.get("mode_to"):
                    notes.append(f"mode {entry.get('mode_from')} -> {entry.get('mode_to')}")
                if entry.get("owner_from") or entry.get("owner_to"):
                    notes.append(f"owner {entry.get('owner_from')} -> {entry.get('owner_to')}")
                if entry.get("secret"):
                    notes.append("holds secrets, content not shown")
                if entry.get("diff_note"):
                    notes.append(entry["diff_note"])
                print(f"  {entry.get('path')}: {', '.join(notes)}")
                for line in entry.get("diff") or []:
                    print(f"    {line}")
        print(f"\nUnchanged: {result.get('unchanged')}")
        if any(entry.get("each_run") and entry.get("diff_note") and "diff" not in entry for entry in changed):
            print("The lines of a file that changes on every run are shown when --path names it.")

    def guide(self, args: argparse.Namespace) -> int:
        deps = CommandDependencies(args)
        item = self._locate(deps, args)
        body: dict[str, Any] = {**_secret_body(args), "failure": args.failure}
        if args.node:
            body["node"] = args.node
        if args.path:
            body["path"] = args.path
        result = deps.context.api_client.post(_api_path(item, "guide"), json=body, timeout=OPEN_TIMEOUT_SECONDS)
        if deps.context.output != "table":
            deps.context.print_output(result)
            return 0
        # The guide's facts name the backup and its repository
        sys.stdout.write(str(result.get("text") or ""))
        return 0
