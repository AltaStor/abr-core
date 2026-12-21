# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""The object an inventory backup is stored as: an envelope in clear and the sealed archive.

The object is one JSON document, like the configuration backups, kept in a repository's folder .abr-inventory as
abr-inventory-<inventory ID>-<UTC time>-job-<job ID>.abrm; a name without the job is one made before jobs were named.
The envelope says what the backup is without a secret: the platform and its versions, the inventory, the cluster and
node names, the time, the parts present, counts and sizes, whether it is partial, and the key slots.
No node addresses and no secrets are in it.
The archive follows as the last key, in base64, so that a reader can take the envelope from the head of a large object.
"""

from __future__ import annotations

import base64
import binascii
import json
import re
from pathlib import Path
from typing import Any, BinaryIO

from .sealing import CIPHER

ENVELOPE_FORMAT = "altastor-inventory-backup"
ENVELOPE_VERSION = 1
OBJECT_PREFIX = "abr-inventory-"
ARCHIVE_KEY = "archive_base64"
_MARKER = b',"' + ARCHIVE_KEY.encode() + b'":"'
_TAIL = b'"}'
# The head of an object that holds the envelope; an envelope is a few kilobytes
_HEAD_LIMIT = 4 << 20
_BLOCK = 3 << 18
_ID = r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}"
_NAME = re.compile(rf"^abr-inventory-({_ID})-([0-9]{{8}}T[0-9]{{6}}Z)(?:-job-({_ID}))?$")
_TIME = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z$")


class EnvelopeError(Exception):
    """The object is not an inventory backup, or its envelope is damaged."""


def compact_time(created_at: str) -> str:
    """2026-12-15T12:30:00Z as 20261215T123000Z, the form in an object's name."""
    if not _TIME.match(created_at):
        raise EnvelopeError(f"{created_at!r} is not a UTC time to the second")
    return created_at.replace("-", "").replace(":", "")


def object_name(inventory_id: str, created_at: str, job_id: str | None = None) -> str:
    """The name of an inventory's backup in a repository, without the .abrm the disk tool adds."""
    name = f"{OBJECT_PREFIX}{inventory_id}-{compact_time(created_at)}" + (f"-job-{job_id}" if job_id else "")
    if not _NAME.match(name):
        raise EnvelopeError(f"{inventory_id!r} or {job_id!r} cannot be part of an object name")
    return name


def parse_object_name(name: str) -> tuple[str, str] | None:
    """The inventory ID and the compact UTC time of an object's name, or None when it is not an inventory backup's."""
    found = _NAME.match(name.removesuffix(".abrm"))
    return (found.group(1), found.group(2)) if found else None


def job_of_name(name: str) -> str | None:
    found = _NAME.match(name.removesuffix(".abrm"))
    return found.group(3) if found else None


def make_envelope(
    *,
    platform: str,
    platform_version: str | None,
    product_version: str | None,
    server_id: str | None,
    inventory_id: str,
    inventory_name: str,
    cluster_name: str | None,
    node_names: list[str],
    created_at: str,
    parts: list[str],
    counts: dict[str, int],
    sizes: dict[str, int],
    partial: bool,
    slots: list[dict[str, Any]],
) -> dict[str, Any]:
    """The envelope for an archive; the object writer adds the archive to it."""
    return {
        "format": ENVELOPE_FORMAT,
        "format_version": ENVELOPE_VERSION,
        "platform": platform,
        "platform_version": platform_version,
        "product_version": product_version,
        "server_id": server_id,
        "inventory_id": inventory_id,
        "inventory_name": inventory_name,
        "cluster_name": cluster_name,
        "node_names": list(node_names),
        "created_at": created_at,
        "parts": list(parts),
        "counts": dict(counts),
        "sizes": dict(sizes),
        "partial": bool(partial),
        "encryption": {"cipher": CIPHER, "slots": slots},
    }


def check_envelope(envelope: Any) -> dict[str, Any]:
    """The envelope when it is one this server reads; raises EnvelopeError naming the first thing wrong."""
    if not isinstance(envelope, dict) or envelope.get("format") != ENVELOPE_FORMAT:
        raise EnvelopeError("This is not an inventory backup")
    if envelope.get("format_version") != ENVELOPE_VERSION:
        raise EnvelopeError(
            f"This inventory backup has the format version {envelope.get('format_version')!r}, which this server "
            "cannot read"
        )
    for name in ("platform", "inventory_id", "inventory_name", "created_at"):
        if not isinstance(envelope.get(name), str) or not envelope[name]:
            raise EnvelopeError(f"The envelope has no {name}")
    if not _TIME.match(envelope["created_at"]):
        raise EnvelopeError("The envelope's time is not a UTC time")
    if not isinstance(envelope.get("node_names"), list) or not all(isinstance(n, str) for n in envelope["node_names"]):
        raise EnvelopeError("The envelope's node names are not a list of names")
    encryption = envelope.get("encryption")
    if not isinstance(encryption, dict) or encryption.get("cipher") != CIPHER:
        raise EnvelopeError("The envelope names a cipher this server does not know")
    slots = encryption.get("slots")
    if not isinstance(slots, list) or not slots or not all(isinstance(slot, dict) for slot in slots):
        raise EnvelopeError("The envelope has no key slots")
    return envelope


def slots_of(envelope: dict[str, Any]) -> list[dict[str, Any]]:
    return list(check_envelope(envelope)["encryption"]["slots"])


# ---- writing and reading the object -----------------------------------------------------------------------------


def write_object(destination: Path, envelope: dict[str, Any], archive: Path) -> int:
    """Write the object: the envelope, and the sealed archive file as base64 in the last key. Answers its size."""
    check_envelope(envelope)
    if ARCHIVE_KEY in envelope:
        raise EnvelopeError("The envelope has an archive already")
    head = json.dumps(envelope, separators=(",", ":"), ensure_ascii=True).encode("ascii")
    with destination.open("wb") as out, archive.open("rb") as source:
        out.write(head[:-1] + _MARKER)
        while True:
            block = source.read(_BLOCK)
            if not block:
                break
            out.write(base64.b64encode(block))
        out.write(_TAIL)
    return destination.stat().st_size


def _locate(source: BinaryIO) -> tuple[bytes, int | None]:
    """The bytes of an object up to the archive's marker, and where the archive's base64 starts; None when the marker
    is not in the head."""
    seen = bytearray()
    while len(seen) < _HEAD_LIMIT:
        block = source.read(65536)
        if not block:
            break
        start = max(0, len(seen) - len(_MARKER))
        seen += block
        at = seen.find(_MARKER, start)
        if at >= 0:
            return bytes(seen[:at]), at + len(_MARKER)
    return bytes(seen), None


def read_envelope(source: Path) -> dict[str, Any]:
    """The envelope of an object, from its head when the archive is the last key, as write_object makes it.

    An object whose keys are in another order is read whole.
    """
    with source.open("rb") as stream:
        head, start = _locate(stream)
    try:
        if start is not None:
            envelope = json.loads(head + b"}")
        else:
            envelope = json.loads(source.read_bytes())
            if isinstance(envelope, dict):
                envelope.pop(ARCHIVE_KEY, None)
    except ValueError as exc:
        raise EnvelopeError(f"The object is not JSON: {exc}") from exc
    return check_envelope(envelope)


def extract_archive(source: Path, destination: Path) -> dict[str, Any]:
    """Write the sealed archive of an object to destination and answer the envelope.

    An object made by write_object is decoded as it is read, never held whole.
    """
    envelope = read_envelope(source)
    with source.open("rb") as stream:
        _, start = _locate(stream)
        if start is None:
            document = json.loads(source.read_bytes())
            text = document.get(ARCHIVE_KEY)
            if not isinstance(text, str):
                raise EnvelopeError("The object holds no archive")
            destination.write_bytes(_decode(text.encode("ascii", "replace")))
            return envelope
        end = source.stat().st_size - len(_TAIL)
        if end < start:
            raise EnvelopeError("The object is cut short: its archive has no end")
        stream.seek(end)
        if stream.read(len(_TAIL)) != _TAIL:
            raise EnvelopeError("The object is cut short: its archive has no end")
        stream.seek(start)
        left = end - start
        with destination.open("wb") as out:
            while left > 0:
                # A multiple of 4, so that every block is whole base64
                block = stream.read(min(_BLOCK, left))
                if len(block) != min(_BLOCK, left):
                    raise EnvelopeError("The object is cut short: its archive has no end")
                out.write(_decode(block))
                left -= len(block)
    return envelope


def _decode(data: bytes) -> bytes:
    try:
        return base64.b64decode(data, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise EnvelopeError("The archive in the object is not valid base64") from exc
