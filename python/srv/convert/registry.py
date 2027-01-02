# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""The registry of a Windows guest, read and changed with the hivex of the appliance."""

from __future__ import annotations

import contextlib
import os
import re
import struct
from typing import Any, Iterator

from python.srv.convert import registry_log
from python.srv.convert.windows_files import guest_path
from python.srv.flr.worker import WorkerError

SZ, EXPAND_SZ, BINARY, DWORD, MULTI_SZ = 1, 2, 3, 4, 7
TEXTS = (SZ, EXPAND_SZ)
FOLDER = "/Windows/System32/config"
LOGS = ("LOG1", "LOG2")


def _decoded(kind: int, data: bytes) -> Any:
    if kind == DWORD and len(data) == 4:
        return struct.unpack("<I", data)[0]
    if kind in TEXTS:
        return data.decode("utf-16-le", "replace").partition("\0")[0]
    if kind == MULTI_SZ:
        return [text for text in data.decode("utf-16-le", "replace").split("\0") if text]
    return bytes(data)


def _encoded(kind: int, value: Any) -> bytes:
    if kind == DWORD:
        return struct.pack("<I", value)
    if kind in TEXTS:
        return (value + "\0").encode("utf-16-le")
    if kind == MULTI_SZ:
        return "".join(text + "\0" for text in [*value, ""]).encode("utf-16-le")
    return value


class Hive:
    """An open hive. Keys are paths below its root. Names of keys and values are found in any letters, as in Windows."""

    def __init__(self, g: Any, root: int) -> None:
        self.g, self.root = g, root

    def _node(self, key: str, create: bool = False) -> int:
        node = self.root
        for part in key.split("\\") if key else []:
            child = self.g.hivex_node_get_child(node, part)
            if not child:
                if not create:
                    return 0
                child = self.g.hivex_node_add_child(node, part)
            node = child
        return node

    def has(self, key: str) -> bool:
        return bool(self._node(key))

    def keys(self, key: str) -> list[str]:
        """The names of the keys below this one, in the order of the hive, which is that of their names."""
        node = self._node(key)
        return (
            [self.g.hivex_node_name(child["hivex_node_h"]) for child in self.g.hivex_node_children(node)]
            if node
            else []
        )

    def values(self, key: str) -> dict[str, Any]:
        node = self._node(key)
        found = {}
        for value in self.g.hivex_node_values(node) if node else []:
            handle = value["hivex_value_h"]
            data = self.g.hivex_value_value(handle)
            found[self.g.hivex_value_key(handle)] = _decoded(self.g.hivex_value_type(handle), data)
        return found

    def get(self, key: str, name: str) -> Any:
        """One value, or None."""
        node = self._node(key)
        handle = self.g.hivex_node_get_value(node, name) if node else 0
        if not handle:
            return None
        return _decoded(self.g.hivex_value_type(handle), self.g.hivex_value_value(handle))

    def set(self, key: str, **values: tuple[int, Any]) -> None:
        """Sets values of a key and makes the key when it is missing. Each is its type and its content, and default is
        the one without a name."""
        node = self._node(key, create=True)
        for name, (kind, value) in values.items():
            self.g.hivex_node_set_value(node, "" if name == "default" else name, kind, _encoded(kind, value))

    def remove(self, key: str) -> bool:
        node = self._node(key)
        if node:
            self.g.hivex_node_delete_child(node)
        return bool(node)

    def control_sets(self) -> list[str]:
        """All of them: Windows can start from another one than the current."""
        return [name for name in self.keys("") if re.fullmatch(r"(?i)ControlSet\d{3}", name)]

    def control_set(self) -> str:
        """The one that Windows ran with."""
        return f"ControlSet{self.get('Select', 'Current') or 1:03}"


@contextlib.contextmanager
def opened(g: Any, name: str, *, write: bool = False) -> Iterator[Hive]:
    """One of the hives SYSTEM and SOFTWARE. What was changed is written at the end, and only without an error. One that
    is only read can lack the newest changes, unless its log was replayed."""
    g.hivex_open(guest_path(g, f"{FOLDER}/{name}"), write=write, unsafe=not write)
    try:
        yield Hive(g, g.hivex_root())
        if write:
            g.hivex_commit(None)
    finally:
        g.hivex_close()


def is_complete(g: Any, name: str) -> bool:
    """Whether Windows wrote everything to a hive. A damaged header counts as incomplete."""
    with contextlib.suppress(registry_log.TornHive):
        return registry_log.is_complete(g.pread(guest_path(g, f"{FOLDER}/{name}"), registry_log.SECTOR, 0))
    return False


def replay_log(g: Any, name: str, folder: str) -> int:
    """Brings a hive up to date from its log, as Windows does at its start. Answers how many entries were missing."""
    path = guest_path(g, f"{FOLDER}/{name}")
    try:
        logs = [guest_path(g, f"{FOLDER}/{name}.{log}") for log in LOGS]
        hive, taken = registry_log.replay(g.read_file(path), [g.read_file(log) for log in logs if g.is_file(log)])
    except registry_log.TornHive as exc:
        text = f"The registry of the guest was not written in full when the backup was taken ({name}: {exc})"
        raise WorkerError("registry_damaged", f"{text}. Restore another backup, or the disks alone") from None
    local = os.path.join(folder, f"{name}.hive")
    with open(local, "wb") as handle:
        handle.write(hive)
    g.upload(local, path)
    os.unlink(local)
    return taken
