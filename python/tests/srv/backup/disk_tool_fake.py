# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""A stand-in for the disk tool's listing, metadata and info commands, on folders of this machine.

It answers list --recursive --metadata and meta_load the way the tool does: a name holds a backup when its .abri
is there and metadata when its .abrm is there, and a missing blob is reported as not found. meta_load --recursive
and info --recursive answer for every name under a folder, unless the fake stands for a tool without them.
An S3 repository's bucket is a folder of its own here, and its key prefixes are paths under it.
"""

from __future__ import annotations

import contextlib
from pathlib import Path
from typing import Any
from unittest.mock import patch

from python.srv.core.storage_tool import MetadataNotFound, StorageToolError, is_s3_repository


class FakeDiskTool:
    def __init__(self, bucket_root: Path | None = None, *, recursive: bool = True) -> None:
        self.bucket_root = bucket_root
        self.recursive = recursive
        self.listed: list[str] = []
        self.loaded: list[str] = []
        self.saved: dict[str, str] = {}
        # The folders whose names one call read, by command
        self.trees: list[tuple[str, str]] = []
        # What info says of a backup, by its name under the folder asked for
        self.infos: dict[str, dict[str, Any]] = {}
        self.object_lock = "none"
        # The repositories that take nothing more, by ID
        self.full: set[str] = set()

    def folder(self, repository: dict[str, Any], abr_path: str | None) -> Path:
        if is_s3_repository(repository):
            if self.bucket_root is None:
                raise StorageToolError("no bucket for this fake")
            return self.bucket_root / str(abr_path or "").strip("/")
        return Path(str(abr_path if abr_path is not None else repository.get("path") or ""))

    def list_names(
        self, repository: dict[str, Any], abr_path: str | None = None, *, recursive: bool = True, timeout: int = 0
    ) -> tuple[list[str], list[str]]:
        base = self.folder(repository, abr_path)
        self.listed.append(str(base))
        backups: list[str] = []
        metadata: list[str] = []
        if not base.is_dir():
            return backups, metadata
        files = base.rglob("*") if recursive else base.glob("*")
        for path in sorted(files):
            if path.is_symlink() or not path.is_file():
                continue
            name = path.relative_to(base).with_suffix("").as_posix()
            if path.suffix == ".abri":
                backups.append(name)
            elif path.suffix == ".abrm":
                metadata.append(name)
        return backups, metadata

    def load(self, repository: dict[str, Any], abr_path: str | None, name: str, **_kwargs: Any) -> str:
        self.loaded.append(str(self.folder(repository, abr_path) / f"{name}.abrm"))
        return self._read(repository, abr_path, name)

    def load_to_file(
        self, repository: dict[str, Any], abr_path: str | None, name: str, target: Path, **_kwargs: Any
    ) -> None:
        target.write_text(self._read(repository, abr_path, name), encoding="utf-8")

    def _read(self, repository: dict[str, Any], abr_path: str | None, name: str) -> str:
        path = self.folder(repository, abr_path) / f"{name}.abrm"
        if not path.is_file():
            raise MetadataNotFound(f"no metadata is stored under '{path.with_suffix('')}'")
        try:
            return path.read_text(encoding="utf-8")
        except OSError as exc:
            raise StorageToolError(f"failed to open file '{path}': {exc.strerror}") from exc

    def load_tree(
        self, repository: dict[str, Any], abr_path: str | None, name: str, **_kwargs: Any
    ) -> dict[str, str | StorageToolError]:
        base = self.folder(repository, abr_path)
        self.trees.append(("meta_load", str(base)))
        blobs: dict[str, str | StorageToolError] = {}
        for path in sorted(base.rglob(f"{name}.abrm")):
            folder = "/".join(path.parent.relative_to(base).parts)
            try:
                blobs[folder] = path.read_text(encoding="utf-8")
            except OSError as exc:
                blobs[folder] = StorageToolError(f"failed to open file '{path}': {exc.strerror}")
        return blobs

    def info_tree(self, repository: dict[str, Any], abr_path: str | None, **_kwargs: Any) -> dict[str, dict[str, Any]]:
        base = self.folder(repository, abr_path)
        self.trees.append(("info", str(base)))
        names = [path.relative_to(base).with_suffix("").as_posix() for path in sorted(base.rglob("*.abri"))]
        return {name: {"name": name, "status": "ok", **self.infos.get(name, {})} for name in names}

    def save(self, repository: dict[str, Any], abr_path: str | None, name: str, text: str, **kwargs: Any) -> None:
        if str(repository.get("id") or "") in self.full:
            raise StorageToolError("Failed to write metadata: No space left on device")
        path = self.folder(repository, abr_path) / f"{name}.abrm"
        path.parent.mkdir(parents=True, exist_ok=True)
        # With a source file the tool reads it itself
        if kwargs.get("source") is not None:
            text = Path(kwargs["source"]).read_text(encoding="utf-8")
        path.write_text(text, encoding="utf-8")
        self.saved[str(path)] = text

    def remove(self, repository: dict[str, Any], abr_path: str | None, name: str, **_kwargs: Any) -> None:
        path = self.folder(repository, abr_path) / f"{name}.abrm"
        if not path.is_file():
            raise StorageToolError(f"failed to open backup '{path.with_suffix('')}'")
        path.unlink()

    @contextlib.contextmanager
    def installed(self):
        """The fake in place of the tool for the import, the rebuild, the manifest loader and writer, the server's
        own objects and its configuration backups."""
        # Looked up at each call, so a test can patch one of them on the fake
        manifests = "python.srv.services.session_manifests"
        rebuild = "python.srv.services.catalog_rebuild"
        catalog = "python.srv.services.repository_catalog"
        config = "python.srv.services.config_backup_copies"
        patchers = (
            patch(f"{config}.list_repository_names", lambda *a, **kw: self.list_names(*a, **kw)),
            patch(f"{config}.load_metadata_to_file", lambda *a, **kw: self.load_to_file(*a, **kw)),
            patch(f"{config}.save_metadata", lambda *a, **kw: self.save(*a, **kw)),
            patch(f"{config}.remove_disk_tool_backup", lambda *a, **kw: self.remove(*a, **kw)),
            patch(f"{manifests}.disk_tool_lists_metadata", lambda *a, **kw: True),
            patch(f"{manifests}.list_repository_names", lambda *a, **kw: self.list_names(*a, **kw)),
            patch(f"{catalog}.disk_tool_lists_metadata", lambda *a, **kw: True),
            patch(f"{catalog}.list_repository_names", lambda *a, **kw: self.list_names(*a, **kw)),
            patch(f"{catalog}.load_metadata", lambda *a, **kw: self.load(*a, **kw)),
            patch(f"{catalog}.save_metadata", lambda *a, **kw: self.save(*a, **kw)),
            patch(f"{catalog}.remove_disk_tool_backup", lambda *a, **kw: self.remove(*a, **kw)),
            patch("python.srv.services.engine.chain_import.list_repository_names", lambda *a, **kw: self.list_names(*a, **kw)),
            patch("python.srv.services.engine.chain_import.disk_tool_reads_recursively", lambda: self.recursive),
            patch("python.srv.services.engine.chain_import.read_backup_info_tree", lambda *a, **kw: self.info_tree(*a, **kw)),
            patch("python.srv.services.catalog_rebuild.list_repository_names", lambda *a, **kw: self.list_names(*a, **kw)),
            patch("python.srv.services.session_manifests.load_metadata", lambda *a, **kw: self.load(*a, **kw)),
            patch("python.srv.services.session_manifests.save_metadata", lambda *a, **kw: self.save(*a, **kw)),
            patch(f"{manifests}.disk_tool_reads_recursively", lambda: self.recursive),
            patch(f"{manifests}.load_metadata_tree", lambda *a, **kw: self.load_tree(*a, **kw)),
            patch(f"{rebuild}.disk_tool_reads_recursively", lambda: self.recursive),
            patch(f"{rebuild}.read_backup_info_tree", lambda *a, **kw: self.info_tree(*a, **kw)),
            patch(f"{rebuild}.read_storage_folder_info", lambda *a, **kw: {"immutability_supported": self.object_lock}),
            patch(f"{manifests}.list_disk_tool_backups", self.backup_names),
        )
        with contextlib.ExitStack() as stack:
            for patcher in patchers:
                stack.enter_context(patcher)
            yield self

    def backup_names(self, repository: dict[str, Any], abr_path: str | None, **_kwargs: Any) -> set[str]:
        return set(self.list_names(repository, abr_path, recursive=False)[0])
