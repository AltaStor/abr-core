# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""WinRM clients that stay signed in as long as a run needs them.

Over HTTP every message is sealed with keys that belong to one connection and one sign-in. Windows closes a connection
nothing was sent on for two minutes, as happens to the connection of a disk that is done while another one is still
written. The WinRM library then opens a new connection without a word and seals the next message with the keys of the
old one, and a Kerberos sign-in ends with its ticket.
"""

from __future__ import annotations

import logging
import time
from typing import Any

from . import kerberos

logger = logging.getLogger(__name__)


def keep_signed_in(client: Any, again_after: float | None = None) -> None:
    """Let a client sign in again when the host cannot read its messages any more, and every again_after seconds.

    The second is for a ticket. Once it has expired, the host refuses the messages sealed with it, and an answer the
    host gave before can no longer be opened here, so what a command printed would be lost. The commands that run on
    the host belong to the account and not to the sign-in, so they go on.
    """
    transport = client.wsman.transport
    send = transport.send
    signed_in_at = time.monotonic()

    def send_signed_in(message: bytes, **options: Any) -> bytes:
        nonlocal signed_in_at
        if again_after and time.monotonic() - signed_in_at >= again_after:
            answer = _send_with_a_new_ticket(transport, send, message, options)
            signed_in_at = time.monotonic()
            return answer
        try:
            return send(message, **options)
        except Exception as exc:
            if not is_unread(exc):
                raise
        # The host has done nothing with a message it could not read, so the same one may be sent again.
        logger.debug("%s could not read a message; signing in again", transport.endpoint)
        session = transport.session
        transport.session = transport.encryption = None
        if session is not None:
            session.close()
        answer = send(message, **options)
        signed_in_at = time.monotonic()
        return answer

    transport.send = send_signed_in


def is_unread(exc: BaseException) -> bool:
    """Whether a host refused a message it could not open: an HTTP 400 without the fault that WinRM explains errors with."""
    return (
        type(exc).__name__ == "WinRMTransportError"
        and getattr(exc, "code", None) == 400
        and not str(getattr(exc, "response_text", "") or "").strip()
    )


def _send_with_a_new_ticket(transport: Any, send: Any, message: bytes, options: dict[str, Any]) -> bytes:
    session, encryption = transport.session, transport.encryption
    transport.session = transport.encryption = None
    try:
        answer = send(message, **options)
    except Exception as exc:
        if not kerberos.is_sign_in_failure(exc):
            raise
        # Nothing was sent, and the ticket in use is still good: the next try follows as if this one had worked.
        logger.warning(
            "Could not sign in to %s again with Kerberos: %s", transport.endpoint, kerberos.failure_reason(exc)
        )
        transport.session, transport.encryption = session, encryption
        return send(message, **options)
    logger.debug("Signed in to %s again with Kerberos", transport.endpoint)
    if session is not None:
        session.close()
    return answer
