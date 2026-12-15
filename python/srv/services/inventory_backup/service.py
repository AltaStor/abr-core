# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""Making an inventory backup object and opening one again, apart from where it is stored.

make_backup asks the platform's provider for the configuration, seals it and writes the object into a folder.
open_backup takes an object from a folder, opens it with the password or the recovery key, and checks it.
The job, the repositories and their retention are around these two.
"""

from __future__ import annotations

import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping

from . import envelope as envelopes
from . import sealing
from .archive import ArchiveError, ArchiveWriter, Manifest, SealedArchive
from .provider import Collection, InventoryBackupProvider, ProgressCallback
from .sealing import PBKDF2_ITERATIONS

SEALED_NAME = "archive.sealed"
WORK_NAME = "work"


@dataclass
class MadeBackup:
    """An object written into a folder, and what the job needs to store it and to tell the administrator."""

    path: Path
    name: str
    envelope: dict[str, Any]
    collection: Collection
    # Shown once and never kept; None when the job has no recovery key
    recovery_key: str | None


@dataclass
class OpenedBackup:
    envelope: dict[str, Any]
    archive: SealedArchive
    manifest: Manifest
    # What the provider found wrong with its own parts; short sentences, none when they are sound
    problems: list[str] = field(default_factory=list)


def make_backup(
    record: Mapping[str, Any],
    provider: InventoryBackupProvider,
    *,
    folder: Path,
    password: str,
    created_at: str,
    server_id: str | None,
    product_version: str | None,
    with_recovery_key: bool = False,
    progress: ProgressCallback = None,
    iterations: int = PBKDF2_ITERATIONS,
) -> MadeBackup:
    """Collect the configuration of the inventory record and write the object into folder.

    Raises CollectionFailed when a required part is missing, and ValueError when the password is empty.
    The folder holds nothing but the object afterwards, whatever happens.
    """
    if not password:
        raise ValueError("An inventory backup needs a password")
    inventory_id, inventory_name = str(record.get("id") or ""), str(record.get("name") or "")
    name = envelopes.object_name(inventory_id, created_at)
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    work, sealed = folder / WORK_NAME, folder / SEALED_NAME
    recovery_key = sealing.new_recovery_key() if with_recovery_key else None
    data_key = sealing.new_data_key()
    slots = sealing.make_slots(data_key, password=password, recovery_key=recovery_key, iterations=iterations)
    try:
        with sealed.open("wb") as out:
            writer = ArchiveWriter(out, data_key)
            collection = provider.collect(record, writer, work, progress)
            manifest = writer.finish(
                {
                    "platform": provider.platform,
                    "inventory_id": inventory_id,
                    "created_at": created_at,
                    "platform_version": collection.platform_version,
                    "cluster_name": collection.cluster_name,
                    "node_names": collection.node_names,
                    "parts": collection.parts,
                    "counts": collection.counts,
                    "partial": collection.partial,
                    "warnings": collection.warnings,
                    **collection.details,
                }
            )
        content_bytes = sum(item.size for item in manifest.items if item.type == "file")
        document = envelopes.make_envelope(
            platform=provider.platform,
            platform_version=collection.platform_version,
            product_version=product_version,
            server_id=server_id,
            inventory_id=inventory_id,
            inventory_name=inventory_name,
            cluster_name=collection.cluster_name,
            node_names=collection.node_names,
            created_at=created_at,
            parts=collection.parts,
            counts=collection.counts,
            sizes={"content_bytes": content_bytes, "archive_bytes": sealed.stat().st_size},
            partial=collection.partial,
            slots=slots,
        )
        path = folder / f"{name}.abrm"
        envelopes.write_object(path, document, sealed)
    except BaseException:
        shutil.rmtree(folder, ignore_errors=True)
        raise
    finally:
        shutil.rmtree(work, ignore_errors=True)
        sealed.unlink(missing_ok=True)
    return MadeBackup(path, name, document, collection, recovery_key)


def open_backup(
    path: Path, secret: str, provider: InventoryBackupProvider, folder: Path, *, check: bool = True
) -> OpenedBackup:
    """Open the object in path with the password or the recovery key, verify its archive and check it with the provider.

    The sealed archive is written into folder, which the caller removes when it is done with the backup.
    Raises EnvelopeError, WrongSecretError, SealError or ArchiveError, each with a message for the administrator.
    """
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    sealed = folder / SEALED_NAME
    document = envelopes.extract_archive(path, sealed)
    data_key = sealing.open_slots(envelopes.slots_of(document), secret)
    archive = SealedArchive(sealed, data_key)
    manifest = archive.verify()
    _same_backup(document, manifest)
    problems = provider.check(archive, manifest, folder / WORK_NAME) if check else []
    return OpenedBackup(document, archive, manifest, problems)


def _same_backup(document: Mapping[str, Any], manifest: Manifest) -> None:
    """The envelope is in clear and anyone could have changed it; what is inside the archive tells the truth."""
    for name in ("platform", "inventory_id", "created_at", "partial", "cluster_name", "node_names"):
        if manifest.fields.get(name) != document.get(name):
            raise ArchiveError(f"The envelope says another {name} than the archive: it was changed after the backup")
