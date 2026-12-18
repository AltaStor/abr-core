# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""Sealing the archive of an inventory backup.

The archive is encrypted with a random data key, in chunks, so that a large archive is never held whole in memory.
The data key is wrapped once for each secret that opens the backup: the job's password and, when the job has one,
the recovery key.
The wrapped keys are the slots, kept in the envelope in clear.
Whoever has one secret gets the data key, and whoever has none cannot read the archive.
The recovery key is made once, shown once and never kept.
It is a private key: the job keeps its public half, which is no secret, and wraps the data key of every backup to it, so
that a run needs nothing the administrator has put away.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import os
import struct
from typing import Any, BinaryIO

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

CIPHER = "aes-256-gcm-chunked"
MAGIC = b"ABRI1\x00"
CHUNK_BYTES = 1 << 20
# Largest ciphertext a chunk header may announce: a chunk and its tag. Anything above is a damaged or a hostile file.
MAX_RECORD_BYTES = CHUNK_BYTES * 4 + 16
KEY_BYTES = 32
SALT_BYTES = 16
NONCE_BYTES = 12
PBKDF2_ITERATIONS = 600_000
RECOVERY_PREFIX = "abrk1-"
RECOVERY_CHECK_BYTES = 3
_SLOT_AAD = b"abr-inventory-backup-slot"


class SealError(Exception):
    """The sealed data is damaged: truncated, altered or not a sealed archive."""


class WrongSecretError(Exception):
    """None of the backup's slots opens with the secret given."""


# ---- the recovery key -------------------------------------------------------------------------------------------


def new_recovery_key() -> tuple[str, bytes]:
    """A fresh recovery key and its public half.

    The key is text the administrator can write down: abrk1- and 14 groups of 4 letters and digits.
    The last 3 bytes of the 35 behind it are a check of the first 32, so that a typing mistake is told apart from a
    key that belongs to another backup.
    The public half is what the job keeps to wrap the data keys of its backups.
    """
    private = X25519PrivateKey.generate()
    raw = private.private_bytes(
        serialization.Encoding.Raw, serialization.PrivateFormat.Raw, serialization.NoEncryption()
    )
    return _recovery_text(raw), _public_bytes(private.public_key())


def _public_bytes(public: X25519PublicKey) -> bytes:
    return public.public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)


def recovery_public_key(text: str) -> bytes:
    """The public half of a recovery key typed by hand; raises ValueError as recovery_key_bytes does."""
    return _public_bytes(X25519PrivateKey.from_private_bytes(recovery_key_bytes(text)).public_key())


def _recovery_text(key: bytes) -> str:
    check = hashlib.sha256(b"abr-recovery-key" + key).digest()[:RECOVERY_CHECK_BYTES]
    text = base64.b32encode(key + check).decode("ascii")
    return RECOVERY_PREFIX + "-".join(text[index : index + 4] for index in range(0, len(text), 4))


def looks_like_recovery_key(secret: str) -> bool:
    return secret.strip().lower().startswith(RECOVERY_PREFIX)


def recovery_key_bytes(text: str) -> bytes:
    """The 32 bytes behind a recovery key typed by hand: case, spaces and dashes do not matter.

    Raises ValueError when the text is not a recovery key or its check fails.
    """
    cleaned = text.strip().lower()
    if not cleaned.startswith(RECOVERY_PREFIX):
        raise ValueError("This is not a recovery key")
    body = cleaned[len(RECOVERY_PREFIX) :].replace("-", "").replace(" ", "").upper()
    try:
        raw = base64.b32decode(body)
    except (binascii.Error, ValueError) as exc:
        raise ValueError("The recovery key has characters it cannot have") from exc
    if len(raw) != KEY_BYTES + RECOVERY_CHECK_BYTES:
        raise ValueError("The recovery key has the wrong length")
    key, check = raw[:KEY_BYTES], raw[KEY_BYTES:]
    if hashlib.sha256(b"abr-recovery-key" + key).digest()[:RECOVERY_CHECK_BYTES] != check:
        raise ValueError("The recovery key has a typing mistake: its check does not match")
    return key


# ---- the slots ---------------------------------------------------------------------------------------------------


def new_data_key() -> bytes:
    return os.urandom(KEY_BYTES)


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def _unb64(text: Any) -> bytes:
    try:
        return base64.b64decode(str(text), validate=True)
    except (binascii.Error, ValueError) as exc:
        raise SealError("A key slot holds data that is not base64") from exc


def _password_key(password: str, salt: bytes, iterations: int) -> bytes:
    if not password:
        raise ValueError("The password must not be empty")
    return PBKDF2HMAC(algorithm=hashes.SHA256(), length=KEY_BYTES, salt=salt, iterations=iterations).derive(
        password.encode("utf-8")
    )


def _recovery_wrapping_key(shared: bytes, ephemeral_public: bytes) -> bytes:
    return HKDF(
        algorithm=hashes.SHA256(), length=KEY_BYTES, salt=ephemeral_public, info=b"abr-inventory-backup-recovery"
    ).derive(shared)


def make_slots(
    data_key: bytes,
    *,
    password: str,
    recovery_public: bytes | None = None,
    iterations: int = PBKDF2_ITERATIONS,
) -> list[dict[str, Any]]:
    """The slots that open data_key: one for the password, and one for the recovery key when its public half is given.

    The recovery slot holds the data key wrapped to that public key with a key agreement, so the recovery key itself is
    not needed to make it.
    """
    slots = []
    salt, nonce = os.urandom(SALT_BYTES), os.urandom(NONCE_BYTES)
    wrapped = AESGCM(_password_key(password, salt, iterations)).encrypt(nonce, data_key, _SLOT_AAD)
    slots.append(
        {
            "type": "password",
            "kdf": "pbkdf2-sha256",
            "iterations": iterations,
            "salt": _b64(salt),
            "nonce": _b64(nonce),
            "wrapped_key": _b64(wrapped),
        }
    )
    if recovery_public is not None:
        ephemeral = X25519PrivateKey.generate()
        ephemeral_public = _public_bytes(ephemeral.public_key())
        shared = ephemeral.exchange(X25519PublicKey.from_public_bytes(recovery_public))
        nonce = os.urandom(NONCE_BYTES)
        wrapped = AESGCM(_recovery_wrapping_key(shared, ephemeral_public)).encrypt(nonce, data_key, _SLOT_AAD)
        slots.append(
            {
                "type": "recovery",
                "kdf": "x25519-hkdf-sha256",
                "ephemeral_public": _b64(ephemeral_public),
                "nonce": _b64(nonce),
                "wrapped_key": _b64(wrapped),
            }
        )
    return slots


def slot_types(slots: list[dict[str, Any]]) -> list[str]:
    return [str(slot.get("type")) for slot in slots]


def open_slots(slots: list[dict[str, Any]], secret: str) -> bytes:
    """The data key a secret opens: a recovery key opens the recovery slot, any other secret the password slot.

    Raises WrongSecretError when it opens none, and SealError when a slot is not a slot.
    """
    wanted = "recovery" if looks_like_recovery_key(secret) else "password"
    candidates = [slot for slot in slots if isinstance(slot, dict) and slot.get("type") == wanted]
    if not candidates:
        what = "a recovery key" if wanted == "recovery" else "a password"
        raise WrongSecretError(f"This backup cannot be opened with {what}: it has no slot for one")
    for slot in candidates:
        try:
            if wanted == "recovery":
                ephemeral_public = _unb64(slot.get("ephemeral_public"))
                private = X25519PrivateKey.from_private_bytes(recovery_key_bytes(secret))
                shared = private.exchange(X25519PublicKey.from_public_bytes(ephemeral_public))
                wrapping = _recovery_wrapping_key(shared, ephemeral_public)
            else:
                iterations = int(slot.get("iterations") or 0)
                if iterations < 1:
                    raise SealError("A password slot has no iteration count")
                wrapping = _password_key(secret, _unb64(slot.get("salt")), iterations)
        except ValueError as exc:
            raise WrongSecretError(str(exc)) from exc
        try:
            key = AESGCM(wrapping).decrypt(_unb64(slot.get("nonce")), _unb64(slot.get("wrapped_key")), _SLOT_AAD)
        except InvalidTag:
            continue
        if len(key) != KEY_BYTES:
            raise SealError("A key slot holds a key of the wrong length")
        return key
    raise WrongSecretError(
        "The recovery key is not the one of this backup"
        if wanted == "recovery"
        else "The password is not the one of this backup"
    )


# ---- the chunks --------------------------------------------------------------------------------------------------
#
# A sealed stream is MAGIC, then records: a flag byte (0 for a record with more after it, 1 for the last), the length of
# the ciphertext in 4 bytes, and the ciphertext. The nonce is the record's number; the data key seals one archive only,
# so no nonce repeats. The flag and the magic are authenticated, so that a cut stream, a stream with records swapped
# and a stream with a record added all fail.


def _nonce(index: int) -> bytes:
    return b"\x00\x00\x00\x00" + struct.pack(">Q", index)


def _aad(flag: int) -> bytes:
    return MAGIC + bytes([flag])


class SealWriter:
    """A file object that encrypts what is written to it into destination. Close it to write the last record."""

    def __init__(self, destination: BinaryIO, data_key: bytes, *, chunk_bytes: int = CHUNK_BYTES) -> None:
        self._destination = destination
        self._cipher = AESGCM(data_key)
        self._chunk_bytes = chunk_bytes
        self._buffer = bytearray()
        self._index = 0
        self._closed = False
        destination.write(MAGIC)

    def writable(self) -> bool:
        return True

    def write(self, data: bytes) -> int:
        if self._closed:
            raise ValueError("write to a closed SealWriter")
        self._buffer += data
        # Keep one chunk back: the last record is the one that carries the flag, and an empty stream still has one.
        while len(self._buffer) > self._chunk_bytes:
            self._record(bytes(self._buffer[: self._chunk_bytes]), 0)
            del self._buffer[: self._chunk_bytes]
        return len(data)

    def _record(self, plain: bytes, flag: int) -> None:
        cipher = self._cipher.encrypt(_nonce(self._index), plain, _aad(flag))
        self._destination.write(bytes([flag]) + struct.pack(">I", len(cipher)) + cipher)
        self._index += 1

    def flush(self) -> None:
        pass

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            self._record(bytes(self._buffer), 1)
            self._buffer.clear()


class SealReader:
    """A file object that decrypts a sealed stream. A damaged stream raises SealError when the damage is reached."""

    def __init__(self, source: BinaryIO, data_key: bytes) -> None:
        self._source = source
        self._cipher = AESGCM(data_key)
        self._buffer = bytearray()
        self._index = 0
        self._last_seen = False
        if self._take(len(MAGIC)) != MAGIC:
            raise SealError("This is not a sealed inventory backup")

    def readable(self) -> bool:
        return True

    def _take(self, size: int) -> bytes:
        data = self._source.read(size)
        if len(data) != size:
            raise SealError("The sealed archive is cut short")
        return data

    def _next_record(self) -> bool:
        """Decrypt the next record into the buffer; False once the last one has been read."""
        if self._last_seen:
            return False
        flag = self._take(1)[0]
        if flag not in (0, 1):
            raise SealError("The sealed archive is damaged")
        (length,) = struct.unpack(">I", self._take(4))
        if length < 16 or length > MAX_RECORD_BYTES:
            raise SealError("The sealed archive is damaged")
        cipher = self._take(length)
        try:
            self._buffer += self._cipher.decrypt(_nonce(self._index), cipher, _aad(flag))
        except InvalidTag as exc:
            raise SealError("The sealed archive is damaged or altered") from exc
        self._index += 1
        if flag == 1:
            self._last_seen = True
            if self._source.read(1):
                raise SealError("The sealed archive has data after its last record")
        return True

    def read(self, size: int = -1) -> bytes:
        while (size < 0 or len(self._buffer) < size) and self._next_record():
            pass
        if size < 0:
            size = len(self._buffer)
        data = bytes(self._buffer[:size])
        del self._buffer[:size]
        return data

    def drain(self) -> None:
        """Read to the end, so that a truncation or an alteration after the last member is found."""
        while self._next_record():
            self._buffer.clear()
