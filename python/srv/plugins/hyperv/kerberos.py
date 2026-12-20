# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""Kerberos for the WinRM connections to Hyper-V hosts.

Kerberos needs the account's realm, a domain controller and the DNS name of the host, and the server is often outside
the domain, does not use its DNS and knows a host by its address alone. A host knows all of it. So every scan of an
inventory asks one (scripts/domain.ps1) and keeps the answer with the inventory, and the next connections sign in with
Kerberos. NTLM remains for local accounts, for the first connection and for a domain that Kerberos cannot reach.
"""

from __future__ import annotations

import functools
import ipaddress
import logging
import os
import re
import threading
import time
from pathlib import Path
from typing import Any

from ...core.credential_encryption import credential_key_path

logger = logging.getLogger(__name__)

CONFIG_FILE_NAME = "krb5-hyperv.conf"
SYSTEM_CONFIG = "/etc/krb5.conf"
# An attempt without an answer from a domain controller takes many seconds, so a failed one is not repeated at once.
RETRY_AFTER_SECONDS = 600
CONTROLLERS_KEPT = 5
# Windows lets no domain give tickets for less than ten minutes, and no answer of a host is waited for as long.
SIGN_IN_AGAIN_SECONDS = 300

_DNS_NAME = re.compile(r"[A-Za-z0-9_](?:[A-Za-z0-9_-]*[A-Za-z0-9_])?(?:\.[A-Za-z0-9_](?:[A-Za-z0-9_-]*[A-Za-z0-9_])?)+")
# The characters Windows allows in no account name, and those with a meaning in a Kerberos principal.
_NOT_IN_ACCOUNT_NAMES = re.compile(r'[\x00-\x1f"/\\\[\]:;|=,+*?<>@]')
_LIBRARY_DETAIL = re.compile(r"Minor \(\d+\): (.+?)(?:, Context: .*)?$")
_TRAILING_CODE = re.compile(r"\s+-\d+$")

# Protocol errors of Kerberos (RFC 4120) as the library numbers them.
_ERROR_BASE = -1765328384
_HOST_UNKNOWN = _ERROR_BASE + 7
_ACCOUNT_REVOKED = _ERROR_BASE + 18
_PASSWORD_EXPIRED = _ERROR_BASE + 23
_PASSWORD_WRONG = _ERROR_BASE + 24
_TICKET_OF_ANOTHER_HOST = _ERROR_BASE + 41
_NO_CONTROLLER_KNOWN = _ERROR_BASE + 154
_NO_CONTROLLER_ANSWERS = _ERROR_BASE + 156
_REFUSED_ACCOUNT = {
    _ACCOUNT_REVOKED: "the account is disabled or locked out",
    _PASSWORD_EXPIRED: "the password has expired",
    _PASSWORD_WRONG: "the password is wrong",
}

_lock = threading.Lock()
_realms: dict[str, list[str]] = {}
_failed_until: dict[tuple[str, str], float] = {}


@functools.lru_cache(maxsize=1)
def available() -> bool:
    """Whether this server has the Python modules that pyspnego needs for Kerberos."""
    try:
        import gssapi  # noqa: F401
        import krb5  # noqa: F401
    except (ImportError, OSError) as exc:
        logger.info("Hyper-V hosts are signed in to with NTLM: Kerberos is not available on this server (%s)", exc)
        return False
    return True


def learned_names(account: str, answer: dict[str, Any], hosts: dict[str, str]) -> dict[str, Any]:
    """What to keep with an inventory of a host's answer (domain.ps1); empty for an account that has no domain.

    hosts are the DNS names of the nodes by the addresses and names this server may reach them at.
    """
    user = str(answer.get("user") or "").strip()
    domain = _dns_name(answer.get("domain"))
    if not domain or not user or _NOT_IN_ACCOUNT_NAMES.search(user):
        return {}
    realms = []
    for row in answer.get("realms") or []:
        name = _dns_name(row.get("domain")) if isinstance(row, dict) else ""
        controllers = (
            [address for address in map(_controller, _strings(row.get("controllers"))) if address] if name else []
        )
        if controllers:
            realms.append({"name": name.upper(), "controllers": controllers[:CONTROLLERS_KEPT]})
    return {
        "account": account,
        "principal": f"{user}@{domain.upper()}",
        "realms": realms,
        "hosts": [
            {"address": address.lower(), "name": _dns_name(name)}
            for address, name in sorted(hosts.items())
            if address and _dns_name(name)
        ],
    }


def principal_of(account: str, learned: dict[str, Any]) -> str:
    """The Kerberos name of an inventory's account; empty when only NTLM can sign it in.

    What a host said is used for the account it was asked with. Without it only user@domain names a realm.
    """
    if learned.get("principal") and str(learned.get("account") or "").lower() == account.lower():
        return str(learned["principal"])
    user, at, domain = account.partition("@")
    if at and user and _dns_name(domain) and not _NOT_IN_ACCOUNT_NAMES.search(user):
        return f"{user}@{domain.upper()}"
    return ""


def host_names(address: str, learned: dict[str, Any]) -> list[str]:
    """The DNS names the host at an address may have, the likeliest first.

    The address of a cluster moves from node to node, so the names of all nodes follow the one it last had.
    """
    wanted = address.lower()
    rows = [row for row in learned.get("hosts") or [] if isinstance(row, dict)]
    names = [str(row.get("name") or "") for row in rows if row.get("address") == wanted]
    if not names and not _is_address(wanted):
        names.append(_dns_name(wanted))
    names += [str(row.get("name") or "") for row in rows]
    return [name for name in dict.fromkeys(names) if name]


def prepare(learned: dict[str, Any]) -> None:
    """Make the domain controllers the hosts named known to the Kerberos library of this process."""
    with _lock:
        for row in learned.get("realms") or []:
            _realms[str(row["name"])] = [str(address) for address in row["controllers"]]
        path = credential_key_path().parent / CONFIG_FILE_NAME
        text = _config_text(_realms)
        try:
            current = path.read_text(encoding="utf-8") if path.is_file() else None
            if current != text:
                path.parent.mkdir(parents=True, exist_ok=True)
                temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
                temporary.write_text(text, encoding="utf-8")
                os.replace(temporary, path)
        except OSError as exc:
            logger.warning("Could not write the Kerberos configuration for Hyper-V hosts, %s: %s", path, exc)
            return
        # The administrator's own configuration comes first, so what it says wins over what the hosts said.
        configured = os.environ.get("KRB5_CONFIG") or SYSTEM_CONFIG
        if str(path) not in configured.split(":"):
            os.environ["KRB5_CONFIG"] = f"{configured}:{path}"


def is_worth_trying(principal: str, host: str) -> bool:
    with _lock:
        until = max(_failed_until.get((principal.lower(), name), 0.0) for name in (host.lower(), ""))
        return time.monotonic() >= until


def remember_failure(principal: str, host: str, exc: BaseException | None) -> None:
    """Keep to NTLM for a while: on that host, or on every host when no domain controller was found or answered."""
    everywhere = _error_code(exc) in (_NO_CONTROLLER_KNOWN, _NO_CONTROLLER_ANSWERS)
    with _lock:
        _failed_until[(principal.lower(), "" if everywhere else host.lower())] = time.monotonic() + RETRY_AFTER_SECONDS


def forget_failures() -> None:
    with _lock:
        _failed_until.clear()


def is_sign_in_failure(exc: BaseException) -> bool:
    """Whether a connection failed at signing in with Kerberos, and not on the network or after the sign-in."""
    return type(exc).__name__ in ("Krb5Error", "AuthenticationError") or any(
        base.__name__ == "SpnegoError" for base in type(exc).__mro__
    )


def refused_account(exc: BaseException) -> str:
    """Why the domain refused the account itself, which NTLM would only repeat and count as one more bad attempt."""
    return _REFUSED_ACCOUNT.get(_error_code(exc), "")


def failure_reason(exc: BaseException | None) -> str:
    """What the Kerberos library said, without the codes and the general text around it."""
    lines = str(exc or "").strip().splitlines()
    if not lines:
        return type(exc).__name__
    detail = _LIBRARY_DETAIL.search(lines[0])
    return detail.group(1) if detail else _TRAILING_CODE.sub("", lines[0])


def is_another_host(exc: BaseException) -> bool:
    """Whether the ticket was for a name the answering host does not have."""
    return _error_code(exc) in (_HOST_UNKNOWN, _TICKET_OF_ANOTHER_HOST)


def keep_signed_in(client: Any) -> None:
    """Let a WinRM client outlive its ticket by signing in again long before the ticket ends.

    A sign-in is of no use once its ticket has expired, on either side: the host refuses the messages sealed with it,
    and an answer the host gave before can no longer be opened here, so what a command printed would be lost. The
    commands that run on the host belong to the account and not to the sign-in, so they go on.
    """
    transport = client.wsman.transport
    send = transport.send
    signed_in_at = time.monotonic()

    def send_signed_in(message: bytes, **options: Any) -> bytes:
        nonlocal signed_in_at
        if time.monotonic() - signed_in_at < SIGN_IN_AGAIN_SECONDS:
            return send(message, **options)

        session, encryption = transport.session, transport.encryption
        transport.session = transport.encryption = None
        try:
            answer = send(message, **options)
        except Exception as exc:
            if not is_sign_in_failure(exc):
                raise
            # Nothing was sent, and the ticket in use is still good: the next try follows as if this one had worked.
            logger.warning("Could not sign in to %s again with Kerberos: %s", transport.endpoint, failure_reason(exc))
            transport.session, transport.encryption = session, encryption
            answer = send(message, **options)
        else:
            logger.debug("Signed in to %s again with Kerberos", transport.endpoint)
            if session is not None:
                session.close()
        signed_in_at = time.monotonic()
        return answer

    transport.send = send_signed_in


def _error_code(exc: BaseException | None) -> int:
    for _ in range(5):
        if exc is None:
            break
        code = getattr(exc, "err_code", None) or getattr(exc, "min_code", None)
        if isinstance(code, int) and code:
            # GSSAPI tells the same codes as unsigned numbers.
            return code - (1 << 32) if code > 0x7FFFFFFF else code
        exc = exc.__cause__ or exc.__context__
    return 0


def _config_text(realms: dict[str, list[str]]) -> str:
    lines = [
        "# Written by AltaStor Backup & Replication from what its Hyper-V hosts said of their domains.",
        f"# It is written again when that changes: put settings of your own into {SYSTEM_CONFIG}, which wins.",
        "[libdefaults]",
        "    rdns = false",
        "    dns_canonicalize_hostname = false",
        "[realms]",
    ]
    for realm, controllers in sorted(realms.items()):
        lines += [f"    {realm} = {{", *(f"        kdc = {controller}" for controller in controllers), "    }"]
    lines.append("[domain_realm]")
    for realm in sorted(realms):
        lines += [f"    .{realm.lower()} = {realm}", f"    {realm.lower()} = {realm}"]
    return "\n".join(lines) + "\n"


def _strings(value: Any) -> list[str]:
    return [str(item) for item in (value if isinstance(value, list) else [value]) if item]


def _is_address(value: str) -> bool:
    try:
        ipaddress.ip_address(value)
    except ValueError:
        return False
    return True


def _dns_name(value: Any) -> str:
    """A DNS name with a domain in lower case; empty for anything else, also a name without a domain."""
    name = str(value or "").strip().rstrip(".").lower()
    return name if _DNS_NAME.fullmatch(name) and not _is_address(name) else ""


def _controller(value: str) -> str:
    """A domain controller as the configuration names it; empty for what is neither an address nor a DNS name."""
    try:
        address = ipaddress.ip_address(value.strip())
    except ValueError:
        return _dns_name(value)
    return f"[{address}]" if address.version == 6 else str(address)
