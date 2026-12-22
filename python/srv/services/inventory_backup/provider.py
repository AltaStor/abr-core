# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""What a platform adds to inventory backups: collecting the configuration, checking it when it is read back, and the
restore guide written from it.

The job, the envelope, encryption, storage, retention, listing, verification, extraction and comparison know no
hypervisor.
A provider is chosen by the platform id of the inventory.
Phase 2 adds the restore itself to this interface.
"""

from __future__ import annotations

import importlib
import re
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping

from .archive import ArchiveWriter, Manifest, SealedArchive
from .guide import Failure, Guide, GuideError, GuideSource

ProgressCallback = Callable[[dict[str, Any]], None] | None

# Where the provider of each platform lives; imported when the first backup of that platform is made or read
PROVIDERS = {"proxmox-ve": "python.srv.plugins.pve.config_provider:PveConfigProvider"}

# A file whose name says it holds a key, a password or a token, on any platform; public keys and lists of them are not
_SECRET_NAME = re.compile(
    r"(?:^|[._-])(?:key|keys|keyring|secret|secrets|passwd|password|passwords|shadow|token|tokens|credentials?)"
    r"(?:[._-]|$)|\.(?:key|pem|pw|p12|pfx|jks)$",
    re.IGNORECASE,
)
_PUBLIC_NAME = re.compile(r"\.pub$|^(?:authorized_keys2?|known_hosts|ssh_known_hosts)$")


def looks_secret(path: str) -> bool:
    """Whether a member's file name says that it holds a secret."""
    name = path.rsplit("/", 1)[-1]
    return not _PUBLIC_NAME.search(name) and bool(_SECRET_NAME.search(name))


class CollectionFailed(Exception):
    """A required part of the configuration could not be collected, so there is no backup to make."""


class NoProvider(Exception):
    """The platform has no inventory backup."""


@dataclass
class Collection:
    """What a provider collected into the archive, for the envelope and the manifest.

    partial is true when a part is missing or cut short, and warnings say which and why.
    """

    platform_version: str | None
    cluster_name: str | None
    node_names: list[str]
    parts: list[str]
    counts: dict[str, int]
    partial: bool
    warnings: list[str] = field(default_factory=list)
    # What the provider keeps in the manifest beside the items, such as the nodes that did not answer
    details: dict[str, Any] = field(default_factory=dict)


class InventoryBackupProvider(ABC):
    platform: str

    @abstractmethod
    def collect(
        self, record: Mapping[str, Any], writer: ArchiveWriter, workdir: Path, progress: ProgressCallback = None
    ) -> Collection:
        """Collect the configuration of the inventory record into the archive.

        Files too large for memory go through workdir, a private folder that is removed afterwards.
        Raises CollectionFailed when a required part is missing.
        """

    @abstractmethod
    def check(self, archive: SealedArchive, manifest: Manifest, workdir: Path) -> list[str]:
        """The provider's own check of the parts it wrote, after the archive was verified; short sentences for what
        is wrong, none when the parts are sound."""

    def secret(self, path: str) -> bool:
        """Whether a member holds secrets, such as keys or passwords: a comparison says only that it changed.

        A provider adds the places of its platform that hold secrets whatever their names.
        """
        return looks_secret(path)

    def changes_each_run(self, path: str) -> bool:
        """Whether a member differs in every backup though nobody changed anything, such as a status file: a
        comparison names it, and shows its lines only when asked for it by path."""
        return False

    def failures(self) -> list[Failure]:
        """The failures the provider writes a restore guide for; none by default."""
        return []

    def guide(self, source: GuideSource, failure: str, options: Mapping[str, Any]) -> Guide:
        """The restore guide for one failure, written from the backup; options name the node or the path the failure
        needs. Raises GuideError when the failure is unknown or the backup does not hold what the options name."""
        raise GuideError(f"Inventory backups of {self.platform} have no restore guide")


def provider_for(platform: str) -> InventoryBackupProvider:
    target = PROVIDERS.get(platform)
    if target is None:
        raise NoProvider(f"Inventory backups are not available for {platform}")
    module, _, name = target.partition(":")
    return getattr(importlib.import_module(module), name)()
