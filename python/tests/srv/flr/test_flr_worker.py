# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)
#
# The FLR worker's commands without libguestfs: a fake handle reads a local folder as the appliance would read a
# mounted volume, and the host's GNU tar stands in for tar_out. The client and the worker's command loop talk over
# a real socket pair. The image tests run the same commands on disks served by nbdkit-abr-plugin.

from __future__ import annotations

import io
import os
import shutil
import socket
import stat
import subprocess
import tarfile
import tempfile
import threading
import time
import unittest
import zipfile
import zlib
from pathlib import Path
from unittest.mock import patch

from python.srv.flr import worker
from python.srv.flr.worker import Channel, Item, Session, Volume, Worker, WorkerError
from python.srv.services import flr_worker
from python.srv.services.flr_worker import FlrWorker, FlrWorkerError, WorkerSettings
from python.srv.services.restore_chains import ChainLayer, DiskChain, PluginArguments

MOUNT = "/v1"


def stat_of(path: str) -> dict:
    st = os.lstat(path)
    fields = {
        "st_dev": st.st_dev, "st_ino": st.st_ino, "st_mode": st.st_mode, "st_nlink": st.st_nlink,
        "st_uid": st.st_uid, "st_gid": st.st_gid, "st_rdev": st.st_rdev, "st_size": st.st_size,
    }
    for which in ("atime", "mtime", "ctime"):
        nanoseconds = getattr(st, f"st_{which}_ns")
        fields[f"st_{which}_sec"], fields[f"st_{which}_nsec"] = divmod(nanoseconds, 1_000_000_000)
    return fields


class FakeGuest:
    """The libguestfs calls the worker makes, on a local folder mounted at /v1 of a pretend appliance."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.cancelled = 0

    def local(self, path: str) -> str:
        if path != MOUNT and not path.startswith(MOUNT + "/"):
            raise RuntimeError(f"{path}: No such file or directory")
        return str(self.root) + path[len(MOUNT):]

    def realpath(self, path: str) -> str:
        # Like the daemon's realpath: absolute links resolve from the appliance's root, where only /v1 exists.
        parts, current, hops = [part for part in path.split("/") if part], [], 0
        while parts:
            part = parts.pop(0)
            candidate = "/" + "/".join(current + [part])
            local = self.local(candidate)
            if os.path.islink(local):
                hops += 1
                if hops > 40:
                    raise RuntimeError(f"realpath: {path}: Too many levels of symbolic links")
                target = os.readlink(local)
                current = [] if target.startswith("/") else current
                parts = [item for item in target.split("/") if item] + parts
                continue
            if not os.path.exists(local):
                raise RuntimeError(f"realpath: {candidate}: No such file or directory")
            current.append(part)
        return "/" + "/".join(current)

    def lstatns(self, path: str) -> dict:
        try:
            return stat_of(self.local(path))
        except FileNotFoundError:
            raise RuntimeError(f"lstatns: {path}: No such file or directory") from None

    def lstatnslist(self, path: str, names: list[str]) -> list[dict]:
        found = []
        for name in names:
            try:
                found.append(stat_of(os.path.join(self.local(path), name)))
            except OSError:
                found.append({**dict.fromkeys(stat_of(self.local(path)), 0), "st_ino": -1})
        return found

    def readlink(self, path: str) -> str:
        return os.readlink(self.local(path))

    def readlinklist(self, path: str, names: list[str]) -> list[str]:
        return [os.readlink(os.path.join(self.local(path), name)) for name in names]

    def ls0(self, path: str, target: str) -> None:
        local = self.local(path)
        if not os.path.isdir(local):
            raise RuntimeError(f"ls0: opendir: {path}: Not a directory")
        with open(target, "wb") as out:
            out.write(b"\0".join(os.listdir(os.fsencode(local))) + b"\0")

    def readdir(self, path: str) -> list[dict]:
        found = [{"ino": 0, "ftyp": "d", "name": "."}, {"ino": 0, "ftyp": "d", "name": ".."}]
        for entry in os.scandir(os.fsencode(self.local(path))):
            name = entry.name.decode("utf-8")  # raises as the binding does on a name that is not UTF-8
            mode = entry.stat(follow_symlinks=False).st_mode
            ftyp = "d" if stat.S_ISDIR(mode) else "l" if stat.S_ISLNK(mode) else "r" if stat.S_ISREG(mode) else "?"
            found.append({"ino": entry.inode(), "ftyp": ftyp, "name": name})
        return found

    def lgetxattrs(self, path: str) -> list[dict]:
        local = self.local(path)
        return [{"attrname": name, "attrval": os.getxattr(local, name, follow_symlinks=False)}
                for name in os.listxattr(local, follow_symlinks=False)]

    def acl_get_file(self, path: str, which: str) -> str:
        raise RuntimeError("acl_get_file: Operation not supported")

    def tar_out(self, path: str, target: str, **_options: bool) -> None:
        with open(target, "wb") as out:
            done = subprocess.run(
                ["tar", "-C", self.local(path), "--numeric-owner", "--xattrs", "--format=posix", "-cf", "-", "."],
                stdout=out, stderr=subprocess.PIPE,
            )
        if done.returncode:
            raise RuntimeError(f"tar_out: tar subcommand failed: {done.stderr.decode()}")

    def download(self, path: str, target: str) -> None:
        with open(self.local(path), "rb") as source, open(target, "wb") as out:
            out.write(source.read())

    def user_cancel(self) -> None:
        self.cancelled += 1


def make_tree(root: Path) -> None:
    (root / "etc").mkdir()
    (root / "etc" / "hostname").write_text("guest\n")
    (root / "etc" / "Notes.TXT").write_text("notes\n")
    many = root / "data" / "many"
    many.mkdir(parents=True)
    for index in range(2500):
        (many / f"f{index:04d}.txt").write_text(f"file {index}\n")
    (root / "data" / "Apple").write_text("a")
    (root / "data" / "banana").write_text("b")
    (root / "data" / "hello.txt").write_bytes(b"hello world\n")
    (root / "data" / "empty").mkdir()
    os.link(root / "data" / "hello.txt", root / "data" / "hard.txt")
    os.symlink("hello.txt", root / "data" / "link")
    os.symlink("/data/many", root / "data" / "abs-link")
    os.symlink("loop-b", root / "data" / "loop-a")
    os.symlink("loop-a", root / "data" / "loop-b")
    os.chmod(root / "data" / "hello.txt", 0o640)
    try:
        os.setxattr(root / "data" / "hello.txt", "user.flr", b"tagged")
    except OSError:
        pass


class SessionFixture(unittest.TestCase):
    def setUp(self) -> None:
        self.folder = tempfile.TemporaryDirectory()
        base = Path(self.folder.name)
        self.root = base / "volume"
        self.root.mkdir()
        self.work = base / "work"
        self.work.mkdir()
        make_tree(self.root)
        self.events: list[tuple] = []
        self.session = Session(lambda name, **fields: self.events.append((name, fields)))
        self.session.g = FakeGuest(self.root)
        self.session.work = str(self.work)
        self.volume = Volume(id="v1", device="/dev/sda1", type="ext4", state="mounted", mount=MOUNT, mountpoint="/")
        self.session.volumes = [self.volume]
        worker.archive_roots(self.session.volumes)

    def tearDown(self) -> None:
        self.folder.cleanup()

    def archive(self, items: list[dict], archive_format: str, **options: str) -> tuple[dict, bytes]:
        reader, writer = os.pipe()
        data = bytearray()

        def drain() -> None:
            with os.fdopen(reader, "rb") as pipe:
                data.extend(pipe.read())

        thread = threading.Thread(target=drain)
        thread.start()
        result = self.session.archive({"items": items, "format": archive_format, **options}, writer)
        thread.join()
        return result, bytes(data)


class PathTests(unittest.TestCase):
    def test_paths_are_absolute_and_plain(self) -> None:
        self.assertEqual(worker.normalize("etc//ssh/"), "/etc/ssh")
        self.assertEqual(worker.normalize("/a/../../b"), "/b")
        self.assertEqual(worker.normalize("//"), "/")
        with self.assertRaises(WorkerError) as caught:
            worker.normalize("/a\0b")
        self.assertEqual(caught.exception.code, "bad_request")

    def test_a_pattern_without_wildcards_finds_names_that_contain_it(self) -> None:
        matches = worker.name_matcher("notes", case_sensitive=False)
        self.assertTrue(matches("Notes.TXT"))
        self.assertFalse(worker.name_matcher("notes", case_sensitive=True)("Notes.TXT"))
        self.assertTrue(worker.name_matcher("*.conf", case_sensitive=False)("sshd.CONF"))
        with self.assertRaises(WorkerError):
            worker.name_matcher("a/b", case_sensitive=False)

    def test_names_sort_without_case_and_mark_what_is_not_utf8(self) -> None:
        names = worker.decode_names(b"b\0A\0.\0..\0bad\xff\0a\0")
        self.assertEqual([name.text for name in names], ["A", "a", "b", "bad�"])
        self.assertEqual([name.readable for name in names], [True, True, True, False])

    def test_ntfs_junctions_become_paths_of_the_volume(self) -> None:
        volume = Volume(id="v1", device="/dev/sda2", type="ntfs", mount="/v1")
        self.assertEqual(volume.guest_link("/sysroot/v1/Users"), "/Users")
        self.assertEqual(volume.guest_link("/sysroot/v1"), "/")
        self.assertEqual(volume.guest_link("/sysroot/v12/Users"), "/sysroot/v12/Users")
        self.assertEqual(volume.guest_link("../lib"), "../lib")

    def test_tar_errors_name_the_members_tar_could_not_read(self) -> None:
        message = ("tar_out: tar subcommand failed on directory: /v1/Windows: tar: ./a b/c.dll: Cannot open: "
                   "Operation not supported\ntar: ./d: Read error at byte 0: Input/output error\n"
                   "tar: Exiting with failure status due to previous errors")
        self.assertEqual(
            worker.tar_errors(message),
            [("a b/c.dll", "Cannot open: Operation not supported"), ("d", "Read error at byte 0: Input/output error")],
        )

    def test_guest_errors_get_codes(self) -> None:
        cases = {
            "lstatns: /v1/x: No such file or directory": "not_found",
            "ls0: opendir: /v1/f: Not a directory": "not_a_folder",
            "operation cancelled by user": "cancelled",
            "something else broke": "failed",
        }
        for message, code in cases.items():
            self.assertEqual(worker.guest_error(RuntimeError(message), "v1:/x").code, code)
        self.assertEqual(worker.guest_error(UnicodeDecodeError("utf-8", b"\xff", 0, 1, "bad"), "x").code,
                         "unreadable_name")


class ArchiveRootTests(unittest.TestCase):
    def test_volumes_go_where_the_guest_has_them(self) -> None:
        volumes = [
            Volume(id="v1", device="/dev/sda2", type="ntfs", drive="c"),
            Volume(id="v2", device="/dev/vg/root", type="ext4", mountpoint="/"),
            Volume(id="v3", device="/dev/sda1", type="ext4", mountpoint="/boot/efi"),
            Volume(id="v4", device="/dev/sdb1", type="ntfs", label="System Reserved"),
            Volume(id="v5", device="btrfsvol:/dev/sdc/@snap", type="btrfs", label="data", subvolume="@snap"),
            Volume(id="v6", device="/dev/sdd1", type="ext4", mountpoint="/"),
        ]
        worker.archive_roots(volumes)
        self.assertEqual(
            [volume.archive_root for volume in volumes],
            ["C", "", "boot/efi", "volumes/System_Reserved", "volumes/data-@snap", "volumes/v6"],
        )

    def test_no_mount_point_or_label_leads_out_of_the_archive(self) -> None:
        cases = [
            ({"mountpoint": "/../../etc/cron.d"}, "__/__/etc/cron.d"),
            ({"mountpoint": "/data/..\\..\\x/./y"}, "data/__\\__\\x/_/y"),
            ({"mountpoint": "/\\\\server\\share"}, "_\\server\\share"),
            ({"mountpoint": "/C:/Windows"}, "C_/Windows"),
            ({"mountpoint": "/.."}, "__"),
            ({"mountpoint": "/__"}, "__-v6"),
            ({"label": ".."}, "volumes/__"),
            ({"label": "."}, "volumes/_"),
            ({"label": "../../etc"}, "volumes/.._.._etc"),
        ]
        volumes = [Volume(id=f"v{number}", device="/dev/sda1", type="ext4", **given)
                   for number, (given, _) in enumerate(cases, start=1)]
        worker.archive_roots(volumes)
        self.assertEqual([volume.archive_root for volume in volumes], [root for _, root in cases])

    def test_ordinary_names_stay_as_they_are(self) -> None:
        for name in ("mnt/my\\040disk", "etc/system-systemd\\x2dcryptsetup.slice", "a..b", "..hidden", ".bashrc", "...",
                     "... etc/x", "x/y..", "Users/ann/Звіт за рік.txt", "srv/10:30.log", "a//b", "bad\udcff", "x\n..y"):
            with self.subTest(name):
                self.assertEqual(worker.safe_name(name), name)

    def test_a_safe_name_stays_the_same_when_checked_again(self) -> None:
        for name in ("..", "../..", "/..", "\\..\\x", "C:\\..", ".. /x", "a/. /b", "C:..", "//x"):
            with self.subTest(name):
                safe = worker.safe_name(name)
                self.assertNotEqual(safe, name)
                self.assertEqual(worker.safe_name(safe), safe)
                self.assertFalse({"..", "."} & {part.strip() for part in safe.replace("\\", "/").split("/")})
                self.assertNotIn(safe[:1], ("/", "\\"))

    def test_a_selection_drops_what_a_selected_folder_holds(self) -> None:
        volume = Volume(id="v1", device="/dev/sda1", type="ext4")
        other = Volume(id="v2", device="/dev/sdb1", type="ext4")
        folder, regular = {"st_mode": stat.S_IFDIR | 0o755}, {"st_mode": stat.S_IFREG | 0o644}
        items = [
            Item(volume, "/etc/ssh/sshd_config", regular),
            Item(volume, "/etc", folder),
            Item(volume, "/etcetera", regular),
            Item(other, "/etc/hosts", regular),
            Item(volume, "/etc", folder),
        ]
        kept = worker.without_nested(items)
        self.assertEqual([(item.volume.id, item.path) for item in kept],
                         [("v1", "/etc"), ("v1", "/etcetera"), ("v2", "/etc/hosts")])


class PluginCommandTests(unittest.TestCase):
    SPEC = {"plugin": "/opt/nbdkit-abr-plugin.so", "cache_size": "256M", "cache_chunks": 64}

    def test_disks_are_read_with_the_block_cache_and_secrets_on_pipes(self) -> None:
        disk = {"name": "scsi0", "parameters": ["folder=/srv/abr", "chain=s1/scsi0,s2/scsi0"], "secrets": {"key": "k"}}
        command, secrets = worker.plugin_command(disk, self.SPEC, "/run/flr/disk0.sock")
        self.assertEqual(command[:6], ["nbdkit", "-f", "-r", "-U", "/run/flr/disk0.sock", "--exit-with-parent"])
        self.assertEqual(command[6:], ["/opt/nbdkit-abr-plugin.so", "folder=/srv/abr", "chain=s1/scsi0,s2/scsi0",
                                       "read-mode=cache", "cache-size=256M", "cache-chunks=64"])
        self.assertEqual(secrets, {"key": "k"})

    def test_a_secret_among_the_parameters_is_refused(self) -> None:
        disk = {"name": "scsi0", "parameters": ["folder=/srv/abr", "chain=full", "key=plain"]}
        with self.assertRaises(WorkerError) as caught:
            worker.plugin_command(disk, self.SPEC, "/run/flr/disk0.sock")
        self.assertEqual(caught.exception.code, "bad_request")

    def test_parameters_given_by_the_caller_stay(self) -> None:
        disk = {"name": "scsi0", "parameters": ["folder=/srv/abr", "chain=full", "read-mode=ahead"]}
        command, _ = worker.plugin_command(disk, self.SPEC, "/s")
        self.assertIn("read-mode=ahead", command)
        self.assertNotIn("read-mode=cache", command)


class ListTests(SessionFixture):
    def test_a_large_folder_comes_in_pages(self) -> None:
        names, cursor, pages = [], None, 0
        while True:
            page = self.session.list({"volume": "v1", "path": "/data/many", "cursor": cursor})
            self.assertEqual(page["total"], 2500)
            names += [entry["name"] for entry in page["entries"]]
            pages += 1
            cursor = page["next_cursor"]
            if cursor is None:
                break
        self.assertEqual(pages, 3)
        self.assertEqual(names, [f"f{index:04d}.txt" for index in range(2500)])

    def test_entries_have_type_size_mode_times_and_link_targets(self) -> None:
        page = self.session.list({"volume": "v1", "path": "/data", "limit": 100})
        entries = {entry["name"]: entry for entry in page["entries"]}
        self.assertEqual([entry["name"] for entry in page["entries"]][:3], ["abs-link", "Apple", "banana"])
        self.assertEqual(entries["hello.txt"]["type"], "file")
        self.assertEqual(entries["hello.txt"]["size"], 12)
        self.assertEqual(entries["hello.txt"]["mode"], 0o640)
        self.assertGreater(entries["hello.txt"]["mtime_ns"], 0)
        self.assertEqual(entries["many"]["type"], "folder")
        self.assertEqual(entries["link"], {**entries["link"], "type": "link", "link": "hello.txt"})

    def test_a_name_that_is_not_utf8_is_listed_but_marked(self) -> None:
        with open(os.path.join(os.fsencode(self.root), b"data", b"bad\xff.txt"), "wb") as handle:
            handle.write(b"x")
        page = self.session.list({"volume": "v1", "path": "/data", "limit": 1000})
        bad = next(entry for entry in page["entries"] if entry["name"].startswith("bad"))
        self.assertEqual(bad, {"name": "bad�.txt", "type": "unknown", "unreadable_name": True})

    def test_links_resolve_inside_the_volume(self) -> None:
        page = self.session.list({"volume": "v1", "path": "/data/abs-link", "limit": 1})
        self.assertEqual(page["path"], "/data/many")
        with self.assertRaises(WorkerError) as caught:
            self.session.list({"volume": "v1", "path": "/data/loop-a"})
        self.assertEqual(caught.exception.code, "link_loop")

    def test_wrong_paths_and_volumes_are_refused_with_codes(self) -> None:
        for message, code in (
            ({"volume": "v1", "path": "/nothing"}, "not_found"),
            ({"volume": "v1", "path": "/data/hello.txt"}, "not_a_folder"),
            ({"volume": "v9", "path": "/"}, "unknown_volume"),
            ({"volume": "v1", "path": "/data", "limit": 0}, "bad_request"),
        ):
            with self.assertRaises(WorkerError) as caught:
                self.session.list(message)
            self.assertEqual(caught.exception.code, code, message)

    def test_a_volume_that_did_not_mount_cannot_be_listed(self) -> None:
        self.volume.state, self.volume.reason = "unreadable", "it did not mount: wrong fs type"
        with self.assertRaises(WorkerError) as caught:
            self.session.list({"volume": "v1", "path": "/"})
        self.assertEqual(caught.exception.code, "volume_unreadable")
        self.assertIn("wrong fs type", caught.exception.message)


class EntryFindSizeTests(SessionFixture):
    def test_details_of_a_file_and_of_a_link_itself(self) -> None:
        details = self.session.entry({"volume": "v1", "path": "/data/hello.txt"})
        self.assertEqual((details["name"], details["path"], details["nlink"]), ("hello.txt", "/data/hello.txt", 2))
        names = [xattr["name"] for xattr in details["xattrs"]]
        if names:
            self.assertEqual(details["xattrs"][names.index("user.flr")]["value"], "dGFnZ2Vk")
        link = self.session.entry({"volume": "v1", "path": "/data/link"})
        self.assertEqual((link["type"], link["link"]), ("link", "hello.txt"))

    def test_find_walks_below_a_folder_by_name(self) -> None:
        found = self.session.find({"volume": "v1", "path": "/", "pattern": "notes"})
        self.assertEqual([match["path"] for match in found["matches"]], ["/etc/Notes.TXT"])
        self.assertIsNone(found["truncated"])
        limited = self.session.find({"volume": "v1", "path": "/data", "pattern": "f1*", "limit": 10})
        self.assertEqual(len(limited["matches"]), 10)
        self.assertEqual(limited["truncated"], "results")

    def test_a_cancelled_find_stops(self) -> None:
        self.session.cancelled.set()
        with self.assertRaises(WorkerError) as caught:
            self.session.find({"volume": "v1", "path": "/", "pattern": "x"})
        self.assertEqual(caught.exception.code, "cancelled")

    def test_size_counts_a_selection(self) -> None:
        items = [{"volume": "v1", "path": "/data"}, {"volume": "v1", "path": "/etc/hostname"}]
        size = self.session.size({"items": items})
        self.assertEqual(size["files"], 2500 + 4 + 1)
        self.assertEqual(size["links"], 4)
        self.assertEqual(size["folders"], 3)
        self.assertTrue(size["complete"])


class ArchiveTests(SessionFixture):
    def test_tar_gz_holds_the_selection_under_guest_paths(self) -> None:
        result, data = self.archive(
            [{"volume": "v1", "path": "/data"}, {"volume": "v1", "path": "/etc/hostname"},
             {"volume": "v1", "path": "/data/many/f0001.txt"}],
            "tar.gz",
        )
        self.assertEqual(result["format"], "tar.gz")
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as archive:
            members = {member.name: member for member in archive.getmembers()}
            self.assertEqual(archive.extractfile("etc/hostname").read(), b"guest\n")
            self.assertEqual(archive.extractfile("data/many/f2499.txt").read(), b"file 2499\n")
            # tar stores one of the two names of the file and the other as a hard link to it.
            pair = [members["data/hello.txt"], members["data/hard.txt"]]
            hello = next(member for member in pair if member.isreg())
            hard = next(member for member in pair if member.islnk())
            self.assertEqual(stat.S_IMODE(hello.mode), 0o640)
            self.assertNotIn("path", hello.pax_headers)
            if "user.flr" in os.listxattr(self.root / "data" / "hello.txt"):
                self.assertEqual(hello.pax_headers["SCHILY.xattr.user.flr"], "tagged")
            self.assertEqual(hard.linkname, hello.name)
            self.assertEqual((members["data/link"].type, members["data/link"].linkname), (tarfile.SYMTYPE, "hello.txt"))
            self.assertTrue(members["data/empty"].isdir())
        self.assertEqual(result["files"], 2500 + 4 + 1)
        self.assertEqual(result["error_count"], 0)
        self.assertEqual(result["archive_bytes"], len(data))

    def test_gnu_tar_lists_a_tar_gz_from_a_pipe(self) -> None:
        _, data = self.archive([{"volume": "v1", "path": "/etc"}], "tar.gz")
        self.assertEqual(subprocess.run(["gzip", "-t"], input=data).returncode, 0)
        listed = subprocess.run(["tar", "-tzf", "-"], input=data, stdout=subprocess.PIPE, check=True).stdout
        self.assertEqual(sorted(listed.decode().split()), ["etc/", "etc/Notes.TXT", "etc/hostname"])

    def test_zip_keeps_files_and_folders_and_skips_links(self) -> None:
        result, data = self.archive([{"volume": "v1", "path": "/data"}], "zip")
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            names = set(archive.namelist())
            self.assertIn("data/empty/", names)
            self.assertEqual(archive.read("data/hello.txt"), b"hello world\n")
            self.assertEqual(archive.read("data/hard.txt"), b"hello world\n")
            self.assertEqual(archive.testzip(), None)
            mode = archive.getinfo("data/hello.txt").external_attr >> 16
            self.assertEqual(stat.S_IMODE(mode), 0o640)
        self.assertNotIn("data/link", names)
        self.assertEqual({item["path"] for item in result["skipped"]},
                         {"data/link", "data/abs-link", "data/loop-a", "data/loop-b"})

    def test_a_volume_root_goes_under_its_mount_point(self) -> None:
        self.volume.mountpoint = "/srv"
        worker.archive_roots(self.session.volumes)
        _, data = self.archive([{"volume": "v1", "path": "/"}], "tar.gz")
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as archive:
            names = archive.getnames()
        self.assertIn("srv", names)
        self.assertIn("srv/etc/hostname", names)

    def test_no_file_name_leads_out_of_the_archive(self) -> None:
        odd = self.root / "odd"
        odd.mkdir()
        (odd / "..\\..\\evil.txt").write_text("evil")
        os.link(odd / "..\\..\\evil.txt", odd / "hard.txt")
        (self.root / "\\absolute.txt").write_text("absolute")
        (self.root / "unit\\x2dname.slice").write_text("unit")
        whole = [{"volume": "v1", "path": "/"}]
        single = [{"volume": "v1", "path": path}
                  for path in ("/odd/..\\..\\evil.txt", "/\\absolute.txt", "/unit\\x2dname.slice")]
        wanted = {"odd/__\\__\\evil.txt": b"evil", "_absolute.txt": b"absolute", "unit\\x2dname.slice": b"unit"}
        for items in (whole, single):
            with self.subTest(items=len(items)):
                _, data = self.archive(items, "tar.gz")
                with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as archive:
                    self.assertEqual({name: archive.extractfile(name).read() for name in wanted}, wanted)
                    for member in archive.getmembers():
                        self.assertEqual(worker.safe_name(member.name), member.name)
                        if member.islnk():
                            self.assertIn(member.linkname, archive.getnames())
                _, data = self.archive(items, "zip")
                with zipfile.ZipFile(io.BytesIO(data)) as archive:
                    self.assertEqual({name: archive.read(name) for name in wanted}, wanted)
                    for name in archive.namelist():
                        self.assertEqual(worker.safe_name(name), name)

    def tar_members(self, items: list[dict]) -> tuple[dict, dict[str, tarfile.TarInfo]]:
        result, data = self.archive(items, "tar.gz")
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as archive:
            return result, {member.name: member for member in archive.getmembers()}

    def add_volume(self, mountpoint: str) -> None:
        self.session.volumes.append(
            Volume(id="v2", device="/dev/sdb1", type="ext4", state="mounted", mount=MOUNT, mountpoint=mountpoint)
        )
        worker.archive_roots(self.session.volumes)

    def test_a_link_gives_way_to_the_files_of_a_volume_mounted_below_it(self) -> None:
        (self.root / "var").mkdir()
        os.symlink("/run", self.root / "var" / "run")
        both = [{"volume": "v1", "path": "/"}, {"volume": "v2", "path": "/"}]
        for mountpoint in ("/var/run", "/var/run/disk"):
            with self.subTest(mountpoint):
                self.session.volumes = [self.volume]
                self.add_volume(mountpoint)
                result, members = self.tar_members(both)
                self.assertFalse("var/run" in members and members["var/run"].issym())
                self.assertIn(f"{mountpoint[1:]}/etc/hostname", members)
                self.assertTrue(members["data/link"].issym())
                skipped = [item for item in result["skipped"] if item["path"] == "var/run"]
                self.assertEqual(len(skipped), 1)
                self.assertIn("in the place of files of another volume", skipped[0]["reason"])

    def mount_new_over_old(self, mountpoint: str) -> tuple[Path, Path]:
        old, new = self.root / "old", self.root / "new"
        old.mkdir()
        new.mkdir()
        self.session.volumes = []
        for number, (folder, place) in enumerate((("old", "/"), ("new", mountpoint)), start=1):
            self.session.volumes.append(Volume(id=f"v{number}", device=f"/dev/sd{number}", type="ext4", state="mounted",
                                               mount=f"{MOUNT}/{folder}", mountpoint=place))
        worker.archive_roots(self.session.volumes)
        return old, new

    def test_links_hidden_below_a_mount_point_do_not_hide_the_mounted_files(self) -> None:
        old, new = self.mount_new_over_old("/srv")
        (old / "srv" / "app").mkdir(parents=True)
        (new / "folder").mkdir()
        (new / "app" / "folder").mkdir(parents=True)
        for name in ("folder", "file", "same-file", "link", "app/folder"):
            os.symlink("releases/1", old / "srv" / name)
        for name in ("folder/app.conf", "file", "app/folder/app.conf"):
            (new / name).write_text("live")
        os.link(new / "file", new / "same-file")
        for name in ("link", "own", "app/live"):
            os.symlink("releases/2", new / name)
        new_volume = {"volume": "v2", "path": "/"}

        for path in ("/", "/srv", "/srv/app"):
            for items in ([{"volume": "v1", "path": path}, new_volume], [new_volume]):
                with self.subTest(path, items=len(items)):
                    result, members = self.tar_members(items)
                    self.assertTrue(members["srv/folder"].isdir() and members["srv/app/folder"].isdir())
                    self.assertTrue(members["srv/folder/app.conf"].isreg() and members["srv/app/folder/app.conf"].isreg())
                    pair = [members["srv/file"], members["srv/same-file"]]
                    self.assertEqual(sorted((one.isreg(), one.islnk()) for one in pair), [(False, True), (True, False)])
                    for name in ("srv/link", "srv/own", "srv/app/live"):
                        self.assertEqual(members[name].linkname, "releases/2")
                    self.assertEqual(result["skipped_count"], {"/": 5, "/srv": 5, "/srv/app": 1}[path] if len(items) == 2 else 0)

    def test_a_selected_link_gives_way_to_the_volume_mounted_at_it(self) -> None:
        old, new = self.mount_new_over_old("/var/run")
        (old / "var").mkdir()
        os.symlink("/run", old / "var" / "run")
        (new / "job").write_text("live")
        for path in ("/var/run", "/var", "/"):
            with self.subTest(path):
                result, members = self.tar_members([{"volume": "v1", "path": path}, {"volume": "v2", "path": "/"}])
                self.assertTrue(members["var/run"].isdir() and members["var/run/job"].isreg())
                self.assertEqual([item["path"] for item in result["skipped"]], ["var/run"])

    def test_a_volume_whose_id_sorts_later_keeps_its_links_too(self) -> None:
        old, new = self.mount_new_over_old("/srv")
        self.session.volumes[0].id, self.session.volumes[1].id = "v2", "v10"
        (old / "srv" / "link").mkdir(parents=True)
        (old / "srv" / "link" / "stale").write_text("stale")
        (old / "srv" / "file").write_text("stale")
        (new / "file").write_text("live, and longer")
        os.symlink("releases/2", new / "link")
        _, members = self.tar_members([{"volume": "v2", "path": "/"}, {"volume": "v10", "path": "/"}])
        self.assertEqual(members["srv/link"].linkname, "releases/2")
        self.assertEqual(members["srv/file"].size, len("live, and longer"))

    def test_two_systems_of_one_machine_keep_their_links(self) -> None:
        old, _ = self.mount_new_over_old("/home")
        self.session.volumes[0].os, self.session.volumes[1].os = "os1", "os2"
        (old / "home" / "ann").mkdir(parents=True)
        os.symlink("projects", old / "home" / "ann" / "current")
        both = [{"volume": "v1", "path": "/"}, {"volume": "v2", "path": "/"}]
        result, members = self.tar_members(both)
        self.assertEqual(members["home/ann/current"].linkname, "projects")
        self.assertEqual(result["skipped_count"], 0)

        shutil.rmtree(old / "home")
        os.symlink("/etc", old / "home")
        result, members = self.tar_members(both)
        self.assertTrue(members["home"].isdir())
        self.assertEqual([item["path"] for item in result["skipped"]], ["home"])

    def test_a_hard_link_to_a_symbolic_link_counts_as_one(self) -> None:
        (self.root / "var").mkdir()
        os.symlink("/run", self.root / "var" / "run")
        for name in ("a-first", "z-last"):
            os.link(self.root / "var" / "run", self.root / name, follow_symlinks=False)
        self.add_volume("/var/run/disk")
        both = [{"volume": "v1", "path": "/"}, {"volume": "v2", "path": "/"}]
        for items in (both[:1], both):
            with self.subTest(items=len(items)):
                result, members = self.tar_members(items)
                left = [name for name in ("a-first", "z-last", "var/run") if name in members]
                self.assertEqual(len(left), 3 if len(items) == 1 else 2)
                for name in left:
                    member = members[name]
                    self.assertEqual((member if member.issym() else members[member.linkname]).linkname, "/run")
                self.assertEqual([item["path"] for item in result["skipped"]], ["var/run"] if len(items) == 2 else [])

    def test_no_file_is_written_through_a_hard_link_to_a_symbolic_link(self) -> None:
        writer = worker.TarWriter(io.BytesIO(), [])
        reasons = []
        for name, kind, target in (("_a", tarfile.SYMTYPE, "/etc/cron.d"), ("_z", tarfile.LNKTYPE, "_a"),
                                   ("_z/job", tarfile.REGTYPE, "")):
            member = tarfile.TarInfo(name)
            member.type, member.linkname = kind, target
            reasons.append(writer.add(member, None))
        self.assertEqual(reasons, [None, None, "its path in the archive leads through a symbolic link"])

    def test_a_link_alone_stays_in_the_archive(self) -> None:
        (self.root / "var").mkdir()
        os.symlink("/run", self.root / "var" / "run")
        self.add_volume("/var/run/disk")
        for path in ("/", "/var", "/var/run"):
            with self.subTest(path):
                result, members = self.tar_members([{"volume": "v1", "path": path}])
                self.assertTrue(members["var/run"].issym())
                self.assertEqual(result["skipped_count"], 0)

    def test_a_changed_name_does_not_lead_through_a_link_of_that_name(self) -> None:
        (self.root / "\\x").mkdir()
        (self.root / "\\x" / "job").write_text("job")
        (self.root / "\\y").write_text("file")
        for name in ("_x", "_y"):
            os.symlink("/etc/cron.d", self.root / name)
        cases = {
            "whole": [{"volume": "v1", "path": "/"}],
            "single": [{"volume": "v1", "path": path} for path in ("/_x", "/_y", "/\\x/job", "/\\y")],
        }
        for title, items in cases.items():
            with self.subTest(title):
                _, data = self.archive(items, "tar.gz")
                links: set[str] = set()
                with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as archive:
                    for member in archive:
                        self.assertFalse(links & {member.name, *worker.parents(member.name)}, member.name)
                        if member.issym():
                            links.add(member.name)

    def test_a_cancelled_archive_stops_and_closes_the_pipe(self) -> None:
        self.session.cancelled.set()
        with self.assertRaises(WorkerError) as caught:
            self.archive([{"volume": "v1", "path": "/data"}], "tar.gz")
        self.assertEqual(caught.exception.code, "cancelled")

    def test_a_reader_that_goes_away_stops_the_archive(self) -> None:
        reader, writer = os.pipe()
        os.close(reader)
        with self.assertRaises(WorkerError) as caught:
            self.session.archive({"items": [{"volume": "v1", "path": "/data"}], "format": "tar.gz"}, writer)
        self.assertEqual(caught.exception.code, "broken_pipe")

    def test_wrong_formats_are_refused(self) -> None:
        for options in ({"format": "rar"}, {"format": "tar"}, {"format": "zip", "compression": "lzma"}):
            reader, writer = os.pipe()
            with self.assertRaises(WorkerError) as caught:
                self.session.archive({"items": [{"volume": "v1", "path": "/data"}], **options}, writer)
            self.assertEqual(caught.exception.code, "bad_request")
            os.close(reader)


class OutputTests(unittest.TestCase):
    def setUp(self) -> None:
        self.reader, writer = os.pipe()
        self.addCleanup(os.close, self.reader)
        self.cancelled = threading.Event()
        self.output = worker.Output(writer, self.cancelled)
        self.addCleanup(self.output.close)

    def test_a_file_that_compresses_well_reaches_the_reader_while_it_is_read(self) -> None:
        packed = worker.GzipOutput(self.output)
        for _ in range(8):  # what they make fits the pipe, which nothing reads yet
            packed.write(bytes(worker.READ_BLOCK))
        self.assertGreater(self.output.written, 10)  # more than the gzip header
        packed.finish()
        data = os.read(self.reader, 1 << 20)
        self.assertEqual(len(data), self.output.written)
        self.assertEqual(zlib.decompress(data, zlib.MAX_WBITS | 16), bytes(8 * worker.READ_BLOCK))

    def test_data_the_compressor_keeps_back_is_progress_and_notices_a_cancel(self) -> None:
        self.output.progress_at = 0.0
        self.output.write(b"")
        self.assertGreater(self.output.progress_at, 0.0)
        self.cancelled.set()
        with self.assertRaises(WorkerError) as caught:
            self.output.write(b"")
        self.assertEqual(caught.exception.code, "cancelled")


class StubSession:
    """A session for the command loop: answers at once, and an archive that waits until it is cancelled."""

    def __init__(self) -> None:
        self.running = None
        self.cancelled = threading.Event()
        self.g = None
        self.volumes = []
        self.closed = threading.Event()

    def open(self, message: dict) -> dict:
        return {"protocol": 1, "os": [], "volumes": [{"id": "v1"}], "disks": len(message["disks"])}

    def describe(self) -> dict:
        return {"os": [], "volumes": [{"id": "v1"}]}

    def list(self, message: dict) -> dict:
        if message.get("path") == "/missing":
            raise WorkerError("not_found", "v1:/missing: No such file or directory")
        if message.get("path") == "/slow":
            # A listing that hangs until the watchdog cancels it.
            self.cancelled.wait(10)
            raise RuntimeError("ls0: operation cancelled by user")
        return {"entries": [], "path": message.get("path")}

    def archive(self, message: dict, fd: int) -> dict:
        try:
            os.write(fd, b"stream:" + message["format"].encode())
            if message["format"] == "zip":
                self.cancelled.wait(10)
                raise WorkerError("cancelled", "The archive was cancelled")
        finally:
            os.close(fd)
        return {"format": message["format"]}

    def shutdown(self) -> None:
        self.closed.set()

    def kill(self) -> None:
        pass


class DummyProcess:
    pid = os.getpid()

    def __init__(self) -> None:
        self.returncode = None

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        self.returncode = 0
        return 0

    def kill(self) -> None:
        self.returncode = -9


class ProtocolTests(unittest.TestCase):
    def setUp(self) -> None:
        self.folder = tempfile.TemporaryDirectory()
        ours, theirs = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        self.exits: list[int] = []
        self.loop = Worker(Channel(theirs), exit=self.exits.append)
        self.stub = StubSession()
        self.loop.session = self.stub
        self.serving = threading.Thread(target=self.loop.serve, daemon=True)
        self.serving.start()
        self.events: list[dict] = []
        work = Path(self.folder.name) / "s1"
        work.mkdir()
        self.client = FlrWorker("s1", DummyProcess(), ours, work, Path(self.folder.name) / "s1.log",
                                WorkerSettings(base_dir=self.folder.name), self.events.append)

    def tearDown(self) -> None:
        self.client.close(5)
        self.serving.join(5)
        self.folder.cleanup()
        self.assertEqual(self.exits, [])
        if self.loop.close_timer is not None:
            self.loop.close_timer.join(5)
            self.assertFalse(self.loop.close_timer.is_alive())

    def test_commands_before_open_are_refused(self) -> None:
        with self.assertRaises(FlrWorkerError) as caught:
            self.client.list("v1", "/")
        self.assertEqual(caught.exception.code, "not_open")

    def test_requests_get_their_answers_and_errors_their_codes(self) -> None:
        self.assertEqual(self.client.open([{"name": "scsi0"}])["disks"], 1)
        self.assertEqual(self.client.list("v1", "/etc")["path"], "/etc")
        with self.assertRaises(FlrWorkerError) as caught:
            self.client.list("v1", "/missing")
        self.assertEqual(caught.exception.code, "not_found")
        with self.assertRaises(FlrWorkerError) as caught:
            self.client.request("format_disk")
        self.assertEqual(caught.exception.code, "unknown_command")

    def test_an_archive_streams_through_the_pipe_passed_along(self) -> None:
        self.client.open([{"name": "scsi0"}])
        received = bytearray()
        self.assertEqual(self.client.archive([{"volume": "v1", "path": "/"}], "tar.gz", received.extend),
                         {"format": "tar.gz"})
        self.assertEqual(bytes(received), b"stream:tar.gz")

    def test_a_running_archive_makes_others_wait_until_it_is_cancelled(self) -> None:
        self.client.open([{"name": "scsi0"}])
        outcome: dict = {}

        def download() -> None:
            try:
                self.client.archive([{"volume": "v1", "path": "/"}], "zip", lambda chunk: None)
            except FlrWorkerError as exc:
                outcome["code"] = exc.code

        thread = threading.Thread(target=download)
        thread.start()
        deadline = time.monotonic() + 5
        while self.stub.running is None and time.monotonic() < deadline:
            time.sleep(0.01)
        with self.assertRaises(FlrWorkerError) as caught:
            self.client.list("v1", "/")
        self.assertEqual(caught.exception.code, "busy")
        self.assertEqual(self.client.cancel(), {"cancelled": True})
        thread.join(5)
        self.assertEqual(outcome, {"code": "cancelled"})

    def test_a_command_past_its_limit_is_stopped_and_answers_timeout(self) -> None:
        self.client.open([{"name": "scsi0"}])
        started = time.monotonic()
        with patch.dict(worker.COMMAND_SECONDS, {"list": 1}), self.assertRaises(FlrWorkerError) as caught:
            self.client.list("v1", "/slow")
        self.assertEqual(caught.exception.code, "timeout")
        self.assertLess(time.monotonic() - started, 5)
        self.assertEqual(self.client.list("v1", "/etc")["path"], "/etc")

    def test_close_shuts_the_session_down_and_later_requests_fail(self) -> None:
        self.client.open([{"name": "scsi0"}])
        self.client.close(5)
        self.assertTrue(self.stub.closed.is_set())
        with self.assertRaises(FlrWorkerError) as caught:
            self.client.volumes()
        self.assertEqual(caught.exception.code, "ended")


class ClientTests(unittest.TestCase):
    def chain(self, name: str, firmware: bool = False) -> DiskChain:
        layer = ChainLayer(point_id="p1", folder="/srv/abr/job/s1", name=name, store_mode="full")
        return DiskChain(name=name, index=1, label=name, capacity_bytes=1 << 30, firmware=firmware, layers=(layer,))

    def test_the_worker_gets_data_disks_with_their_secrets_apart(self) -> None:
        chains = [self.chain("efidisk0", firmware=True), self.chain("scsi0"), self.chain("scsi1")]
        arguments = [
            PluginArguments(("folder=/srv/abr/job", "chain=s1/efidisk0")),
            PluginArguments(("folder=/srv/abr/job", "chain=s1/scsi0"), {"key": "secret"}),
            PluginArguments(("folder=/srv/abr/job", "chain=s1/scsi1")),
        ]
        disks = flr_worker.worker_disks(chains, arguments)
        self.assertEqual([disk["name"] for disk in disks], ["scsi0", "scsi1"])
        self.assertEqual(disks[0], {"name": "scsi0", "parameters": ["folder=/srv/abr/job", "chain=s1/scsi0"],
                                    "secrets": {"key": "secret"}})

    def test_settings_come_from_the_environment(self) -> None:
        environment = {"ALTASTOR_FLR_GUESTFS_MEMORY_MIB": "768", "ALTASTOR_FLR_DIR": "/x/flr",
                       "ALTASTOR_FLR_GUESTFS_CACHE_DIR": "/x/cache", "ALTASTOR_FLR_CACHE_CHUNKS": "nonsense"}
        with patch.dict("os.environ", environment), self.assertLogs(flr_worker.logger, "WARNING"):
            settings = WorkerSettings.from_environment()
        self.assertEqual((settings.memsize_mib, settings.base_dir, settings.cache_dir, settings.cache_chunks),
                         (768, "/x/flr", "/x/cache", 256))

    def test_a_session_name_must_be_a_plain_folder_name(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            for name in ("../escape", "", "a/b"):
                with self.assertRaises(ValueError):
                    FlrWorker.start(name, WorkerSettings(base_dir=folder))

    def test_leftovers_of_dead_workers_are_removed(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            stale = Path(folder) / "old-session"
            (stale / "tmp").mkdir(parents=True)
            (stale / flr_worker.PID_FILE).write_text("999999999\n")
            (Path(folder) / "old-session.log").write_text("log")
            self.assertEqual(flr_worker.remove_leftovers(folder), ["old-session"])
            self.assertFalse(stale.exists())
            self.assertTrue((Path(folder) / "old-session.log").exists())


if __name__ == "__main__":
    unittest.main()
