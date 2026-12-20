# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""A fake abr-node-helper for the session tests, over the fake shell's own state: run files go to its written, result
files come from its files, removals go to its removed, and offered secrets to its offered, with each offer in offers.
Restores and backups to clean go to its cleaned, in the order of its removed, and the answer comes from its leftovers.
Stops go to its stops; a stop_error makes them fail. Repository checks go to its checked, and its unreachable is the
answer: None for a repository the node reaches, a reason, or an exception to raise. Storages added go to its
storages_added and removed to its storages_removed when its own_storages is set; without it the helper is too old for
them, as a helper of an earlier package.
"""

from __future__ import annotations

import json


class FakeOffer:
    def __init__(self) -> None:
        self.closed = False
        self.state = "ready"

    def poll(self) -> str:
        return self.state

    def close(self) -> None:
        self.closed = True


class FakeHelper:
    def __init__(self, shell) -> None:
        self.shell = shell

    def put_run(self, name: str, text: str) -> None:
        self.shell.written[f"/run/abr/{name}"] = json.loads(text)

    def get_result(self, name: str) -> bytes | None:
        return self.shell.files.get(f"/run/abr/{name}")

    def remove_run(self, base: str) -> list[str]:
        removed = []
        for suffix in ("json", "result.json", "log"):
            path = f"/run/abr/{base}.{suffix}"
            self.shell.removed.append(path)
            if self.shell.files.pop(path, None) is not None:
                removed.append(path)
        return removed

    def ensure_storage(self, name: str) -> bool:
        from python.srv.plugins.pve.node_helper import NodeHelperUnsupported

        if not getattr(self.shell, "own_storages", False):
            raise NodeHelperUnsupported("The node helper is too old to ensure a storage")
        self.shell.storages_added = [*getattr(self.shell, "storages_added", []), name]
        return True

    def remove_storage(self, name: str) -> bool:
        from python.srv.plugins.pve.node_helper import NodeHelperUnsupported

        if not getattr(self.shell, "own_storages", False):
            raise NodeHelperUnsupported("The node helper is too old to remove a storage")
        self.shell.storages_removed = [*getattr(self.shell, "storages_removed", []), name]
        return True

    def stop_run(self, base: str, run_id: str) -> dict:
        error = getattr(self.shell, "stop_error", None)
        if error is not None:
            raise error
        self.shell.stops = [*getattr(self.shell, "stops", []), (base, run_id)]
        return {"requested": True, "run_file": True}

    def clean_backup(self, base: str, *, freeze: bool) -> dict:
        self.shell.cleaned = [*getattr(self.shell, "cleaned", []), (base, freeze)]
        self.shell.removed.append(f"clean-backup {base}")
        answer = getattr(self.shell, "leftovers", None)
        if isinstance(answer, Exception):
            raise answer
        return answer or {"vmid": int(base.split("-")[1]), "lock": None, "done": [], "left": []}

    def clean_restore(self, base: str) -> dict:
        self.shell.cleaned = [*getattr(self.shell, "cleaned", []), base]
        self.shell.removed.append(f"clean-restore {base}")
        answer = getattr(self.shell, "leftovers", None)
        if isinstance(answer, Exception):
            raise answer
        return answer or {"devices": {"released": [], "kept": {}}, "vm": None}

    def check_repository(self, repository: dict, secrets: dict[str, str]) -> str | None:
        self.shell.checked = [*getattr(self.shell, "checked", []), (repository, dict(secrets))]
        answer = getattr(self.shell, "unreachable", None)
        if isinstance(answer, list):
            answer = answer.pop(0) if len(answer) > 1 else answer[0]
        if isinstance(answer, Exception):
            raise answer
        return answer

    def offer_secrets(self, base: str, secrets: dict[str, str]) -> FakeOffer:
        offer = FakeOffer()
        self.shell.offered[base] = dict(secrets)
        self.shell.offers.append(offer)
        return offer

    def nbd_devices(self) -> tuple[int, int]:
        numbers = [int(word) for word in str(getattr(self.shell, "nbd", "16 0")).split() if word.isdigit()]
        return (numbers[0], numbers[1]) if len(numbers) == 2 else (0, 0)


def helper_text(version: str) -> bytes:
    """A stand-in for abr-node-helper, as the package carries it: what abr-core reads of it is its version."""
    return (
        "#!/usr/bin/perl -T\n# abr-node-helper: a stand-in for tests\nuse strict;\n"
        f"our $VERSION = '{version}';\n"
    ).encode()


def make_package(path, version: str, helper_version: str | None = None) -> None:
    """Writes a Debian package as abr-pve-backup is built: an ar archive with debian-binary, control.tar.xz and a
    data.tar.xz that holds usr/lib/abr/abr-node-helper."""
    import io
    import tarfile

    def tar_xz(files: dict[str, bytes]) -> bytes:
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w:xz") as archive:
            for name, data in files.items():
                info = tarfile.TarInfo(name)
                info.size = len(data)
                archive.addfile(info, io.BytesIO(data))
        return buffer.getvalue()

    def member(name: str, data: bytes) -> bytes:
        header = f"{name:<16}{0:<12}{0:<6}{0:<6}{100644:<8}{len(data):<10}`\n".encode()
        return header + data + (b"\n" if len(data) % 2 else b"")

    control = f"Package: abr-pve-backup\nVersion: {version}\nArchitecture: amd64\n".encode()
    data = tar_xz({"./usr/lib/abr/abr-node-helper": helper_text(helper_version or version)})
    path.write_bytes(
        b"!<arch>\n"
        + member("debian-binary", b"2.0\n")
        + member("control.tar.xz", tar_xz({"./control": control}))
        + member("data.tar.xz", data)
    )
