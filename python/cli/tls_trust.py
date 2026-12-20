# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import hashlib
import json
import logging
import os
import socket
import ssl
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import serialization

from .errors import CliStructuredError
from .exit_codes import GENERAL_ERROR
from .token_store import CONFIG_DIR_ENV_VAR, write_private_json

logger = logging.getLogger(__name__)


def _config_dir() -> Path:
    override = os.environ.get(CONFIG_DIR_ENV_VAR)
    if override:
        return Path(override).expanduser()
    return Path.home() / ".altastor-backup"


def _trust_store_path() -> Path:
    return _config_dir() / "trusted_certs.json"


def _load_all() -> dict[str, str]:
    path = _trust_store_path()
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _save_all(data: dict[str, str]) -> None:
    write_private_json(_trust_store_path(), data)


def _presented_certificate(context: ssl.SSLContext, host: str, port: int, timeout: float) -> bytes:
    with socket.create_connection((host, port), timeout=timeout) as sock:
        with context.wrap_socket(sock, server_hostname=host) as tls_sock:
            return tls_sock.getpeercert(binary_form=True)


def _ca_verified_fingerprint(host: str, port: int, timeout: float = 5.0) -> str | None:
    try:
        return _spki_fingerprint(_presented_certificate(ssl.create_default_context(), host, port, timeout))
    except OSError:
        return None


def _spki_fingerprint(der_cert: bytes) -> str:
    cert = x509.load_der_x509_certificate(der_cert)
    spki = cert.public_key().public_bytes(
        encoding=serialization.Encoding.DER,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    return hashlib.sha256(spki).hexdigest()


def check_server_key(host: str, port: int, der_cert: bytes | None) -> None:
    """Compares the key of the certificate a connection to host:port presented with the one trusted for it, and
    raises before anything is sent over that connection when they differ. The first key seen is trusted from then on."""
    key = f"{host}:{port}"
    if not der_cert:
        raise CliStructuredError(
            code="tls_server_key_unknown",
            message=f"{key} presented no certificate, so its key cannot be checked. Refusing to connect.",
            exit_code=GENERAL_ERROR,
        )

    fingerprint = _spki_fingerprint(der_cert)
    known = _load_all()
    stored = known.get(key)
    if stored == fingerprint:
        return

    if stored is not None:
        # The connection proved that the server holds this key, so a CA that vouches for the key on another
        # connection vouches for this one as well.
        if _ca_verified_fingerprint(host, port) != fingerprint:
            raise CliStructuredError(
                code="tls_server_key_changed",
                message=(
                    f"The public key presented by {key} does not match the one trusted on a previous "
                    f"connection. A routine certificate renewal alone would not cause this (the same key "
                    f"is reused across renewals, see python/srv/core/tls_bootstrap.py) -- this means the "
                    f"server's private key itself changed, which could be a legitimate key rotation, or "
                    f"traffic to it being intercepted. Refusing to connect.\n"
                    f"If the server now uses a certificate issued by your organisation's CA, add that CA to this "
                    f"machine's trusted certificates (or point SSL_CERT_FILE at it) and the CLI accepts the new "
                    f"certificate. Otherwise, if this change is expected, remove the \"{key}\" entry from "
                    f"{_trust_store_path()} to trust the new key."
                ),
                exit_code=GENERAL_ERROR,
            )
        logger.info(
            "%s now presents a certificate that a CA this machine trusts issued for %s; trusting its new key.",
            key,
            host,
        )

    known[key] = fingerprint
    try:
        _save_all(known)
    except OSError as exc:
        # Raised as the CLI's own error: in the middle of a connection an OSError would pass for a lost one
        raise CliStructuredError(
            code="tls_trust_store_failed",
            message=f"The public key of {key} could not be stored in {_trust_store_path()}: {exc}. Refusing to connect.",
            exit_code=GENERAL_ERROR,
        ) from exc
