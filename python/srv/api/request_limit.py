# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import asyncio
import logging
from urllib.parse import quote

from fastapi.concurrency import run_in_threadpool
from fastapi.security.utils import get_authorization_scheme_param
from starlette.datastructures import Headers
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from python.srv.core.server_defaults import env_int
from python.srv.services import auth_service, rbac
from python.srv.services.api_errors import ApiError, api_error

LOGGER = logging.getLogger(__name__)

SIGNED_OUT_BYTES = 64 * 1024
LATE_BODY_SECONDS = 30
SIGN_IN_PATH = "/api/v1/auth/login"
IMPORT_PATH = "/api/v1/system/catalog-restore"
REQUEST_SETTING = "ABR_MAX_REQUEST_BYTES"
IMPORT_SETTING = "ABR_MAX_IMPORT_BYTES"
IMPORT_FUNCTION = "system.import"


def common_limit() -> int:
    return env_int(REQUEST_SETTING, minimum=SIGNED_OUT_BYTES)


def request_limit(path: str) -> tuple[int, str | None]:
    if path == SIGN_IN_PATH:
        return SIGNED_OUT_BYTES, None
    limit = common_limit()
    if path != IMPORT_PATH:
        return limit, REQUEST_SETTING
    return max(limit, env_int(IMPORT_SETTING, minimum=SIGNED_OUT_BYTES)), IMPORT_SETTING


def _too_large(limit: int, condition: str = "") -> ApiError:
    size = f"{limit / 2**20:.4g} MiB" if limit >= 2**20 else f"{limit / 2**10:.4g} KiB"
    return api_error(
        413, "request_too_large", f"The request is larger than the {size} the server accepts{condition}.", limit_bytes=limit
    )


def _refusal_of_sender(headers: Headers, function_id: str | None) -> ApiError | None:
    scheme, token = get_authorization_scheme_param(headers.get("authorization"))
    if not token or scheme.lower() != "bearer":
        return _too_large(SIGNED_OUT_BYTES, " without a sign-in")
    session = auth_service.authenticate(token, background=True)
    if session is None:
        return api_error(401, "unauthorized", "Missing, invalid, or expired session token.")
    if function_id is not None:
        try:
            rbac.require(session, function_id)
        except ApiError as refusal:
            return refusal
    return None


class RequestLimitMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        await _LimitedRequest(self.app, scope, receive, send).run()


class _LimitedRequest:
    def __init__(self, app: ASGIApp, scope: Scope, receive: Receive, send: Send) -> None:
        self.app = app
        self.scope = scope
        self.receive = receive
        self.send = send
        self.headers = Headers(scope=scope)
        self.limit, self.setting = request_limit(scope["path"])
        self.received = 0
        self.body_ended = False
        self.allowed_bytes = SIGNED_OUT_BYTES
        self.answered = False
        self.refusal: ApiError | None = None

    async def run(self) -> None:
        declared = self.headers.get("content-length", "")
        await self._check(int(declared) if declared.isdecimal() else 0)
        if self.refusal is None:
            try:
                await self.app(self.scope, self._receive_within_limit, self._send_unless_refused)
            except Exception:
                if self.refusal is None or self.answered:
                    raise
        if self.refusal is not None and not self.answered:
            await self._refuse(self.refusal)

    async def _check(self, size: int) -> None:
        if size > self.limit:
            self.refusal = _too_large(self.limit, f"; the server setting {self.setting} changes this" if self.setting else "")
        elif size > self.allowed_bytes:
            common = min(common_limit(), self.limit)
            function_id = IMPORT_FUNCTION if size > common else None
            self.refusal = await run_in_threadpool(_refusal_of_sender, self.headers, function_id)
            self.allowed_bytes = common if function_id is None else self.limit

    async def _next_message(self) -> Message:
        message = await self.receive()
        self.body_ended = message["type"] != "http.request" or not message.get("more_body", False)
        return message

    async def _receive_within_limit(self) -> Message:
        if self.refusal is not None:
            return {"type": "http.disconnect"}
        message = await self._next_message()
        if message["type"] == "http.request":
            self.received += len(message.get("body", b""))
            await self._check(self.received)
            if self.refusal is not None:
                return {"type": "http.disconnect"}
        return message

    async def _send_unless_refused(self, message: Message) -> None:
        if self.refusal is not None and not self.answered:
            return
        self.answered = True
        await self.send(message)

    async def _refuse(self, refusal: ApiError) -> None:
        client = self.scope.get("client")
        LOGGER.warning(
            "Refused %s %s from %s: %s",
            self.scope["method"], quote(self.scope["path"]), client[0] if client else "an unknown address", refusal.message,
        )
        response = JSONResponse(refusal.to_payload(), status_code=refusal.status_code, headers={"Connection": "close"})
        await self.send({"type": "http.response.start", "status": response.status_code, "headers": response.raw_headers})
        await self.send({"type": "http.response.body", "body": response.body, "more_body": True})
        await self._discard_late_body()
        await self.send({"type": "http.response.body", "body": b"", "more_body": False})

    async def _discard_late_body(self) -> None:
        try:
            async with asyncio.timeout(LATE_BODY_SECONDS):
                while not self.body_ended:
                    await self._next_message()
        except TimeoutError:
            LOGGER.debug("The client was still sending %s s after its request was refused", LATE_BODY_SECONDS)
