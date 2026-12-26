# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

from fastapi import Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from python.srv.core.mongo_db_wrapper import USERS
from python.srv.services import auth_service, rbac
from python.srv.services.api_errors import api_error
from python.srv.services.audit_service import AuditContext, auth_session_ref, is_background_refresh, target_from_path

_bearer_scheme = HTTPBearer(auto_error=False, description="Session token from POST /api/v1/auth/login")

# The request scope key under which a call made inside the process, as by the MCP layer, names itself.
INNER_CALL_KEY = "abr.inner_call"


def require_session(
    request: Request, credentials: HTTPAuthorizationCredentials | None = Depends(_bearer_scheme)
) -> dict:
    token = credentials.credentials if credentials else None
    session = auth_service.authenticate(token, background=is_background_refresh(request.headers))
    if session is None:
        raise api_error(401, "unauthorized", "Missing, invalid, or expired session token.")

    request.state.user_id = session["user_id"]
    request.state.user_name = session["user_name"]
    request.state.session_token = session["token"]
    return session


def authorize(function_id: str) -> Callable[..., dict]:
    """The dependency that lets a request run ``function_id`` only when the
    signed-in user's role allows it, before the route's handler runs."""
    if function_id not in rbac.FUNCTIONS_BY_ID:
        raise ValueError(f"Unknown function ID {function_id!r}")

    def dependency(request: Request, session: dict = Depends(require_session)) -> dict:
        request.state.audit = AuditContext(
            function_id,
            user=session.get("user_name"),
            user_id=session.get("user_id"),
            role=session.get("role"),
            auth_session_id=auth_session_ref(session.get("token")),
            target=target_from_path(dict(request.path_params)),
        )
        rbac.require(session, function_id)
        # An interface that serves fewer functions than the role allows, as MCP does, names them in the scope.
        inner = request.scope.get(INNER_CALL_KEY) or {}
        if inner.get("functions") is not None and function_id not in inner["functions"]:
            raise api_error(
                403, "permission_denied", f"{function_id} is not served through the {inner.get('interface')} interface."
            )
        return session

    dependency.__name__ = f"authorize_{function_id.replace('.', '_')}"
    return dependency


def authorize_link(
    function_id: str, holder: Callable[[str], Mapping[str, Any] | None], *, param: str = "token"
) -> Callable[..., dict]:
    """The dependency for a one-time link, which a browser opens without the session token: the link's holder, as
    holder answers for the path parameter, must still be an enabled user whose role allows ``function_id``. A
    request that does send a session token is authorized by it as any other, and the route checks that the link is
    that user's. holder answers user_id and the audit target, or None for a link that is unknown, used or expired."""
    if function_id not in rbac.FUNCTIONS_BY_ID:
        raise ValueError(f"Unknown function ID {function_id!r}")

    def dependency(request: Request, credentials: HTTPAuthorizationCredentials | None = Depends(_bearer_scheme)) -> dict:
        link = None if credentials else holder(str(request.path_params.get(param) or ""))
        if credentials:
            session = require_session(request, credentials)
        elif link is None:
            raise api_error(404, "link_not_found", "The link is unknown, used already or expired: ask for a new one.")
        else:
            user = USERS.get(str(link.get("user_id") or "")) or {}
            session = {
                "user_id": user.get("id"),
                "user_name": user.get("name"),
                "role": user.get("role"),
                "enabled": user.get("enabled", True) if user else False,
                "token": None,
            }
            request.state.user_id = session["user_id"]
            request.state.user_name = session["user_name"]
        request.state.role = session.get("role")
        request.state.audit = AuditContext(
            function_id,
            user=session.get("user_name"),
            user_id=session.get("user_id"),
            role=session.get("role"),
            auth_session_id=auth_session_ref(session.get("token")),
            target=(link or {}).get("target") or target_from_path(dict(request.path_params)),
        )
        rbac.require(session, function_id)
        return session

    dependency.__name__ = f"authorize_{function_id.replace('.', '_')}"
    return dependency
