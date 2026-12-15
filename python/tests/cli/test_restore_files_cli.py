# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)
#
# abr restore files with a fake API client: how paths name volumes, the commands' requests and output, and
# downloads written to a file or unpacked into a folder.

from __future__ import annotations

import io
import json
import os
import tarfile
import tempfile
import unittest
import zipfile
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

import requests

from python.cli.cli_context import CliContext
from python.cli.cli_output_renderer import CliOutputRenderer
from python.cli.commands.restore_file_commands import place_name, resolve_place, system_name
from python.cli.errors import CliStructuredError, CommandStopped
from python.cli.exit_codes import INVALID_STATE
from python.cli.parsing.parser_builder import AltaStorParserBuilder

API = "api/v1/restore/files"
LINUX = {"id": "v2", "state": "mounted", "type": "ext4", "mountpoint": "/", "device": "/dev/sda2", "size": 8 << 30}
BOOT = {"id": "v1", "state": "mounted", "type": "ext4", "mountpoint": "/boot", "device": "/dev/sda1", "size": 1 << 30}
WINDOWS = {"id": "v3", "state": "mounted", "type": "ntfs", "drive": "C", "device": "/dev/sdb2", "size": 60 << 30}
DATA = {"id": "v4", "state": "mounted", "type": "xfs", "device": "/dev/sdc1", "size": 2 << 30}
LOCKED = {"id": "v5", "state": "locked", "type": "crypto_LUKS", "device": "/dev/sdd1", "reason": "a LUKS encrypted volume"}
VOLUMES = [BOOT, LINUX, WINDOWS, DATA, LOCKED]


def session(state: str = "ready", volumes=VOLUMES) -> dict:
    return {
        "id": "s-1",
        "state": "running",
        "vm_name": "web-01",
        "restore_point_id": "rp-1",
        "message": "Ready" if state == "ready" else "Opening the restore point",
        "file_browse": {"state": state, "owner": {"id": "u-1", "name": "remy"}, "volumes": volumes,
                        "os": [{"id": "os1", "type": "linux", "distro": "debian", "product": "13.8", "hostname": "web-01"}]},
    }


class FakeResponse:
    def __init__(self, chunks: list[bytes], *, broken: bool = False, stopped: bool = False) -> None:
        self.chunks = chunks
        self.broken = broken
        self.stopped = stopped
        self.raw = io.BytesIO(b"".join(chunks))

    def iter_content(self, size: int):
        yield from self.chunks
        if self.broken:
            raise requests.exceptions.ChunkedEncodingError("Response ended prematurely")
        if self.stopped:
            raise KeyboardInterrupt


class FakeApiClient:
    def __init__(self, states: list[str] | None = None, pages: list[dict] | None = None) -> None:
        self.calls: list[tuple] = []
        self.states = list(states or ["ready"])
        self.pages = list(pages or [])
        self.download = FakeResponse([b"archive"])

    def get(self, path: str, params=None, timeout=None, refresh=False):  # noqa: ANN001
        self.calls.append(("GET", path, params, refresh))
        if path == f"{API}/sessions/s-1":
            return session(self.states.pop(0) if len(self.states) > 1 else self.states[0])
        if path == f"{API}/sessions":
            return {"items": [session()]}
        if path.endswith("/entries"):
            return self.pages.pop(0)
        raise AssertionError(f"Unexpected GET {path}")

    def post(self, path: str, json=None, params=None, timeout=None):  # noqa: ANN001
        self.calls.append(("POST", path, json, timeout))
        if path == f"{API}/sessions":
            return session("starting")
        if path.endswith("/downloads"):
            return {"token": "t0k", "url": f"/{API}/downloads/t0k", "format": json.get("format") or "tar.gz",
                    "compression": "deflate", "filename": "web-01-20261202-010000.tar.gz", "items": len(json["items"]),
                    "expires_at": "2026-12-06T20:00:00Z"}
        if path.endswith("/find"):
            return {"volume": json["volume"], "path": json["path"], "truncated": "time", "folders": 9, "matches": [
                {"name": "nginx.conf", "path": "/nginx/nginx.conf", "type": "file", "size": 1200, "mode": 0o644,
                 "uid": 0, "gid": 0, "mtime_ns": 1_764_633_600_000_000_000}]}
        raise AssertionError(f"Unexpected POST {path}")

    def delete(self, path: str, *, json=None, params=None, timeout=None):  # noqa: ANN001
        self.calls.append(("DELETE", path))
        return {**session("ended"), "state": "completed", "message": "Closed by remy"}

    @contextmanager
    def stream(self, path: str, *, timeout=None):  # noqa: ANN001
        self.calls.append(("STREAM", path, timeout))
        yield self.download


class CliCase(unittest.TestCase):
    def run_cli(self, argv: list[str], client: FakeApiClient, output: str = "table") -> tuple[int, str, str]:
        args = AltaStorParserBuilder().build().parse_args(argv)
        context = CliContext(base_url="http://example.test", output=output, api_client=client,
                             output_renderer=CliOutputRenderer())
        out, err = io.StringIO(), io.StringIO()
        with patch("python.cli.commands.base.CliContext.from_args", return_value=context), \
                patch("python.cli.commands.restore_file_commands.time.sleep"), redirect_stdout(out), redirect_stderr(err):
            code = args.handler(args)
        return code, out.getvalue(), err.getvalue()


class PathTests(unittest.TestCase):
    def test_a_guest_path_goes_to_the_volume_mounted_deepest_above_it(self) -> None:
        self.assertEqual(resolve_place(VOLUMES, "/etc/hosts"), ("v2", "/etc/hosts"))
        self.assertEqual(resolve_place(VOLUMES, "/boot/grub/grub.cfg"), ("v1", "/grub/grub.cfg"))
        self.assertEqual(resolve_place(VOLUMES, "/boot"), ("v1", "/"))
        self.assertEqual(resolve_place(VOLUMES, "/bootstrap"), ("v2", "/bootstrap"))

    def test_a_drive_takes_either_slash_and_any_case(self) -> None:
        self.assertEqual(resolve_place(VOLUMES, "C:\\Users\\ann"), ("v3", "/Users/ann"))
        self.assertEqual(resolve_place(VOLUMES, "c:/Users"), ("v3", "/Users"))
        self.assertEqual(resolve_place(VOLUMES, "C:"), ("v3", "/"))

    def test_a_volume_id_names_a_volume_the_guest_does_not_mount(self) -> None:
        self.assertEqual(resolve_place(VOLUMES, "v4:/data/x"), ("v4", "/data/x"))
        self.assertEqual(resolve_place(VOLUMES, "v4:"), ("v4", "/"))

    def test_no_path_means_the_root_of_the_system_volume(self) -> None:
        self.assertEqual(resolve_place(VOLUMES, None), ("v2", "/"))
        self.assertEqual(resolve_place([DATA, LOCKED], None), ("v4", "/"))

    def test_a_path_that_names_no_volume_is_refused_with_a_hint(self) -> None:
        for volumes, text in ((VOLUMES, "D:/x"), (VOLUMES, "v9:/"), ([WINDOWS, DATA], "/etc"), ([WINDOWS, DATA], None),
                              (VOLUMES, "relative/path")):
            with self.subTest(text=text), self.assertRaises(CliStructuredError) as raised:
                resolve_place(volumes, text)
            self.assertEqual(raised.exception.code, "invalid_argument")

    def test_systems_are_named_as_people_know_them(self) -> None:
        self.assertEqual(system_name({"type": "linux", "distro": "debian", "product": "13.8", "hostname": "unknown"}),
                         "Debian 13.8")
        self.assertEqual(system_name({"type": "linux", "distro": "ubuntu", "product": "Ubuntu 24.04.1 LTS"}),
                         "Ubuntu 24.04.1 LTS")
        self.assertEqual(system_name({"type": "windows", "product": "Windows Server 2022 Standard", "hostname": "DC1"}),
                         "Windows Server 2022 Standard (DC1)")

    def test_paths_are_shown_as_the_guest_names_them(self) -> None:
        self.assertEqual(place_name(BOOT, "/grub"), "/boot/grub")
        self.assertEqual(place_name(LINUX, "/etc"), "/etc")
        self.assertEqual(place_name(LINUX, "/"), "/")
        self.assertEqual(place_name(WINDOWS, "/Users"), "C:/Users")
        self.assertEqual(place_name(DATA, "/x"), "v4:/x")


class CommandTests(CliCase):
    def test_open_waits_until_ready_and_lists_the_volumes(self) -> None:
        client = FakeApiClient(states=["starting", "starting", "ready"])
        code, out, err = self.run_cli(["restore", "files", "open", "--restore-point", "rp-1", "--repo", "copy", "--wait"],
                                      client)
        self.assertEqual(code, 0)
        self.assertEqual(client.calls[0], ("POST", f"{API}/sessions", {"restore_point_id": "rp-1", "repository": "copy"}, None))
        self.assertTrue(all(call[3] for call in client.calls[1:]), "polling is a background refresh")
        self.assertIn("Session s-1 is ready.", err)
        self.assertIn("os1: Debian 13.8 (web-01)", out)
        self.assertIn("/boot", out)
        self.assertIn("a LUKS encrypted volume", out)

    def test_open_wait_stopped_with_ctrl_c_says_the_session_still_opens_and_how_to_close_it(self) -> None:
        client = FakeApiClient(states=["starting", "starting", "ready"])
        args = AltaStorParserBuilder().build().parse_args(["restore", "files", "open", "--restore-point", "rp-1", "--wait"])
        context = CliContext(base_url="http://example.test", output="table", api_client=client, output_renderer=CliOutputRenderer())

        with patch("python.cli.commands.base.CliContext.from_args", return_value=context), patch(
            "python.cli.commands.restore_file_commands.time.sleep", side_effect=KeyboardInterrupt
        ), redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()), self.assertRaises(CommandStopped) as stopped:
            args.handler(args)

        self.assertEqual(
            str(stopped.exception),
            "Stopped waiting for session s-1, which still opens on the server; abr restore files close --session s-1 closes it.",
        )

    def test_open_that_fails_exits_with_the_invalid_state_code(self) -> None:
        client = FakeApiClient(states=["failed"])
        code, out, _ = self.run_cli(["restore", "files", "open", "--restore-point", "rp-1", "--wait"], client)
        self.assertEqual(code, INVALID_STATE)
        self.assertIn("failed", out)

    def test_ls_follows_every_page_with_all(self) -> None:
        pages = [
            {"volume": "v2", "path": "/etc", "total": 2, "next_cursor": "a",
             "entries": [{"name": "a", "type": "folder", "mode": 0o755, "uid": 0, "gid": 0}]},
            {"volume": "v2", "path": "/etc", "total": 2, "next_cursor": None,
             "entries": [{"name": "b", "type": "link", "link": "/etc/a", "mode": 0o777, "uid": 0, "gid": 0}]},
        ]
        client = FakeApiClient(pages=pages)
        code, out, _ = self.run_cli(["restore", "files", "ls", "--session", "s-1", "/etc", "--all"], client, "json")
        self.assertEqual(code, 0)
        self.assertEqual([entry["name"] for entry in json.loads(out)["entries"]], ["a", "b"])
        listed = [call for call in client.calls if call[1].endswith("/entries")]
        self.assertEqual([call[2].get("cursor") for call in listed], [None, "a"])

    def test_ls_shows_one_page_and_says_how_to_get_the_next(self) -> None:
        pages = [{"volume": "v2", "path": "/", "total": 3, "next_cursor": "bin", "entries": [
            {"name": "bin", "type": "link", "link": "usr/bin", "mode": 0o777, "uid": 0, "gid": 0}]}]
        code, out, err = self.run_cli(["restore", "files", "ls", "--session", "s-1", "--limit", "1"], FakeApiClient(pages=pages))
        self.assertEqual(code, 0)
        self.assertIn("lrwxrwxrwx", out)
        self.assertIn("bin -> usr/bin", out)
        self.assertIn('the next page: --cursor "bin"', err)

    def test_find_shows_matches_as_the_guest_names_them_and_says_why_it_stopped(self) -> None:
        client = FakeApiClient()
        code, out, err = self.run_cli(["restore", "files", "find", "--session", "s-1", "*.conf", "--in", "/etc",
                                       "--seconds", "5"], client)
        self.assertEqual(code, 0)
        post = next(call for call in client.calls if call[0] == "POST")
        self.assertEqual(post[2], {"volume": "v2", "path": "/etc", "pattern": "*.conf", "case_sensitive": False,
                                   "seconds": 5})
        self.assertIn("/nginx/nginx.conf", out)
        self.assertIn("the time limit", err)

    def test_size_sends_the_seconds_it_is_given_zero_included(self) -> None:
        for seconds, sent in (("0", {"seconds": 0}), ("5", {"seconds": 5}), (None, {})):
            with self.subTest(seconds=seconds):
                client = FakeApiClient()
                client.post = lambda path, json=None, params=None, timeout=None, client=client: (
                    client.calls.append(("POST", path, json, timeout))
                    or {"files": 1, "folders": 0, "links": 0, "others": 0, "bytes": 1, "unreadable": 0,
                        "complete": True, "seconds": 0.1}
                )
                argv = ["restore", "files", "size", "--session", "s-1", "/etc"] + (["--seconds", seconds] if seconds else [])
                self.run_cli(argv, client, "json")
                post = next(call for call in client.calls if call[0] == "POST")
                self.assertEqual({key: post[2][key] for key in ("seconds",) if key in post[2]}, sent)

    def test_sessions_show_what_holds_each_one(self) -> None:
        client = FakeApiClient()
        downloading = session()
        downloading["file_browse"]["busy"] = {"request": "download", "filename": "web-01.tar.gz", "bytes": 3 << 20}
        client.get = lambda path, params=None, timeout=None, refresh=False: {"items": [downloading, session()]}
        code, out, _ = self.run_cli(["restore", "files", "sessions"], client)
        self.assertEqual(code, 0)
        self.assertIn("BUSY", out)
        self.assertIn("download 3.0 MB", out)

    def test_close_deletes_the_session(self) -> None:
        client = FakeApiClient()
        code, out, _ = self.run_cli(["restore", "files", "close", "--session", "s-1"], client)
        self.assertEqual((code, client.calls), (0, [("DELETE", f"{API}/sessions/s-1")]))
        self.assertIn("Closed by remy", out)

    def test_every_files_command_names_its_function(self) -> None:
        parser = AltaStorParserBuilder().build()
        args = parser.parse_args(["restore", "files", "get", "--session", "s-1", "/etc", "--file", "x.tar.gz"])
        self.assertEqual((args.command, args.function_id, args.file), ("restore files get", "restore.files_download", "x.tar.gz"))
        args = parser.parse_args(["restore", "files", "ls", "--session", "s-1", "--output", "json"])
        self.assertEqual((args.function_id, args.output), ("restore.files_browse", "json"))


class DownloadTests(CliCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)

    def test_get_writes_the_archive_to_the_file_and_asks_for_the_format(self) -> None:
        client = FakeApiClient()
        target = self.folder / "web.zip"
        code, out, _ = self.run_cli(["restore", "files", "get", "--session", "s-1", "/etc", "C:/Users", "--file",
                                     str(target), "--format", "zip", "--store"], client, "json")
        self.assertEqual(code, 0)
        self.assertEqual(target.read_bytes(), b"archive")
        asked = next(call for call in client.calls if call[0] == "POST")
        self.assertEqual(asked[2], {"items": [{"volume": "v2", "path": "/etc"}, {"volume": "v3", "path": "/Users"}],
                                    "format": "zip", "compression": "store"})
        self.assertEqual(json.loads(out)["bytes"], 7)
        self.assertIn(("STREAM", f"/{API}/downloads/t0k", 330), client.calls)

    def test_get_does_not_replace_a_file_without_force(self) -> None:
        target = self.folder / "web.tar.gz"
        target.write_bytes(b"keep")
        with self.assertRaises(CliStructuredError):
            self.run_cli(["restore", "files", "get", "--session", "s-1", "/etc", "--file", str(target)], FakeApiClient())
        self.assertEqual(target.read_bytes(), b"keep")
        self.run_cli(["restore", "files", "get", "--session", "s-1", "/etc", "--file", str(target), "--force"],
                     FakeApiClient())
        self.assertEqual(target.read_bytes(), b"archive")

    def test_an_existing_file_without_force_is_refused_before_a_link_is_asked_for(self) -> None:
        target = self.folder / "web.tar.gz"
        target.write_bytes(b"keep")
        client = FakeApiClient()

        with self.assertRaises(CliStructuredError) as refused:
            self.run_cli(["restore", "files", "get", "--session", "s-1", "/etc", "--file", str(target)], client)

        self.assertEqual(refused.exception.exit_code, 2)
        self.assertFalse([call for call in client.calls if call[0] == "POST"])
        self.assertEqual(target.read_bytes(), b"keep")

    def test_a_download_to_the_offered_name_still_asks_for_its_link_first(self) -> None:
        client = FakeApiClient()
        here = os.getcwd()
        os.chdir(self.folder)
        self.addCleanup(os.chdir, here)

        code, _out, _err = self.run_cli(["restore", "files", "get", "--session", "s-1", "/etc"], client)

        self.assertEqual(code, 0)
        self.assertEqual(len([call for call in client.calls if call[0] == "POST"]), 1)
        self.assertEqual((self.folder / "web-01-20261202-010000.tar.gz").read_bytes(), b"archive")

    def test_a_download_that_breaks_off_leaves_no_file(self) -> None:
        client = FakeApiClient()
        client.download = FakeResponse([b"half"], broken=True)
        target = self.folder / "web.tar.gz"
        with self.assertRaises(CliStructuredError) as raised:
            self.run_cli(["restore", "files", "get", "--session", "s-1", "/etc", "--file", str(target)], client)
        self.assertEqual(raised.exception.code, "download_broke_off")
        self.assertEqual(list(self.folder.iterdir()), [])

    def test_a_download_stopped_with_ctrl_c_says_so_and_leaves_no_file(self) -> None:
        client = FakeApiClient()
        client.download = FakeResponse([b"half"], stopped=True)
        target = self.folder / "all.tar"

        with self.assertRaises(CommandStopped) as stopped:
            self.run_cli(["restore", "files", "get", "--session", "s-1", "/etc", "--file", str(target)], client)

        self.assertEqual(str(stopped.exception), "Download stopped; nothing was written.")
        self.assertEqual(list(self.folder.iterdir()), [])

    def test_a_download_to_standard_output_stopped_with_ctrl_c_says_the_archive_is_incomplete(self) -> None:
        client = FakeApiClient()
        client.download = FakeResponse([b"half"], stopped=True)
        args = AltaStorParserBuilder().build().parse_args(["restore", "files", "get", "--session", "s-1", "/etc", "--file", "-"])
        context = CliContext(base_url="http://example.test", output="table", api_client=client, output_renderer=CliOutputRenderer())
        sink = io.BytesIO()
        stdout = io.TextIOWrapper(sink)

        with patch("python.cli.commands.base.CliContext.from_args", return_value=context), redirect_stdout(
            stdout
        ), self.assertRaises(CommandStopped) as stopped:
            args.handler(args)

        self.assertEqual(sink.getvalue(), b"half")

        self.assertEqual(str(stopped.exception), "Download stopped; the archive written to standard output is incomplete.")

    def test_an_extract_stopped_with_ctrl_c_names_the_folder_it_left_incomplete(self) -> None:
        client = FakeApiClient()
        client.download = FakeResponse([b"PK"], stopped=True)
        out = self.folder / "out"

        with self.assertRaises(CommandStopped) as stopped:
            self.run_cli(["restore", "files", "get", "--session", "s-1", "/etc", "--extract", str(out), "--format", "zip"], client)

        self.assertEqual(str(stopped.exception), f"Download stopped; what was unpacked into {out} so far is incomplete.")
        self.assertEqual(list(out.iterdir()), [])

    def test_extract_unpacks_a_tar_gz_and_leaves_out_links_out_of_the_folder(self) -> None:
        archive = io.BytesIO()
        with tarfile.open(fileobj=archive, mode="w:gz", format=tarfile.PAX_FORMAT) as tar:
            data = b"127.0.0.1 localhost\n"
            member = tarfile.TarInfo("etc/hosts")
            member.size = len(data)
            tar.addfile(member, io.BytesIO(data))
            escape = tarfile.TarInfo("etc/passwd-link")
            escape.type, escape.linkname = tarfile.SYMTYPE, "/etc/passwd"
            tar.addfile(escape)
        client = FakeApiClient()
        client.download = FakeResponse([archive.getvalue()])
        code, out, err = self.run_cli(["restore", "files", "get", "--session", "s-1", "/etc", "--extract",
                                       str(self.folder / "out")], client, "json")
        self.assertEqual(code, 0)
        self.assertEqual((self.folder / "out/etc/hosts").read_bytes(), b"127.0.0.1 localhost\n")
        self.assertFalse((self.folder / "out/etc/passwd-link").exists())
        self.assertIn("Left out etc/passwd-link", err)
        self.assertEqual((json.loads(out)["entries"], json.loads(out)["format"]), (1, "tar.gz"))

    def test_extract_of_what_is_not_gzip_is_a_broken_download(self) -> None:
        client = FakeApiClient()
        client.download = FakeResponse([b"not an archive" * 100])
        with self.assertRaises(CliStructuredError) as raised:
            self.run_cli(["restore", "files", "get", "--session", "s-1", "/etc", "--extract",
                          str(self.folder / "out")], client)
        self.assertEqual((raised.exception.code, raised.exception.exit_code), ("download_broke_off", 4))

    def test_the_formats_are_tar_gz_and_zip(self) -> None:
        with self.assertRaises(SystemExit), redirect_stderr(io.StringIO()):
            AltaStorParserBuilder().build().parse_args(
                ["restore", "files", "get", "--session", "s-1", "/etc", "--format", "tar"])

    def test_extract_unpacks_a_zip_and_removes_the_kept_archive(self) -> None:
        archive = io.BytesIO()
        with zipfile.ZipFile(archive, "w") as zipped:
            zipped.writestr("C/Users/ann/notes.txt", "hello")
        client = FakeApiClient()
        client.download = FakeResponse([archive.getvalue()])
        out_folder = self.folder / "out"
        code, _, _ = self.run_cli(["restore", "files", "get", "--session", "s-1", "C:/Users/ann", "--format", "zip",
                                   "--extract", str(out_folder)], client, "json")
        self.assertEqual(code, 0)
        self.assertEqual((out_folder / "C/Users/ann/notes.txt").read_text(), "hello")
        self.assertEqual([path.name for path in out_folder.iterdir()], ["C"])


if __name__ == "__main__":
    unittest.main()
