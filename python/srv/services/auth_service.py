# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import logging
import os
import re
import secrets
import threading
import unicodedata
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import uuid4

from pymongo.errors import PyMongoError

from python.srv.core.mongo_db_wrapper import (
    USERS,
    begin_session_use,
    catalog_records,
    delete_other_sessions_for_user,
    delete_session,
    delete_sessions_for_user,
    delete_user,
    end_session_use,
    get_session,
    login_session_expired,
    persist_session,
    persist_user,
    renew_session,
    replace_user_password,
)
from python.srv.core.server_defaults import env_int
from python.srv.core.utils import utc_now

from . import rbac, role_service, sign_in_limits, two_factor
from .api_errors import ApiError, api_error

LOGGER = logging.getLogger(__name__)

NAME_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._-]*$")
MAX_USER_NAME_LENGTH = 64
MAX_FULL_NAME_LENGTH = 255
ONE_LINE_REFUSES = frozenset({"Cc", "Cs", "Zl", "Zp"})
MIN_PASSWORD_LENGTH = 8
MAX_PASSWORD_LENGTH = 128
PASSWORD_SCHEME = "pbkdf2_sha256"
PASSWORD_ITERATIONS = 600_000
MAX_PASSWORD_ITERATIONS = 10_000_000
PASSWORD_SALT_BYTES = 16
ITERATIONS_PATTERN = re.compile(r"[0-9]{1,8}")
_TIMING_SALT = bytes(PASSWORD_SALT_BYTES)

_SESSION_RENEWAL_LOCK = threading.Lock()
_USER_CHANGE_LOCK = threading.Lock()
RENEW_AFTER = timedelta(seconds=30)
_SESSION_RENEWALS_IN_FLIGHT: dict[str, list[Callable[[], None]]] = {}


def session_ttl_seconds() -> int:
    return env_int("ABR_SESSION_TTL_SECONDS")


def web_session_ttl_seconds() -> int:
    return env_int("ABR_WEB_SESSION_TTL_SECONDS")


def web_session_ttl_min_seconds() -> int:
    return env_int("ABR_WEB_SESSION_MIN_SECONDS")


def web_session_ttl_max_seconds() -> int:
    return env_int("ABR_WEB_SESSION_MAX_SECONDS")


def web_session_lifetime_seconds() -> int:
    return env_int("ABR_WEB_SESSION_LIFETIME_SECONDS", minimum=0)


def _derive(raw_password: str, salt: bytes, iterations: int) -> bytes:
    return hashlib.pbkdf2_hmac("sha256", raw_password.encode("utf-8", "surrogatepass"), salt, iterations)


def hash_password(raw_password: str) -> str:
    salt = os.urandom(PASSWORD_SALT_BYTES)
    digest = _derive(raw_password, salt, PASSWORD_ITERATIONS)
    return "$".join(
        (PASSWORD_SCHEME, str(PASSWORD_ITERATIONS), base64.b64encode(salt).decode(), base64.b64encode(digest).decode())
    )


def _legacy_hash(name: str, raw_password: str) -> str:
    return hashlib.sha256(f"{name},{raw_password}".encode("utf-8", "surrogatepass")).hexdigest()


def _derived_parts(stored: str) -> tuple[int, bytes, bytes] | None:
    parts = stored.split("$")
    if len(parts) != 4 or parts[0] != PASSWORD_SCHEME or not ITERATIONS_PATTERN.fullmatch(parts[1]):
        return None
    iterations = int(parts[1])
    if not 1 <= iterations <= MAX_PASSWORD_ITERATIONS:
        return None
    try:
        return iterations, base64.b64decode(parts[2], validate=True), base64.b64decode(parts[3], validate=True)
    except (binascii.Error, ValueError):
        return None


def _spend_hash_time(raw_password: str) -> None:
    _derive(raw_password, _TIMING_SALT, PASSWORD_ITERATIONS)


def _verify_password(user: dict[str, Any], raw_password: str) -> bool:
    stored = str(user.get("passwd") or "")
    if stored.startswith(PASSWORD_SCHEME + "$"):
        parts = _derived_parts(stored)
        if parts is None:
            _spend_hash_time(raw_password)
            return False
        iterations, salt, digest = parts
        return hmac.compare_digest(_derive(raw_password, salt, iterations), digest)
    _spend_hash_time(raw_password)
    return hmac.compare_digest(_legacy_hash(_hash_name(user, str(user["name"])), raw_password).encode(), stored.encode())


def _needs_rehash(user: dict[str, Any]) -> bool:
    parts = _derived_parts(str(user.get("passwd") or ""))
    return parts is None or parts[0] != PASSWORD_ITERATIONS


def _hash_name(user: dict[str, Any], name: str) -> str:
    """The name a user's legacy password hash was made with. A rename without
    a new password keeps the old name for it in ``passwd_name``, since the hash
    can only be made again from the password itself."""
    return str(user.get("passwd_name") or name)


def _rehash_after_sign_in(user: dict[str, Any], raw_password: str) -> None:
    if not _needs_rehash(user):
        return
    try:
        replace_user_password(user["id"], str(user.get("passwd") or ""), hash_password(raw_password))
    except (ApiError, PyMongoError) as exc:
        LOGGER.warning("Could not store the new password hash of user %s; it is tried again at the next sign-in: %s",
                       user.get("name"), exc)


def _now_dt() -> datetime:
    return datetime.now(timezone.utc)


def _parse_dt(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def reset_login_lockout_state_for_testing() -> None:
    sign_in_limits.forget_all_for_testing()


def _public_user(user: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": user["id"],
        "name": user["name"],
        "fullName": user.get("fullName", ""),
        "role": user.get("role"),
        "enabled": rbac.is_enabled(user),
        "created_at": user.get("created_at"),
        "passwordPolicyExempt": bool(user.get("password_policy_exempt", False)),
        "totpEnabled": bool(user.get("totp_enabled", False)),
    }


def _find_user_by_name(name: str) -> dict[str, Any] | None:
    lowered = name.strip().lower()
    return next((user for user in catalog_records(USERS) if str(user.get("name") or "").lower() == lowered), None)


def list_users() -> list[dict[str, Any]]:
    return [
        _public_user(user)
        for user in sorted(catalog_records(USERS), key=lambda item: str(item.get("name") or "").lower())
    ]


def get_user(user_id: str) -> dict[str, Any]:
    return _public_user(_user_or_404(user_id))


def _user_or_404(user_id: str) -> dict[str, Any]:
    user = USERS.get(user_id)
    if user is None:
        raise api_error(404, "user_not_found", f"User not found: {user_id}")
    return user


def _role_or_422(value: Any) -> str:
    role = rbac.resolve_role(value)
    if role is None:
        known = ", ".join(role.id for role in rbac.ROLES) + ", or a custom role's ID or name"
        if value is None or value == "":
            raise api_error(422, "invalid_user", f"A role is required: one of {known}.")
        raise api_error(422, "invalid_role", f"Unknown role {value!r}: use one of {known}.", role=value)
    return role.id


def _refuse_losing_the_last_administrator(user: dict[str, Any], change: str) -> None:
    """At least one enabled Administrator must remain, or nobody could manage
    users and roles any more."""
    if not rbac.is_active_administrator(user):
        return
    others = [other for other in rbac.active_administrators(catalog_records(USERS)) if other["id"] != user["id"]]
    if not others:
        raise api_error(
            409,
            "last_administrator",
            f"Cannot {change} {user['name']}: it is the last active Administrator. "
            "Give another enabled user the Administrator role first.",
            user_id=user["id"],
        )


def _is_unicode(text: str) -> bool:
    return not any(unicodedata.category(character) == "Cs" for character in text)


def password_problem(name: str, password: Any) -> str | None:
    if not isinstance(password, str) or len(password) < MIN_PASSWORD_LENGTH:
        return f"Password must be at least {MIN_PASSWORD_LENGTH} characters."
    if len(password) > MAX_PASSWORD_LENGTH:
        return f"Password must be at most {MAX_PASSWORD_LENGTH} characters."
    if not password.strip():
        return "Password cannot be only spaces."
    if not _is_unicode(password):
        return "Password must be valid Unicode text."
    if password.strip().lower() == name.strip().lower():
        return "Password cannot be the user name."
    return None


def _user_name_or_422(value: Any) -> str:
    name = str(value or "").strip()
    if not NAME_PATTERN.fullmatch(name):
        raise api_error(
            422,
            "invalid_user",
            "User name must use Latin letters, numbers, spaces, dots, underscores, or hyphens, "
            "and cannot start with a separator.",
        )
    if len(name) > MAX_USER_NAME_LENGTH:
        raise api_error(422, "invalid_user", f"User name must be at most {MAX_USER_NAME_LENGTH} characters.")
    return name


def _full_name_or_422(value: Any) -> str:
    full_name = str(value or "").strip()
    if any(unicodedata.category(character) in ONE_LINE_REFUSES for character in full_name):
        raise api_error(422, "invalid_user", "Full name must be one line without control characters.")
    if len(full_name) > MAX_FULL_NAME_LENGTH:
        raise api_error(422, "invalid_user", f"Full name must be at most {MAX_FULL_NAME_LENGTH} characters.")
    return full_name


def _refuse_taken_name(name: str, *, user_id: str | None = None) -> None:
    existing = _find_user_by_name(name)
    if existing is not None and existing["id"] != user_id:
        raise api_error(409, "user_exists", f"A user named {name!r} already exists.")


def create_user(
    payload: dict[str, Any], *, enforce_password_policy: bool = True, acting_user_id: str | None = None
) -> dict[str, Any]:
    name = _user_name_or_422(payload.get("name"))
    full_name = _full_name_or_422(payload.get("fullName"))
    password = payload.get("password")

    problem = password_problem(name, password)
    if problem and enforce_password_policy:
        raise api_error(422, "invalid_user", problem)
    role = _role_or_422(payload.get("role"))
    role_service.ensure_can_manage_user(acting_user_id, function_id="user.create", new_role=role)
    _refuse_taken_name(name)

    now = utc_now()
    record = {
        "id": str(uuid4()),
        "name": name,
        "fullName": full_name,
        "role": role,
        "enabled": True,
        "passwd": hash_password(password),
        "created_at": now,
        "updated_at": now,
        # True only when the actual password fails the password policy (so a
        # bootstrap account using a strong password isn't nagged just because
        # enforcement was skipped for it). Surfaced to callers so CLI/UI can
        # prompt to fix it until there's a real change-password flow.
        "password_policy_exempt": problem is not None,
    }
    persist_user(record)
    return _public_user(record)


def update_user(
    user_id: str, payload: dict[str, Any], *, acting_user_id: str | None = None
) -> tuple[dict[str, Any], dict[str, Any]]:
    with _USER_CHANGE_LOCK:
        return _update_user(user_id, payload, acting_user_id=acting_user_id)


def _update_user(
    user_id: str, payload: dict[str, Any], *, acting_user_id: str | None = None
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Change a user's name, full name, role, enabled state or password, or
    reset their two-factor sign-in. Answers the user and what changed, as
    ``{field: {"from": old, "to": new}}`` (a new password only as its field,
    without values). Nobody changes their own role, nor a user whose role allows
    more than the caller's."""
    user = _user_or_404(user_id)
    new_role = _role_or_422(payload["role"]) if payload.get("role") is not None else None
    role_service.ensure_can_manage_user(
        acting_user_id,
        function_id="user.edit",
        target=user,
        new_role=new_role if new_role != user.get("role") else None,
    )
    updated = dict(user)
    if "name" in payload and payload["name"] is not None:
        updated["name"] = _user_name_or_422(payload["name"])
        _refuse_taken_name(updated["name"], user_id=user_id)
    password = payload.get("password")
    if password is not None:
        if user_id == acting_user_id:
            raise api_error(
                409,
                "own_password",
                "Change your own password with your current one: Change password in the console, "
                "or abr auth change-password.",
                user_id=user_id,
            )
        problem = password_problem(updated["name"], password)
        if problem:
            raise api_error(422, "invalid_user", problem)
        updated["passwd"] = hash_password(password)
        updated.pop("passwd_name", None)
        updated["password_policy_exempt"] = False
    elif updated["name"] != user["name"] and _derived_parts(str(user.get("passwd") or "")) is None:
        updated["passwd_name"] = _hash_name(user, user["name"])
    if "fullName" in payload and payload["fullName"] is not None:
        given = str(payload["fullName"]).strip()
        updated["fullName"] = given if given == user.get("fullName") else _full_name_or_422(given)
    if new_role is not None:
        updated["role"] = new_role
    if "enabled" in payload and payload["enabled"] is not None:
        if not isinstance(payload["enabled"], bool):
            raise api_error(422, "invalid_user", "enabled must be true or false.")
        updated["enabled"] = payload["enabled"]
    reset_totp = payload.get("totp_reset") is not None
    if reset_totp:
        if not isinstance(payload["totp_reset"], bool):
            raise api_error(422, "invalid_user", "totp_reset must be true or false.")
        # A stolen session must not be able to shed its own second factor.
        if user_id == acting_user_id:
            raise api_error(
                409,
                "own_totp",
                "Turn off your own two-factor sign-in with your password and a code, under Settings -> "
                "Security in the Web UI.",
                user_id=user_id,
            )
        reset_totp = payload["totp_reset"] and bool(user.get("totp_enabled"))
        if reset_totp:
            updated.update(two_factor.CLEARED)

    changes = {
        field: {"from": user.get(field), "to": updated.get(field)}
        for field in ("name", "fullName", "role", "enabled")
        if user.get(field) != updated.get(field)
    }
    if password is not None:
        changes["password"] = {"from": None, "to": None}
    if reset_totp:
        changes["totpEnabled"] = {"from": True, "to": False}
    if not changes:
        return _public_user(user), changes
    if not rbac.is_active_administrator(updated):
        _refuse_losing_the_last_administrator(user, "disable" if not rbac.is_enabled(updated) else "demote")

    updated["updated_at"] = utc_now()
    persist_user(updated)
    # A new password set by somebody else signs the user out everywhere: who
    # holds a session now no longer knows the password it was opened with. A
    # reset second factor does too: it usually follows a lost phone.
    if not rbac.is_enabled(updated) or password is not None or reset_totp:
        delete_sessions_for_user(user_id)
    return _public_user(updated), changes


def remove_user(user_id: str, *, acting_user_id: str | None = None) -> dict[str, Any]:
    with _USER_CHANGE_LOCK:
        return _remove_user(user_id, acting_user_id=acting_user_id)


def _remove_user(user_id: str, *, acting_user_id: str | None = None) -> dict[str, Any]:
    user = _user_or_404(user_id)
    role_service.ensure_can_manage_user(acting_user_id, function_id="user.delete", target=user)
    _refuse_losing_the_last_administrator(user, "delete")
    if len(USERS) <= 1:
        raise api_error(
            409,
            "last_user",
            "Cannot delete the last remaining user: this would lock everyone out of the API.",
        )
    delete_user(user_id)
    delete_sessions_for_user(user_id)
    return {"id": user_id, "deleted": True}


def change_password(
    user_id: str, current_password: str, new_password: str, *, keep_token: str, client_address: str | None = None
) -> dict[str, Any]:
    with _USER_CHANGE_LOCK:
        return _change_password(
            user_id, current_password, new_password, keep_token=keep_token, client_address=client_address
        )


def _change_password(
    user_id: str, current_password: str, new_password: str, *, keep_token: str, client_address: str | None
) -> dict[str, Any]:
    user = USERS.get(user_id)
    if user is None:
        raise api_error(404, "user_not_found", f"User not found: {user_id}")

    name = str(user["name"])

    # Under the limits of sign-in: whoever holds a stolen session must not be able to guess the password here.
    with sign_in_limits.attempt(name, client_address) as attempt:
        right = _verify_password(user, current_password)
        attempt.password_checked(right)
        if not right:
            raise api_error(401, "invalid_credentials", "Current password is incorrect.")
        attempt.accepted()

    problem = password_problem(name, new_password)
    if problem:
        raise api_error(422, "invalid_user", problem)
    if _verify_password(user, new_password):
        raise api_error(422, "invalid_user", "The new password must differ from the current one.")

    updated = dict(user)
    updated["passwd"] = hash_password(new_password)
    updated.pop("passwd_name", None)
    updated["password_policy_exempt"] = False
    updated["updated_at"] = utc_now()
    persist_user(updated)

    # Everywhere else gets logged out; the session making this call (which
    # just proved it knows the new/current password) stays valid.
    delete_other_sessions_for_user(user_id, keep_token)

    return _public_user(updated)


def _use_second_factor(
    user: dict[str, Any],
    totp_code: str | None,
    recovery_code: str | None,
    attempt: sign_in_limits.Attempt,
    *,
    status: int,
) -> dict[str, Any]:
    """Accept the user's second factor, a code from the authenticator app or
    an unused recovery code, through the shared validation in ``two_factor``,
    and use it up. A refused one counts against the limits of sign-in."""
    if totp_code and recovery_code:
        raise api_error(
            422, "invalid_argument", "Give a code from the authenticator app or a recovery code, not both."
        )
    try:
        if recovery_code:
            return two_factor.use_recovery_code(user["id"], recovery_code, status=status)
        return two_factor.use_totp_code(user["id"], totp_code, status=status)
    except ApiError as exc:
        if exc.code in two_factor.REFUSALS:
            attempt.code_refused()
        raise


def login(
    name: str,
    password: str,
    *,
    client_type: str = "web",
    duration_seconds: int | None = None,
    totp_code: str | None = None,
    recovery_code: str | None = None,
    client_address: str | None = None,
) -> dict[str, Any]:
    client = "web" if client_type == "web" else "cli"
    with sign_in_limits.attempt(name, client_address) as attempt:
        user, used_recovery_code = _user_signing_in(
            name, password, attempt, client, duration_seconds, totp_code, recovery_code
        )
        # Only now: a correct password alone must not clear the count, or whoever holds it could guess codes without limit.
        attempt.accepted()
    _rehash_after_sign_in(user, password)

    now = _now_dt()
    token = secrets.token_urlsafe(32)
    session = {
        "token": token,
        "user_id": user["id"],
        "expires_at": (now + timedelta(seconds=session_ttl_seconds())).isoformat(),
        "created_at": utc_now(),
        "client": client,
    }
    if client == "web":
        lifetime = web_session_lifetime_seconds()
        session["idle_timeout_seconds"] = duration_seconds if duration_seconds is not None else web_session_ttl_seconds()
        session["absolute_expires_at"] = (now + timedelta(seconds=lifetime)).isoformat() if lifetime else None
        session["expires_at"] = _renewed_expiry(session, now).isoformat()
    persist_session(session)
    return {
        "token": token,
        **_session_expiry(session),
        "user": _public_user(user),
        "permissions": rbac.allowed_functions(user["role"]),
        **({"recovery_codes_left": len(user.get("totp_recovery") or [])} if used_recovery_code else {}),
    }


def _user_signing_in(
    name: str,
    password: str,
    attempt: sign_in_limits.Attempt,
    client: str,
    duration_seconds: int | None,
    totp_code: str | None,
    recovery_code: str | None,
) -> tuple[dict[str, Any], bool]:
    """The user whose password and second factor these are, and whether a recovery code was used up."""
    user = _find_user_by_name(name)
    if user is None:
        _spend_hash_time(password)
    valid = user is not None and _verify_password(user, password)
    attempt.password_checked(valid)
    if user is None or not valid:
        raise api_error(401, "invalid_credentials", "Invalid username or password.")

    if not rbac.is_enabled(user):
        raise api_error(403, "account_disabled", "This account is disabled. Ask an Administrator to enable it.")
    if rbac.role_id_of(user) is None:
        raise api_error(
            403, "role_invalid", "This account has no valid role. Ask an Administrator to assign one.",
            role=user.get("role"),
        )

    if client == "web" and duration_seconds is not None:
        _ensure_web_session_duration(duration_seconds)

    # Last of the checks, so that nothing refused afterwards wastes the code.
    if not user.get("totp_enabled"):
        return user, False
    if not totp_code and not recovery_code:
        raise api_error(401, "totp_required", "Enter the code from your authenticator app.")
    return _use_second_factor(user, totp_code, recovery_code, attempt, status=401), bool(recovery_code)


def _reauthenticate(
    user: dict[str, Any],
    password: str,
    totp_code: str | None,
    recovery_code: str | None,
    client_address: str | None,
) -> dict[str, Any]:
    """What a change to a user's own second factor takes besides the session:
    the password and, while two-factor sign-in is on, a code or a recovery
    code. A stolen session alone must not be able to change or remove it.
    Refused with 422, because a 401 tells a client its session has ended."""
    with sign_in_limits.attempt(str(user["name"]), client_address) as attempt:
        right = _verify_password(user, password)
        attempt.password_checked(right)
        if not right:
            raise api_error(422, "invalid_password", "The password is incorrect.")
        if user.get("totp_enabled"):
            if not totp_code and not recovery_code:
                raise api_error(
                    422, "totp_required", "Enter a code from your authenticator app, or a recovery code."
                )
            user = _use_second_factor(user, totp_code, recovery_code, attempt, status=422)
        attempt.accepted()
    return user


def start_totp_setup(
    user_id: str,
    password: str,
    *,
    totp_code: str | None = None,
    recovery_code: str | None = None,
    client_address: str | None = None,
) -> dict[str, Any]:
    """Give the user a new secret to scan: enrollment, or re-enrollment while
    two-factor sign-in is on. Nothing changes at sign-in until ``enable_totp``
    has seen a code made from it; until then the current secret keeps working,
    and starting again replaces the new one."""
    user = _reauthenticate(_user_or_404(user_id), password, totp_code, recovery_code, client_address)
    secret = two_factor.new_secret()
    persist_user({**user, "totp_pending_secret": secret, "updated_at": utc_now()})
    return two_factor.provisioning(secret, str(user["name"]))


def enable_totp(user_id: str, code: str, *, keep_token: str) -> dict[str, Any]:
    """Make the secret from ``start_totp_setup`` the user's, once the
    authenticator app has shown it holds it; a previous secret stops working.
    Answers new recovery codes, which are never shown again and replace any
    earlier ones, and signs the user out everywhere else: those sessions never
    gave a code made from this secret."""
    user = _user_or_404(user_id)
    pending = user.get("totp_pending_secret")
    if not pending:
        raise api_error(409, "totp_setup_required", "Start the two-factor setup first.")
    step = two_factor.check_totp(pending, code, last_step=None, status=422)
    recovery_codes, digests = two_factor.new_recovery_codes(user_id)
    updated = {
        **user,
        "totp_enabled": True,
        "totp_secret": pending,
        "totp_pending_secret": None,
        "totp_last_step": step,
        "totp_recovery": digests,
        "updated_at": utc_now(),
    }
    persist_user(updated)
    delete_other_sessions_for_user(user_id, keep_token)
    return {"user": _public_user(updated), "recovery_codes": recovery_codes}


def disable_totp(
    user_id: str,
    password: str,
    *,
    totp_code: str | None = None,
    recovery_code: str | None = None,
    client_address: str | None = None,
) -> dict[str, Any]:
    """Turn the user's own two-factor sign-in off."""
    user = _user_or_404(user_id)
    if not user.get("totp_enabled"):
        raise api_error(409, "totp_not_enabled", "Two-factor sign-in is not on.")
    user = _reauthenticate(user, password, totp_code, recovery_code, client_address)
    updated = {**user, **two_factor.CLEARED, "updated_at": utc_now()}
    persist_user(updated)
    return _public_user(updated)


def regenerate_recovery_codes(
    user_id: str,
    password: str,
    *,
    totp_code: str | None = None,
    recovery_code: str | None = None,
    client_address: str | None = None,
) -> dict[str, Any]:
    """A new set of recovery codes for the user; every earlier one stops
    working."""
    user = _user_or_404(user_id)
    if not user.get("totp_enabled"):
        raise api_error(409, "totp_not_enabled", "Two-factor sign-in is not on.")
    user = _reauthenticate(user, password, totp_code, recovery_code, client_address)
    recovery_codes, digests = two_factor.new_recovery_codes(user_id)
    persist_user({**user, "totp_recovery": digests, "updated_at": utc_now()})
    return {"recovery_codes": recovery_codes}


def whoami(user_id: str, token: str | None = None) -> dict[str, Any]:
    user = _user_or_404(user_id)
    role = rbac.get_role(rbac.role_id_of(user))
    session = get_session(token) if token else None
    return {
        "user": _public_user(user),
        "role": rbac.role_to_dto(role, with_permissions=False) if role else None,
        "permissions": rbac.allowed_functions(role.id if role else None),
        **({"recovery_codes_left": len(user.get("totp_recovery") or [])} if user.get("totp_enabled") else {}),
        **(_session_expiry(session) if session else {}),
    }


def _ensure_web_session_duration(duration_seconds: Any) -> None:
    minimum, maximum = web_session_ttl_min_seconds(), web_session_ttl_max_seconds()
    if not isinstance(duration_seconds, int) or not (minimum <= duration_seconds <= maximum):
        raise api_error(
            422,
            "invalid_session_duration",
            f"Session duration must be between {minimum} and {maximum} seconds.",
        )


def _idle_timeout(session: dict[str, Any]) -> timedelta:
    """How long a session lasts after its last request."""
    if str(session.get("client") or "") != "web":
        return timedelta(seconds=session_ttl_seconds())
    idle = session.get("idle_timeout_seconds")
    return timedelta(seconds=idle if isinstance(idle, int) and idle > 0 else web_session_ttl_seconds())


def _renewed_expiry(session: dict[str, Any], now: datetime) -> datetime:
    expiry = now + _idle_timeout(session)
    absolute_expires_at = _parse_dt(session.get("absolute_expires_at"))
    return min(expiry, absolute_expires_at) if absolute_expires_at is not None else expiry


def _due_renewal(session: dict[str, Any], expires_at: datetime, now: datetime) -> datetime | None:
    """When a session in use ends from now on, or None when it was renewed a moment ago.

    A tenth of its time, and 30 seconds at most, may pass between two renewals, so that a client which asks every
    second does not cause a write every second. A session that is not used ends this much earlier at most.
    An end that comes sooner than the stored one, as at the limit of a web session, is taken at once."""
    renewed = _renewed_expiry(session, now)
    due = renewed < expires_at or renewed - expires_at >= min(_idle_timeout(session) / 10, RENEW_AFTER)
    return renewed if due else None


def _session_expiry(session: dict[str, Any]) -> dict[str, Any]:
    return {"expires_at": session.get("expires_at"), "absolute_expires_at": session.get("absolute_expires_at")}


def _live_session(token: str) -> dict[str, Any]:
    session = get_session(token)
    if session is None:
        raise api_error(401, "unauthorized", "Missing, invalid, or expired session token.")
    return session


def extend_session(token: str, duration_seconds: int) -> dict[str, Any]:
    session = _live_session(token)
    if str(session.get("client") or "") != "web":
        raise api_error(400, "session_not_extendable", "Only web sessions support an adjustable duration.")
    _ensure_web_session_duration(duration_seconds)
    updated = {**session, "idle_timeout_seconds": duration_seconds}
    updated["expires_at"] = _renewed_expiry(updated, _now_dt()).isoformat()
    renew_session(token, {"idle_timeout_seconds": duration_seconds, "expires_at": updated["expires_at"]})
    return _session_expiry(updated)


def touch_session(token: str) -> dict[str, Any]:
    session = _live_session(token)
    updated = {**session, "expires_at": _renewed_expiry(session, _now_dt()).isoformat()}
    _save_session_renewal(token, {"expires_at": updated["expires_at"]})
    return _session_expiry(updated)


def logout(token: str) -> None:
    delete_session(token)


def _session_write_best_effort(action: Callable[[], Any], description: str) -> None:
    try:
        action()
    except Exception as exc:
        LOGGER.warning("Could not persist %s to the catalog database: %s", description, exc)


def _save_session_renewal(token: str, fields: dict[str, Any]) -> None:
    """Renew a session whether or not the catalog can be written."""
    _session_write_best_effort(lambda: renew_session(token, fields, keep_unsaved=True), "a session renewal")


def _renew_session_in_background(token: str, fields: dict[str, Any], then: Callable[[], None] = lambda: None) -> None:
    with _SESSION_RENEWAL_LOCK:
        waiting = _SESSION_RENEWALS_IN_FLIGHT.get(token)
        if waiting is not None:
            waiting.append(then)
            return
        _SESSION_RENEWALS_IN_FLIGHT[token] = [then]

    def _finish() -> None:
        with _SESSION_RENEWAL_LOCK:
            waiting = _SESSION_RENEWALS_IN_FLIGHT.pop(token, [])
        for finished in waiting:
            finished()

    def _run() -> None:
        try:
            _save_session_renewal(token, fields)
        finally:
            _finish()

    try:
        threading.Thread(target=_run, name="session-renewal", daemon=True).start()
    except RuntimeError as exc:
        LOGGER.warning("Could not start a session renewal: %s", exc)
        _finish()


def _extended_by(session: dict[str, Any], *, background: bool) -> bool:
    return not (background and str(session.get("client") or "") == "web" and "idle_timeout_seconds" in session)


def hold_session(token: str, *, background: bool = False) -> bool:
    session = get_session(token)
    if session is None or not _extended_by(session, background=background):
        return False
    begin_session_use(token)
    return True


def release_session(token: str) -> None:
    session = get_session(token) or {}
    expires_at = _parse_dt(session.get("expires_at"))
    renewed = _due_renewal(session, expires_at, _now_dt()) if expires_at is not None else None
    if renewed is None:
        end_session_use(token)
        return
    _renew_session_in_background(token, {"expires_at": renewed.isoformat()}, lambda: end_session_use(token))


def authenticate(token: str | None, *, background: bool = False) -> dict[str, Any] | None:
    if not token:
        return None
    session = get_session(token)
    expired = session is not None and login_session_expired(session, _now_dt())
    if expired:
        session = get_session(token)
        expired = session is not None and login_session_expired(session, _now_dt())
    if session is None:
        return None

    expires_at = _parse_dt(session.get("expires_at"))
    if expires_at is None or expired:
        _session_write_best_effort(lambda: delete_session(token), "an expired session removal")
        return None

    user = USERS.get(session.get("user_id"))
    if user is None:
        _session_write_best_effort(lambda: delete_session(token), "an orphaned session removal")
        return None
    if not rbac.is_enabled(user):
        _session_write_best_effort(lambda: delete_session(token), "a disabled user's session removal")
        return None

    if _extended_by(session, background=background):
        renewed = _due_renewal(session, expires_at, _now_dt())
        if renewed is not None:
            _renew_session_in_background(token, {"expires_at": renewed.isoformat()})

    return {"token": token, "user_id": user["id"], "user_name": user["name"], "role": user.get("role")}


def bootstrap_admin_if_needed() -> None:
    if USERS:
        return
    password = os.getenv("ABR_BOOTSTRAP_ADMIN_PASSWORD")
    if not password:
        LOGGER.warning(
            "No users exist yet and ABR_BOOTSTRAP_ADMIN_PASSWORD is not set: the REST API has "
            "no way to authenticate until a user is created. Set ABR_BOOTSTRAP_ADMIN_PASSWORD "
            "(and optionally ABR_BOOTSTRAP_ADMIN_USER) and restart to auto-create the first admin user."
        )
        return
    name = os.environ["ABR_BOOTSTRAP_ADMIN_USER"]
    # The bootstrap password is exempt from the normal length policy: it only
    # exists to get the very first login working (e.g. local dev convenience
    # defaults), and the account it creates is flagged (password_policy_exempt)
    # so CLI/UI can nag about it -- see create_user().
    create_user(
        {"name": name, "password": password, "fullName": "Administrator", "role": rbac.ADMINISTRATOR},
        enforce_password_policy=False,
    )
    LOGGER.info("Bootstrapped initial admin user %r.", name)


def backfill_user_roles() -> int:
    """Give users from before roles existed the Administrator role, which is
    what they could do then. Answers how many changed."""
    changed = 0
    for user in catalog_records(USERS):
        updated = dict(user)
        if rbac.with_default_role(updated):
            persist_user(updated)
            changed += 1
    return changed


def ensure_import_keeps_an_administrator(snapshot: dict[str, Any], replaced: list[dict[str, Any]]) -> None:
    """Refuse a catalog import after which no enabled Administrator would be
    left: imported users replace current ones by ID and, when ``replaced``, by
    name."""
    after = {user["id"]: user for user in catalog_records(USERS)}
    for user in replaced:
        after.pop(str(user.get("id")), None)
    for user in (snapshot.get("users") or {}).values():
        if isinstance(user, dict) and user.get("id"):
            incoming = dict(user)
            rbac.with_default_role(incoming)
            after[str(incoming["id"])] = incoming
    if after and not rbac.active_administrators(after.values()):
        raise api_error(
            409,
            "last_administrator",
            "The import would leave no enabled Administrator, so nobody could manage users and roles. "
            "Nothing was imported.",
        )
