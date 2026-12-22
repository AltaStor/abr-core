# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""How often passwords and second-factor codes may be tried.

Whoever reaches the API can try a password, so the limits keep a stranger from guessing one, from locking a user out
and from loading the server. Only refused attempts count, each for four things:

- the user name together with the client's address (``ABR_LOGIN_MAX_ATTEMPTS`` in ``ABR_LOGIN_LOCKOUT_SECONDS``),
- the address, whatever the names (``ABR_LOGIN_ADDRESS_MAX_ATTEMPTS`` an hour),
- the name, whatever the addresses: its passwords (``ABR_LOGIN_NAME_MAX_ATTEMPTS`` an hour) and its second-factor codes
  (``ABR_LOGIN_NAME_MAX_CODES`` an hour), which only somebody with the password can try.

On the server itself only the first applies, so an administrator can always sign in there.

An attempt is admitted before its password is hashed, and takes a place in each limit until its outcome is known, so
attempts sent at the same time do not pass a limit together. Few passwords are hashed at a time; a few more attempts
wait for a moment, and the rest are refused.
"""

from __future__ import annotations

import ipaddress
import logging
import math
import os
import threading
import time
from collections import Counter, OrderedDict
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field

from python.srv.core.server_defaults import env_int

from .api_errors import ApiError

LOGGER = logging.getLogger(__name__)

HOUR_SECONDS = 3600
MAX_WAITING = 8
MAX_WAIT_SECONDS = 1.0
# For each limit. The names and addresses whose last refused attempt is the oldest are forgotten first.
MAX_ENTRIES = 10_000
# No user name is longer, so what follows tells no two users apart.
KEY_NAME_LENGTH = 65

_CHANGED = threading.Condition()


def _parallel_hashes() -> int:
    return env_int("ABR_LOGIN_PARALLEL_CHECKS", minimum=0) or max(1, len(os.sched_getaffinity(0)) // 2)


class _Limit:
    """The refused attempts of one kind by key, no older than the window, and the attempts whose outcome is open."""

    def __init__(self, said: str, most: Callable[[], int], window: Callable[[], int]) -> None:
        self.said = said
        self._most = most
        self._window = window
        self._refused: OrderedDict[tuple[str, ...], list[float]] = OrderedDict()
        self._open: Counter[tuple[str, ...]] = Counter()

    def _recent(self, key: tuple[str, ...], now: float) -> list[float]:
        window = self._window()
        return [moment for moment in self._refused.get(key, ()) if now - moment < window]

    def seconds_refused(self, key: tuple[str, ...], now: float) -> float:
        """How long attempts are refused, until fewer than the limit fall within the window."""
        recent, most = self._recent(key, now), self._most()
        return recent[len(recent) - most] + self._window() - now if len(recent) >= most else 0

    def is_taken(self, key: tuple[str, ...], now: float) -> bool:
        return len(self._recent(key, now)) + self._open[key] >= self._most()

    def open(self, key: tuple[str, ...]) -> None:
        self._open[key] += 1

    def close(self, key: tuple[str, ...]) -> None:
        self._open[key] -= 1
        if self._open[key] <= 0:
            del self._open[key]

    def refuse(self, key: tuple[str, ...], now: float) -> None:
        self._refused[key] = [*self._recent(key, now), now]
        self._refused.move_to_end(key)
        # The order is that of the last refused attempt, so what has expired is in front.
        while len(self._refused) > MAX_ENTRIES or now - next(iter(self._refused.values()))[-1] >= self._window():
            self._refused.popitem(last=False)

    def forget(self, key: tuple[str, ...]) -> None:
        self._refused.pop(key, None)

    def clear(self) -> None:
        self._refused.clear()


def _an_hour() -> int:
    return HOUR_SECONDS


_NAME_AT_ADDRESS = _Limit(
    "for this user name from this address",
    lambda: env_int("ABR_LOGIN_MAX_ATTEMPTS"),
    lambda: env_int("ABR_LOGIN_LOCKOUT_SECONDS"),
)
_ADDRESS = _Limit("from this address", lambda: env_int("ABR_LOGIN_ADDRESS_MAX_ATTEMPTS"), _an_hour)
_NAME_PASSWORDS = _Limit("for this user name", lambda: env_int("ABR_LOGIN_NAME_MAX_ATTEMPTS"), _an_hour)
_NAME_CODES = _Limit("with wrong codes for this user name", lambda: env_int("ABR_LOGIN_NAME_MAX_CODES"), _an_hour)
_LIMITS = (_NAME_AT_ADDRESS, _ADDRESS, _NAME_PASSWORDS, _NAME_CODES)

_hashing = 0
_waiting = 0


@dataclass(slots=True)
class Attempt:
    """One attempt with a password, admitted and not finished."""

    name: str
    address: str
    keys: dict[_Limit, tuple[str, ...]]
    hashing: bool = True
    refused_by: list[_Limit] = field(default_factory=list)

    def password_checked(self, right: bool) -> None:
        """Let the next password be hashed. A wrong one counts."""
        if not right:
            self.refused_by = [_NAME_AT_ADDRESS, _ADDRESS, _NAME_PASSWORDS]
        with _CHANGED:
            self._stop_hashing()

    def code_refused(self) -> None:
        self.refused_by = [_NAME_AT_ADDRESS, _ADDRESS, _NAME_CODES]

    def accepted(self) -> None:
        """Forget the wrong attempts of this name from this address. Those of the address stay: an account of one's own
        must not clear them."""
        with _CHANGED:
            _NAME_AT_ADDRESS.forget(self.keys[_NAME_AT_ADDRESS])

    def _stop_hashing(self) -> None:
        global _hashing
        if self.hashing:
            self.hashing = False
            _hashing -= 1
            _CHANGED.notify_all()

    def _finish(self) -> None:
        with _CHANGED:
            self._stop_hashing()
            now = time.monotonic()
            for limit, key in self.keys.items():
                limit.close(key)
                if limit in self.refused_by:
                    limit.refuse(key, now)
                    if seconds := limit.seconds_refused(key, now):
                        LOGGER.warning(
                            "Too many failed attempts %s: %r from %s is refused for the next %d seconds.",
                            limit.said, self.name, self.address or "an unknown address", math.ceil(seconds),
                        )
            _CHANGED.notify_all()


def _client_of(address: str | None) -> tuple[str, bool]:
    """What a client is counted by, and whether it is this server: an IPv6 client by its /64 network, since it can use
    any address of it."""
    text = str(address or "").strip()
    try:
        ip = ipaddress.ip_address(text)
    except ValueError:
        return text, False
    ip = getattr(ip, "ipv4_mapped", None) or ip
    if ip.version == 6 and not ip.is_loopback:
        return str(ipaddress.ip_network((ip.packed, 64), strict=False)), False
    return str(ip), ip.is_loopback


def _refusal(message: str, seconds: float) -> ApiError:
    wait = max(1, math.ceil(seconds))
    return ApiError(429, "too_many_attempts", message, {"retry_after_seconds": wait}, {"Retry-After": str(wait)})


def _ensure_allowed(keys: dict[_Limit, tuple[str, ...]], now: float) -> None:
    seconds, limit = max(
        ((limit.seconds_refused(key, now), limit) for limit, key in keys.items()), key=lambda refused: refused[0]
    )
    if seconds > 0:
        minutes = math.ceil(seconds / 60)
        raise _refusal(
            f"Too many failed attempts {limit.said}. Try again in {minutes} minute{'' if minutes == 1 else 's'}.", seconds
        )


def _busy() -> ApiError:
    return _refusal("Too many sign-ins at the same time. Try again in a moment.", 1)


def _admit(name: str, address: str | None) -> Attempt:
    global _hashing, _waiting
    name_key = name.strip().lower()[:KEY_NAME_LENGTH]
    client, is_this_server = _client_of(address)
    keys: dict[_Limit, tuple[str, ...]] = {_NAME_AT_ADDRESS: (name_key, client)}
    if not is_this_server:
        keys.update({_ADDRESS: (client,), _NAME_PASSWORDS: (name_key,), _NAME_CODES: (name_key,)})

    deadline = time.monotonic() + MAX_WAIT_SECONDS
    waits = False
    with _CHANGED:
        try:
            while True:
                now = time.monotonic()
                _ensure_allowed(keys, now)
                if _hashing < _parallel_hashes() and not any(limit.is_taken(key, now) for limit, key in keys.items()):
                    break
                if not waits:
                    if _waiting >= MAX_WAITING:
                        raise _busy()
                    waits = True
                    _waiting += 1
                if now >= deadline:
                    raise _busy()
                _CHANGED.wait(deadline - now)
        finally:
            _waiting -= waits
        _hashing += 1
        for limit, key in keys.items():
            limit.open(key)
    return Attempt(name_key, client, keys)


@contextmanager
def attempt(name: str, address: str | None) -> Iterator[Attempt]:
    """Admit an attempt with a password for this name from this address, or refuse it with 429. What it says of the
    outcome is counted once it ends. An attempt refused for another reason, such as a disabled account, does not
    count."""
    admitted = _admit(name, address)
    try:
        yield admitted
    finally:
        admitted._finish()


def forget_all_for_testing() -> None:
    with _CHANGED:
        for limit in _LIMITS:
            limit.clear()
