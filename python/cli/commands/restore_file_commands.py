# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""abr restore files: file-level restore sessions, their folders, search and downloads.

Paths name a volume of the session in one of three ways: the guest's own path on a Linux system (/etc/hosts), a
Windows drive (C:/Users or C:\\Users), or the session's volume ID (v3:/data) for a volume the guest does not mount.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import stat
import sys
import tarfile
import tempfile
import time
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Any, BinaryIO, Mapping

import requests
import urllib3

from ..compact_help_formatter import CompactHelpFormatter
from ..errors import CliStructuredError, CommandStopped
from ..exit_codes import INVALID_STATE, INVALID_USAGE
from ..models.views import human_size
from ..parsing.secret_arguments import ENCRYPTION_KEY_ENV_VAR, add_secret_argument, resolve_secret
from .base import CommandDependencies

API = "api/v1/restore/files"
OPEN_STATES = ("ready", "failed", "ended")
POLL_SECONDS = 1.0
# The worker may take its own time limit and a grace before it answers a search or a count.
SEARCH_TIMEOUT = 700
DOWNLOAD_TIMEOUT = 330
TYPE_BITS = {
    "file": stat.S_IFREG,
    "folder": stat.S_IFDIR,
    "link": stat.S_IFLNK,
    "block": stat.S_IFBLK,
    "char": stat.S_IFCHR,
    "fifo": stat.S_IFIFO,
    "socket": stat.S_IFSOCK,
}


def _usage(message: str, **details: Any) -> CliStructuredError:
    return CliStructuredError(code="invalid_argument", message=message, exit_code=INVALID_USAGE, details=details)


def _readable(volumes: list[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    return [volume for volume in volumes if volume.get("state") == "mounted"]


def resolve_place(volumes: list[Mapping[str, Any]], text: str | None) -> tuple[str, str]:
    """The volume and the path from its root that a path of the command line names."""
    readable = _readable(volumes)
    if not text:
        root = [volume for volume in readable if volume.get("mountpoint") == "/"]
        if len(root) == 1 or len(readable) == 1:
            return str((root or readable)[0]["id"]), "/"
        raise _usage("Name a path: the session has several volumes, for example "
                     + ", ".join(place_name(volume, "/") for volume in readable[:4]))
    by_id = re.fullmatch(r"(v\d+):(.*)", text, re.DOTALL)
    if by_id:
        found = next((volume for volume in volumes if volume.get("id") == by_id.group(1)), None)
        if found is None:
            raise _usage(f"The session has no volume {by_id.group(1)}", volume=by_id.group(1))
        return by_id.group(1), "/" + by_id.group(2).replace("\\", "/").lstrip("/")
    by_drive = re.fullmatch(r"([A-Za-z]):(.*)", text, re.DOTALL)
    if by_drive:
        letter = by_drive.group(1).upper()
        found = next((volume for volume in volumes if str(volume.get("drive") or "").upper() == letter), None)
        if found is None:
            raise _usage(f"The session has no drive {letter}:", drive=letter)
        return str(found["id"]), "/" + by_drive.group(2).replace("\\", "/").lstrip("/")
    if text.startswith("/"):
        mounted = [volume for volume in volumes if volume.get("mountpoint")]
        best = None
        for volume in mounted:
            point = str(volume["mountpoint"]).rstrip("/") or "/"
            if point == "/" or text == point or text.startswith(point + "/"):
                if best is None or len(point) > len(str(best["mountpoint"]).rstrip("/") or "/"):
                    best = volume
        if best is not None:
            point = str(best["mountpoint"]).rstrip("/")
            return str(best["id"]), text[len(point):] or "/"
        if not mounted and len(readable) == 1:
            return str(readable[0]["id"]), text
    raise _usage(
        f"{text} names no volume of the session: give a guest path (/etc), a drive (C:/Users) or a volume ID (v2:/)",
        path=text,
    )


def place_name(volume: Mapping[str, Any], path: str) -> str:
    """How the command line names a path of a volume: as the guest does, when it mounts the volume."""
    if volume.get("mountpoint"):
        point = str(volume["mountpoint"]).rstrip("/")
        return (point + path) if path != "/" else (point or "/")
    if volume.get("drive"):
        return f"{volume['drive']}:{path}"
    return f"{volume.get('id')}:{path}"


def system_name(system: Mapping[str, Any]) -> str:
    """An operating system as inspection found it: Debian's product name is its version alone."""
    if system.get("type") == "windows":
        name = str(system.get("product") or "Windows")
    else:
        distro = str(system.get("distro") or system.get("type") or "unknown system")
        version = str(system.get("product") or system.get("version") or "")
        name = version if distro.lower() in version.lower() else f"{distro.capitalize()} {version}".strip()
    hostname = str(system.get("hostname") or "")
    return name + (f" ({hostname})" if hostname and hostname != "unknown" else "")


def _when(nanoseconds: Any) -> str:
    if not isinstance(nanoseconds, int):
        return ""
    return datetime.fromtimestamp(nanoseconds / 1e9).strftime("%Y-%m-%d %H:%M")


def _mode(entry: Mapping[str, Any]) -> str:
    if entry.get("type") not in TYPE_BITS or not isinstance(entry.get("mode"), int):
        return ""
    return stat.filemode(TYPE_BITS[entry["type"]] | entry["mode"])


def _entry_row(entry: Mapping[str, Any], name: str | None = None) -> dict[str, Any]:
    shown = name if name is not None else str(entry.get("name") or "")
    if entry.get("link"):
        shown += f" -> {entry['link']}"
    return {
        "type": entry.get("type"),
        "size": "" if entry.get("type") == "folder" else human_size(entry.get("size")),
        "modified": _when(entry.get("mtime_ns")),
        "mode": _mode(entry),
        "owner": f"{entry.get('uid')}:{entry.get('gid')}" if entry.get("uid") is not None else "",
        "name": shown,
    }


class RestoreFileCommands:
    def register(self, restore_commands: argparse._SubParsersAction) -> None:
        group = restore_commands.add_parser(
            "files",
            help="File-level restore: browse a restore point's files and download them.",
            description=(
                "File-level restore sessions: open a restore point, list its volumes and folders, search\n"
                "them, and download files and folders as tar.gz or zip. A session is yours: only you and\n"
                "administrators see it. It closes after its idle time or its lifetime, or with close.\n\n"
                "Paths name a volume of the session as the guest does (/etc/hosts on Linux, C:/Users or\n"
                "C:\\\\Users on Windows), or by the session's volume ID (v3:/data) for a volume the guest\n"
                "does not mount."
            ),
            formatter_class=CompactHelpFormatter,
        )
        commands = group.add_subparsers(dest="restore_files_command", required=True)

        open_parser = commands.add_parser(
            "open",
            help="Open a restore point's file systems.",
            description=(
                "Open a restore point for browsing. The session answers at once and is ready when its\n"
                "volumes are known; --wait follows it until then and lists them.\n\n"
                "Examples:\n"
                "  abr restore files open --restore-point <point-id> --wait\n"
                '  abr restore files open --restore-point <point-id> --repo "offsite-copy"'
            ),
            formatter_class=CompactHelpFormatter,
        )
        open_parser.add_argument("--restore-point", dest="restore_point", required=True, help="Restore point ID")
        open_parser.add_argument("--repo", help="Read the point from this repository, a backup copy's, by name")
        open_parser.add_argument("--repo-id", dest="repo_id", help="Read the point from this repository, by ID")
        add_secret_argument(
            open_parser,
            "--encryption-key",
            env_var=ENCRYPTION_KEY_ENV_VAR,
            help_text="Decryption key of an encrypted restore point whose key the server does not hold",
        )
        open_parser.add_argument("--wait", action="store_true", help="Wait until the session is ready, then list its volumes")
        open_parser.set_defaults(handler=self.open)

        sessions = commands.add_parser(
            "sessions",
            help="List your file-level restore sessions.",
            description=(
                "List your open file-level restore sessions; administrators see every user's.\n\n"
                "Examples:\n"
                "  abr restore files sessions\n"
                "  abr restore files sessions --ended"
            ),
            formatter_class=CompactHelpFormatter,
        )
        sessions.add_argument("--ended", action="store_true", help="List ended sessions too")
        sessions.set_defaults(handler=self.sessions)

        volumes = commands.add_parser(
            "volumes",
            help="List a session's operating systems and volumes.",
            description=(
                "List the volumes a session found, where the guest mounts them, and why a volume cannot\n"
                "be read (an encrypted or unsupported one).\n\n"
                "Examples:\n"
                "  abr restore files volumes --session <session-id>"
            ),
            formatter_class=CompactHelpFormatter,
        )
        volumes.add_argument("--session", required=True, help="File-level restore session ID")
        volumes.set_defaults(handler=self.volumes)

        ls = commands.add_parser(
            "ls",
            help="List a folder.",
            description=(
                "List a folder of a session, a page of up to --limit entries sorted by name.\n\n"
                "Examples:\n"
                "  abr restore files ls --session <session-id> /etc\n"
                "  abr restore files ls --session <session-id> C:/Users --all\n"
                "  abr restore files ls --session <session-id> v3:/"
            ),
            formatter_class=CompactHelpFormatter,
        )
        ls.add_argument("--session", required=True, help="File-level restore session ID")
        ls.add_argument("path", nargs="?", help="The folder; omitted: the root of the guest's system volume")
        ls.add_argument("--limit", type=int, default=1000, help="Entries per page, 1 to 1000 (default: 1000)")
        ls.add_argument("--cursor", help="Start after this name: the cursor the previous page printed")
        ls.add_argument("--all", action="store_true", help="Follow every page of the folder")
        ls.set_defaults(handler=self.ls)

        find = commands.add_parser(
            "find",
            help="Search a session's files by name.",
            description=(
                "Search below a folder by name: a glob such as *.conf, or a name that matches the names\n"
                "that contain it. The search stops at --limit matches or after --seconds.\n\n"
                "Examples:\n"
                '  abr restore files find --session <session-id> "*.conf" --in /etc\n'
                "  abr restore files find --session <session-id> report --in C:/Users --limit 50"
            ),
            formatter_class=CompactHelpFormatter,
        )
        find.add_argument("--session", required=True, help="File-level restore session ID")
        find.add_argument("pattern", help="A name or a glob, without slashes")
        find.add_argument("--in", dest="folder", help="Search below this folder; omitted: the guest's system volume")
        find.add_argument("--case-sensitive", action="store_true", help="Match letters case-sensitively")
        find.add_argument("--limit", type=int, help="At most this many matches, 1 to 10000 (default: 1000)")
        find.add_argument("--seconds", type=int, help="Stop after this many seconds, 1 to 600 (default: 60)")
        find.set_defaults(handler=self.find)

        size = commands.add_parser(
            "size",
            help="Count the files and bytes of a selection.",
            description=(
                "Count the files, folders and bytes of files and folders, before a download.\n\n"
                "Examples:\n"
                "  abr restore files size --session <session-id> /home /etc/fstab"
            ),
            formatter_class=CompactHelpFormatter,
        )
        size.add_argument("--session", required=True, help="File-level restore session ID")
        size.add_argument("paths", nargs="+", help="Files and folders")
        size.add_argument("--seconds", type=int, help="Stop counting after this many seconds, 1 to 600 (default: 60)")
        size.set_defaults(handler=self.size)

        get = commands.add_parser(
            "get",
            help="Download files and folders as tar.gz or zip.",
            description=(
                "Download files and folders as one archive: into a file (- for standard output), or\n"
                "unpacked into a local folder. tar.gz keeps owners, modes, times, extended attributes\n"
                "and ACLs; zip keeps times. Without --format, Windows drives come as zip and the rest as\n"
                "tar.gz. --extract leaves out links that point outside the folder, devices and owners: to\n"
                "keep owners, write a tar.gz file and unpack it with tar as root.\n\n"
                "Examples:\n"
                "  abr restore files get --session <session-id> /etc/nginx /home/web --file web.tar.gz\n"
                "  abr restore files get --session <session-id> C:/Users/ann/Documents --extract ./restored\n"
                "  abr restore files get --session <session-id> /var/www --file - | tar -tzv"
            ),
            formatter_class=CompactHelpFormatter,
        )
        get.add_argument("--session", required=True, help="File-level restore session ID")
        get.add_argument("paths", nargs="+", help="Files and folders, with everything in them")
        where = get.add_mutually_exclusive_group()
        where.add_argument("--file", help="Write the archive to this file, - for standard output; default: the name the server offers, in the current folder")
        where.add_argument("--extract", help="Unpack the archive into this folder")
        get.add_argument("--format", choices=("tar.gz", "zip"), help="Archive format (default: zip for Windows drives, tar.gz otherwise)")
        get.add_argument("--store", action="store_true", help="zip: store the files without compressing them")
        get.add_argument("--force", action="store_true", help="Replace an existing --file")
        get.set_defaults(handler=self.get)

        close = commands.add_parser(
            "close",
            help="Close a session.",
            description=(
                "Close a file-level restore session: its worker stops and the restore point's chain is\n"
                "free for retention again.\n\n"
                "Examples:\n"
                "  abr restore files close --session <session-id>"
            ),
            formatter_class=CompactHelpFormatter,
        )
        close.add_argument("--session", required=True, help="File-level restore session ID")
        close.set_defaults(handler=self.close)

    # ---- sessions ------------------------------------------------------------------------------------------------

    @staticmethod
    def _busy_text(busy: Any) -> str:
        """What holds a session, in a few words: a download with the bytes made so far, a search or a count."""
        if not isinstance(busy, dict):
            return ""
        if busy.get("request") == "download":
            return f"download {human_size(busy.get('bytes') or 0)}"
        return str(busy.get("request") or "")

    @classmethod
    def _session_row(cls, session: Mapping[str, Any]) -> dict[str, Any]:
        browse = session.get("file_browse") if isinstance(session.get("file_browse"), dict) else {}
        owner = browse.get("owner") if isinstance(browse.get("owner"), dict) else {}
        return {
            "id": session.get("id"),
            "state": browse.get("state") or session.get("state"),
            "busy": cls._busy_text(browse.get("busy")),
            "vm_name": session.get("vm_name"),
            "restore_point_id": session.get("restore_point_id"),
            "owner": owner.get("name"),
            "started_at": session.get("started_at"),
            "message": session.get("message"),
        }

    SESSION_COLUMNS = [
        ("id", "SESSION ID"),
        ("state", "STATE"),
        ("busy", "BUSY"),
        ("vm_name", "VM"),
        ("restore_point_id", "POINT ID"),
        ("owner", "OWNER"),
        ("started_at", "STARTED"),
        ("message", "MESSAGE"),
    ]
    VOLUME_COLUMNS = [
        ("id", "VOLUME"),
        ("place", "PLACE"),
        ("type", "TYPE"),
        ("label", "LABEL"),
        ("size", "SIZE"),
        ("state", "STATE"),
        ("device", "DEVICE"),
        ("reason", "REASON"),
    ]
    ENTRY_COLUMNS = [
        ("type", "TYPE"),
        ("size", "SIZE"),
        ("modified", "MODIFIED"),
        ("mode", "MODE"),
        ("owner", "OWNER"),
        ("name", "NAME"),
    ]

    @staticmethod
    def _session(deps: CommandDependencies, session_id: str, *, refresh: bool = False) -> dict[str, Any]:
        return deps.context.api_client.get(f"{API}/sessions/{session_id}", refresh=refresh)

    @staticmethod
    def _volumes_of(session: Mapping[str, Any]) -> list[dict[str, Any]]:
        browse = session.get("file_browse") if isinstance(session.get("file_browse"), dict) else {}
        if browse.get("state") != "ready":
            raise CliStructuredError(
                code="flr_session_not_ready",
                message=f"Session {session.get('id')} is {browse.get('state') or session.get('state')}, not ready",
                exit_code=INVALID_STATE,
            )
        return [volume for volume in browse.get("volumes") or [] if isinstance(volume, dict)]

    def _wait_ready(self, deps: CommandDependencies, session: dict[str, Any]) -> dict[str, Any]:
        try:
            return self._follow_opening(deps, session)
        except KeyboardInterrupt:
            session_id = session.get("id")
            raise CommandStopped(
                f"Stopped waiting for session {session_id}, which still opens on the server; "
                f"abr restore files close --session {session_id} closes it."
            ) from None

    def _follow_opening(self, deps: CommandDependencies, session: dict[str, Any]) -> dict[str, Any]:
        stream = sys.stderr
        shown = ""
        while True:
            browse = session.get("file_browse") if isinstance(session.get("file_browse"), dict) else {}
            state = str(browse.get("state") or "")
            line = f"{state}: {session.get('message') or browse.get('stage') or ''}".rstrip(": ")
            if line != shown:
                stream.write(line + "\n")
                stream.flush()
                shown = line
            if state in OPEN_STATES:
                return session
            time.sleep(POLL_SECONDS)
            session = self._session(deps, str(session["id"]), refresh=True)

    def _print_volumes(self, deps: CommandDependencies, session: Mapping[str, Any]) -> None:
        browse = session.get("file_browse") if isinstance(session.get("file_browse"), dict) else {}
        volumes = [volume for volume in browse.get("volumes") or [] if isinstance(volume, dict)]
        if deps.context.output == "json":
            deps.context.print_output({"id": session.get("id"), "os": browse.get("os") or [], "volumes": volumes})
            return
        for system in browse.get("os") or []:
            print(f"{system.get('id')}: {system_name(system)}")
        rows = [
            {
                **volume,
                "place": volume.get("mountpoint") or (f"{volume['drive']}:" if volume.get("drive") else ""),
                "size": human_size(volume.get("size")),
            }
            for volume in volumes
        ]
        deps.context.print_output({"items": rows}, self.VOLUME_COLUMNS)

    def open(self, args: argparse.Namespace) -> int:
        deps = CommandDependencies(args)
        secret = resolve_secret(getattr(args, "encryption_key", None), env_var=ENCRYPTION_KEY_ENV_VAR, prompt="Encryption key")
        payload = {
            "restore_point_id": args.restore_point,
            "repository": args.repo,
            "repository_id": args.repo_id,
            "encryption_key": str(secret or "").strip() or None,
        }
        session = deps.context.api_client.post(
            f"{API}/sessions", json={field: value for field, value in payload.items() if value}
        )
        if not args.wait:
            deps.context.print_output(self._session_row(session), self.SESSION_COLUMNS)
            return 0
        session = self._wait_ready(deps, session)
        if (session.get("file_browse") or {}).get("state") != "ready":
            deps.context.print_output(self._session_row(session), self.SESSION_COLUMNS)
            return INVALID_STATE
        print(f"Session {session['id']} is ready.", file=sys.stderr)
        self._print_volumes(deps, session)
        return 0

    def sessions(self, args: argparse.Namespace) -> int:
        deps = CommandDependencies(args)
        payload = deps.context.api_client.get(f"{API}/sessions", params={"ended": "true"} if args.ended else None)
        if deps.context.output == "json":
            deps.context.print_output(payload)
        else:
            rows = [self._session_row(session) for session in payload.get("items") or []]
            deps.context.print_output({"items": rows}, self.SESSION_COLUMNS)
        return 0

    def volumes(self, args: argparse.Namespace) -> int:
        deps = CommandDependencies(args)
        self._print_volumes(deps, self._session(deps, args.session))
        return 0

    def close(self, args: argparse.Namespace) -> int:
        deps = CommandDependencies(args)
        session = deps.context.api_client.delete(f"{API}/sessions/{args.session}")
        deps.context.print_output(self._session_row(session), self.SESSION_COLUMNS)
        return 0

    # ---- folders and search -------------------------------------------------------------------------------------

    def ls(self, args: argparse.Namespace) -> int:
        if not 1 <= args.limit <= 1000:
            raise _usage("--limit is 1 to 1000", limit=args.limit)
        deps = CommandDependencies(args)
        volumes = self._volumes_of(self._session(deps, args.session))
        volume_id, path = resolve_place(volumes, args.path)
        cursor = args.cursor
        pages = []
        while True:
            params = {"volume": volume_id, "path": path, "limit": args.limit, **({"cursor": cursor} if cursor else {})}
            page = deps.context.api_client.get(f"{API}/sessions/{args.session}/entries", params=params)
            pages.append(page)
            cursor = page.get("next_cursor")
            if not cursor or not args.all:
                break
        listing = {**pages[-1], "entries": [entry for page in pages for entry in page.get("entries") or []]}
        if deps.context.output == "json":
            deps.context.print_output(listing)
        else:
            deps.context.print_output({"items": [_entry_row(entry) for entry in listing["entries"]]}, self.ENTRY_COLUMNS)
            if cursor:
                print(f"{len(listing['entries'])} of {listing.get('total')} entries; the next page: --cursor "
                      f"{json.dumps(cursor)} (or --all)", file=sys.stderr)
        return 0

    def find(self, args: argparse.Namespace) -> int:
        deps = CommandDependencies(args)
        volumes = self._volumes_of(self._session(deps, args.session))
        volume_id, path = resolve_place(volumes, args.folder)
        body = {
            "volume": volume_id,
            "path": path,
            "pattern": args.pattern,
            "case_sensitive": bool(args.case_sensitive),
            "limit": args.limit,
            "seconds": args.seconds,
        }
        found = deps.context.api_client.post(
            f"{API}/sessions/{args.session}/find",
            json={key: value for key, value in body.items() if value is not None},
            timeout=SEARCH_TIMEOUT,
        )
        if deps.context.output == "json":
            deps.context.print_output(found)
            return 0
        volume = next((item for item in volumes if item.get("id") == volume_id), {"id": volume_id})
        rows = [_entry_row(match, place_name(volume, str(match.get("path") or ""))) for match in found.get("matches") or []]
        deps.context.print_output({"items": rows}, self.ENTRY_COLUMNS)
        if found.get("truncated"):
            reason = "the match limit" if found["truncated"] == "results" else "the time limit"
            print(f"The search stopped at {reason} after {found.get('folders')} folders: narrow it with --in, "
                  "or raise --limit or --seconds", file=sys.stderr)
        return 0

    # ---- selections and downloads -------------------------------------------------------------------------------

    @staticmethod
    def _selection(volumes: list[Mapping[str, Any]], paths: list[str]) -> list[dict[str, str]]:
        items = []
        for text in paths:
            volume_id, path = resolve_place(volumes, text)
            items.append({"volume": volume_id, "path": path})
        return items

    def size(self, args: argparse.Namespace) -> int:
        deps = CommandDependencies(args)
        items = self._selection(self._volumes_of(self._session(deps, args.session)), args.paths)
        body: dict[str, Any] = {"items": items, **({"seconds": args.seconds} if args.seconds is not None else {})}
        counted = deps.context.api_client.post(f"{API}/sessions/{args.session}/size", json=body, timeout=SEARCH_TIMEOUT)
        if deps.context.output == "json":
            deps.context.print_output(counted)
            return 0
        deps.context.print_output({**counted, "bytes": f"{human_size(counted.get('bytes'))} ({counted.get('bytes')} bytes)"})
        if counted.get("complete") is False:
            print("Counting stopped at its time limit: the numbers are too low; raise --seconds", file=sys.stderr)
        return 0

    def get(self, args: argparse.Namespace) -> int:
        deps = CommandDependencies(args)
        items = self._selection(self._volumes_of(self._session(deps, args.session)), args.paths)
        body: dict[str, Any] = {"items": items}
        if args.format:
            body["format"] = args.format
        if args.store:
            body["compression"] = "store"
        if args.file and args.file != "-" and not args.extract:
            self._refuse_existing(Path(args.file), force=bool(args.force))
        link = deps.context.api_client.post(f"{API}/sessions/{args.session}/downloads", json=body)
        if args.extract:
            result = self._extract(deps, link, Path(args.extract))
        else:
            result = self._write(deps, link, args.file or link["filename"], force=bool(args.force))
        if result.get("file") != "-":
            deps.context.print_output(result)
        return 0

    @staticmethod
    def _broke_off(exc: Exception) -> CliStructuredError:
        return CliStructuredError(
            code="download_broke_off",
            message=f"The download broke off: {exc}. Nothing complete was written; see the session log",
            exit_code=INVALID_STATE,
        )

    @staticmethod
    def _refuse_existing(target: Path, *, force: bool) -> None:
        if target.exists() and not force:
            raise _usage(f"{target} exists: give --force to replace it, or another --file", file=str(target))

    def _write(self, deps: CommandDependencies, link: Mapping[str, Any], file: str, *, force: bool) -> dict[str, Any]:
        written = 0
        if file == "-":
            sink = sys.stdout.buffer
            with deps.context.api_client.stream(link["url"], timeout=DOWNLOAD_TIMEOUT) as response:
                try:
                    for chunk in response.iter_content(1 << 20):
                        sink.write(chunk)
                        written += len(chunk)
                except requests.RequestException as exc:
                    raise self._broke_off(exc) from None
                except KeyboardInterrupt:
                    raise CommandStopped("Download stopped; the archive written to standard output is incomplete.") from None
            sink.flush()
            return {"file": "-", "bytes": written, "format": link["format"]}
        target = Path(file)
        self._refuse_existing(target, force=force)
        partial = target.with_name(f".{target.name}.part")
        try:
            with deps.context.api_client.stream(link["url"], timeout=DOWNLOAD_TIMEOUT) as response, open(partial, "wb") as out:
                for chunk in response.iter_content(1 << 20):
                    out.write(chunk)
                    written += len(chunk)
            os.replace(partial, target)
        except requests.HTTPError:
            partial.unlink(missing_ok=True)
            raise
        except requests.RequestException as exc:
            partial.unlink(missing_ok=True)
            raise self._broke_off(exc) from None
        except KeyboardInterrupt:
            partial.unlink(missing_ok=True)
            raise CommandStopped("Download stopped; nothing was written.") from None
        except BaseException:
            partial.unlink(missing_ok=True)
            raise
        return {"file": str(target), "bytes": written, "format": link["format"]}

    def _extract(self, deps: CommandDependencies, link: Mapping[str, Any], folder: Path) -> dict[str, Any]:
        folder.mkdir(parents=True, exist_ok=True)
        try:
            with deps.context.api_client.stream(link["url"], timeout=DOWNLOAD_TIMEOUT) as response:
                if link["format"] == "tar.gz":
                    return {"folder": str(folder), "entries": self._untar(response.raw, folder), "format": "tar.gz"}
                return {"folder": str(folder), "entries": self._unzip(response, folder), "format": "zip"}
        except requests.HTTPError:
            raise
        except (requests.RequestException, urllib3.exceptions.HTTPError, tarfile.ReadError, zipfile.BadZipFile) as exc:
            raise self._broke_off(exc) from None
        except KeyboardInterrupt:
            raise CommandStopped(f"Download stopped; what was unpacked into {folder} so far is incomplete.") from None

    @staticmethod
    def _untar(stream: BinaryIO, folder: Path) -> int:
        """Unpacks the tar.gz as it arrives; the data filter keeps every member inside the folder."""
        count = 0
        with tarfile.open(fileobj=stream, mode="r|gz") as archive:
            for member in archive:
                try:
                    archive.extract(member, folder, filter="data")
                    count += 1
                except tarfile.FilterError as exc:
                    print(f"Left out {member.name}: {exc}", file=sys.stderr)
        return count

    @staticmethod
    def _unzip(response: requests.Response, folder: Path) -> int:
        """A zip lists its members at its end: it is kept in a file of the folder until it is unpacked."""
        with tempfile.NamedTemporaryFile(dir=folder, prefix=".abr-download-", suffix=".zip") as kept:
            for chunk in response.iter_content(1 << 20):
                kept.write(chunk)
            kept.flush()
            with zipfile.ZipFile(kept.name) as archive:
                names = archive.namelist()
                archive.extractall(folder)
        return len(names)

