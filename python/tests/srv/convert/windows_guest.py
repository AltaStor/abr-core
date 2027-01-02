# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""A Windows guest in memory: the libguestfs calls of the steps, on files and registry keys of a test."""

from __future__ import annotations

import functools
import posixpath
import shlex
import struct
from pathlib import PurePosixPath
from typing import Any

from python.srv.convert import profiles, registry, windows_boot
from python.srv.convert.context import Context

EVERYONE = b"everyone may change it"
HIVES = {name: f"/Windows/System32/config/{name}" for name in ("SYSTEM", "SOFTWARE")}
KEY = tuple[dict[str, Any], dict[str, tuple[str, int, bytes]]]
EFI_PARTITION, SYSTEM_PARTITION = "/dev/sda1", "/dev/sda2"


def program(company: str) -> bytes:
    """A file with the company in its version, as Windows programs have it."""
    label = "CompanyName\0".encode("utf-16-le")
    return b"MZ....." + label + b"\0\0" + f"{company}\0".encode("utf-16-le") + b"more"


class WindowsGuest:
    """files maps paths to contents. keys maps "HIVE\\key" to its values: whole numbers, texts, lists and bytes."""

    def __init__(self, files: dict[str, bytes] | None = None, keys: dict[str, dict[str, Any]] | None = None) -> None:
        self.files = {**{path: b"" for path in HIVES.values()}, **(files or {})}
        self.links: set[str] = set()
        self.rights: dict[str, bytes] = {}
        self.folders: set[str] = {"/", "/ProgramData", "/Windows/System32/drivers"}
        for path in self.files:
            self._add_folder(posixpath.dirname(path))
        self.partitions = {SYSTEM_PARTITION: (self.files, self.folders)}
        self.mounted = SYSTEM_PARTITION
        self.hives: dict[str, KEY] = {name: ({}, {}) for name in HIVES}
        self.nodes: list[KEY] = []
        self.handles: list[tuple[str, int, bytes]] = []
        self.open_hive = ""
        for key, values in (keys or {}).items():
            hive, _, path = key.partition("\\")
            self.put(hive, path, values)

    # What a test does with it

    def put(self, hive: str, key: str, values: dict[str, Any]) -> None:
        with registry.opened(self, hive, write=True) as opened:
            opened.set(key, **{name: _typed(value) for name, value in values.items()})

    def add_efi_partition(self, files: dict[str, bytes]) -> None:
        folders = {"/"} | {str(folder) for path in files for folder in PurePosixPath(path).parents}
        self.partitions[EFI_PARTITION] = (files, folders)

    def values(self, hive: str, key: str) -> dict[str, Any] | None:
        with registry.opened(self, hive) as opened:
            return opened.values(key) if opened.has(key) else None

    def who_may_change(self, path: str) -> str:
        return "everyone" if self.rights.get(path, EVERYONE) == EVERYONE else "protected"

    # Partitions, one of them mounted at a time

    def list_partitions(self) -> list[str]:
        return sorted(self.partitions)

    def part_to_dev(self, partition: str) -> str:
        return partition[:-1]

    def part_to_partnum(self, partition: str) -> int:
        return int(partition[-1])

    def part_get_parttype(self, _disk: str) -> str:
        return "gpt"

    def part_get_gpt_type(self, disk: str, number: int) -> str:
        return windows_boot.ESP_TYPE if f"{disk}{number}" == EFI_PARTITION else "the one of data"

    def mount(self, partition: str, path: str) -> None:
        assert path == "/" and not self.mounted, f"{self.mounted} is mounted"
        self.mounted = partition
        self.files, self.folders = self.partitions[partition]

    def umount(self, _path: str) -> None:
        self.mounted = ""

    umount_all = functools.partialmethod(umount, "/")

    # Files

    def _add_folder(self, path: str) -> None:
        while path not in ("", "/"):
            self.folders.add(path)
            path = posixpath.dirname(path)

    def _found(self, path: str) -> str | None:
        return next(
            (known for known in (*self.files, *self.folders, *self.links) if known.lower() == path.lower()), None
        )

    def case_sensitive_path(self, path: str) -> str:
        found = self._found(path)
        if found is None:
            raise RuntimeError(f"case_sensitive_path: {path}: no such file or directory")
        return found

    def statvfs(self, _path: str) -> dict[str, int]:
        return {"bavail": 1000, "frsize": 1 << 20}

    def is_file(self, path: str, **_: Any) -> bool:
        return path in self.files

    def is_dir(self, path: str, **_: Any) -> bool:
        return path in self.folders

    def is_symlink(self, path: str) -> bool:
        return path in self.links

    def exists(self, path: str) -> bool:
        return path in self.files or path in self.folders or path in self.links

    def ls(self, path: str) -> list[str]:
        below = {
            item[len(path) + 1 :].partition("/")[0]
            for item in (*self.files, *self.folders)
            if item.startswith(f"{path}/")
        }
        return sorted(below)

    def filesize(self, path: str) -> int:
        return len(self.files[path])

    def read_file(self, path: str) -> bytes:
        return self.files[path]

    def pread(self, path: str, count: int, offset: int) -> bytes:
        return self.files[path][offset : offset + count]

    def pwrite(self, path: str, content: bytes, offset: int) -> int:
        before = self.files[path]
        self.files[path] = before[:offset] + content + before[offset + len(content) :]
        return len(content)

    def cp(self, path: str, copy: str) -> None:
        self.write(copy, self.files[path])

    def write(self, path: str, content: bytes) -> None:
        assert posixpath.dirname(path) in self.folders, f"{path} has no folder"
        if path not in self.files:
            self.rights[path] = EVERYONE
        self.files[path] = content

    def upload(self, local: str, path: str) -> None:
        with open(local, "rb") as handle:
            self.write(path, handle.read())

    def mkdir(self, path: str) -> None:
        self.folders.add(path)
        self.rights[path] = EVERYONE

    def mkdir_p(self, path: str) -> None:
        while path not in self.folders:
            self.mkdir(path)
            path = posixpath.dirname(path)

    def rm_rf(self, path: str) -> None:
        for known in (self.files, self.rights):
            for item in [item for item in known if item == path or item.startswith(f"{path}/")]:
                del known[item]
        self.folders -= {item for item in self.folders if item == path or item.startswith(f"{path}/")}
        self.links.discard(path)

    def debug(self, command: str, arguments: list[str]) -> str:
        """Takes the one command that the steps run in the appliance, which sets the rights of files."""
        words = shlex.split(arguments[0])
        assert command == "sh" and words[:4] == ["setfattr", "-h", "-n", "system.ntfs_acl"], arguments
        for path in words[words.index("--") + 1 :]:
            self.rights[path.removeprefix("/sysroot")] = bytes.fromhex(words[5].removeprefix("0x"))
        return ""

    def lgetxattr(self, path: str, _name: str) -> bytes:
        return self.rights[path]

    # The registry

    def hivex_open(self, path: str, **_: Any) -> None:
        assert not self.open_hive, "one hive is open at a time"
        self.open_hive = posixpath.basename(path)
        self.nodes, self.handles = [({}, {}), self.hives[self.open_hive]], [("", 0, b"")]

    def hivex_close(self) -> None:
        self.open_hive = ""

    def hivex_commit(self, _path: None) -> None:
        pass

    def hivex_root(self) -> int:
        return 1

    def _node(self, key: KEY) -> int:
        for number, known in enumerate(self.nodes):
            if known is key:
                return number
        self.nodes.append(key)
        return len(self.nodes) - 1

    def hivex_node_get_child(self, node: int, name: str) -> int:
        found = self.nodes[node][0].get(name.lower())
        return self._node(found[1]) if found else 0

    def hivex_node_add_child(self, node: int, name: str) -> int:
        self.nodes[node][0][name.lower()] = (name, ({}, {}))
        return self.hivex_node_get_child(node, name)

    def hivex_node_delete_child(self, node: int) -> None:
        for children, _ in self.nodes:
            for name, (_, key) in list(children.items()):
                if key is self.nodes[node]:
                    del children[name]

    def hivex_node_children(self, node: int) -> list[dict[str, int]]:
        return [{"hivex_node_h": self._node(key)} for _, (_, key) in sorted(self.nodes[node][0].items())]

    def hivex_node_name(self, node: int) -> str:
        return next(name for children, _ in self.nodes for name, key in children.values() if key is self.nodes[node])

    def hivex_node_set_value(self, node: int, name: str, kind: int, data: bytes) -> None:
        self.nodes[node][1][name.lower()] = (name, kind, data)

    def hivex_node_values(self, node: int) -> list[dict[str, int]]:
        return [{"hivex_value_h": self.hivex_node_get_value(node, name)} for name in self.nodes[node][1]]

    def hivex_node_get_value(self, node: int, name: str) -> int:
        found = self.nodes[node][1].get(name.lower())
        if found is None:
            return 0
        self.handles.append(found)
        return len(self.handles) - 1

    def hivex_value_key(self, value: int) -> str:
        return self.handles[value][0]

    def hivex_value_type(self, value: int) -> int:
        return self.handles[value][1]

    def hivex_value_value(self, value: int) -> bytes:
        return self.handles[value][2]


def _typed(value: Any) -> tuple[int, Any]:
    for kind, python in ((registry.DWORD, int), (registry.SZ, str), (registry.MULTI_SZ, list)):
        if isinstance(value, python):
            return kind, value
    return registry.BINARY, value


def context_of(g: WindowsGuest, source: str = "vsphere", target: str = "proxmox-ve", **more: Any) -> Context:
    """A Windows Server 2022 on its way from one platform to another, with the first models of the target."""
    profile = profiles.platform(target)
    options = {
        "source_platform": source,
        "target_platform": target,
        "session": "s-1",
        "firmware": "bios",
        "network": "keep",
        "payloads": {"agent": None, "iso_version": "0.1.302"},
        **more.pop("options", {}),
    }
    system = {
        "family": "windows",
        "drive": "C",
        "drivers": [],
        "driver_packages": [],
        "mountpoints": {"/": SYSTEM_PARTITION},
    }
    return Context(
        g=g,
        system={**system, **more.pop("system", {})},
        source=profiles.platform(source),
        target=profile,
        boot=profile.boot_hardware(more.pop("controller", next(iter(profile.controllers))), options["firmware"]),
        network=profile.network_hardware(more.pop("adapter", next(iter(profile.adapters)))),
        options=options,
        **more,
    )


def control_sets(key: str, values: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """The same key in the current control set and in another one."""
    return {f"SYSTEM\\ControlSet00{number}\\{key}": values for number in (1, 2)} | {"SYSTEM\\Select": {"Current": 1}}


def dword(data: bytes) -> int:
    return struct.unpack("<I", data)[0]
