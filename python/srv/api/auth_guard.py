# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

from fastapi import Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from starlette.types import ASGIApp, Receive, Scope, Send

from python.srv.core.mongo_db_wrapper import USERS
from python.srv.services import auth_service, rbac
from python.srv.services.api_errors import api_error
from python.srv.services.audit_service import AuditContext, auth_session_ref, is_background_refresh, target_from_path

_bearer_scheme = HTTPBearer(auto_error=False, description="Session token from POST /api/v1/auth/login")


def require_session(
    request: Request, credentials: HTTPAuthorizationCredentials | None = Depends(_bearer_scheme)
) -> dict:
    token = credentials.credentials if credentials else None
    background = is_background_refresh(request.headers)
    session = auth_service.authenticate(token, background=background)
    if session is None:
        raise api_error(401, "unauthorized", "Missing, invalid, or expired session token.")
    if getattr(request.state, "held_session", None) is None and auth_service.hold_session(token, background=background):
        request.state.held_session = token

    request.state.user_id = session["user_id"]
    request.state.user_name = session["user_name"]
    request.state.session_token = session["token"]
    return session


class SessionUseMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        state = scope.setdefault("state", {})
        try:
            await self.app(scope, receive, send)
        finally:
            if state.get("held_session") is not None:
                auth_service.release_session(state["held_session"])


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
