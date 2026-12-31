# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import inspect
import json
from collections.abc import Callable, Sequence

from fastapi import APIRouter, Depends, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from starlette.requests import ClientDisconnect

from python.srv.services import audit_service, rbac
from python.srv.services.api_errors import api_error

from .auth_guard import authorize, require_session

# path, handler, methods, function ID
RouteSpec = tuple[str, Callable, list[str], str] | tuple[str, Callable, list[str], str, dict[int | str, dict]]

FUNCTION_ID_KEY = "x-function-id"


def function_id_of(route: APIRoute) -> str | None:
    return (route.openapi_extra or {}).get(FUNCTION_ID_KEY)


def client_address(request: Request) -> str | None:
    """The address the request came from. Behind a proxy named in FORWARDED_ALLOW_IPS it is the client's own."""
    return request.client.host if request.client else None


async def refuse_unreadable_text(request: Request) -> None:
    if request.method in ("GET", "HEAD"):
        return
    try:
        body = await request.body()
    except ClientDisconnect:
        return
    if audit_service.may_hold_surrogates(body) and await run_in_threadpool(_holds_surrogates, body):
        raise api_error(
            422,
            "invalid_text",
            "The request holds text that is not valid Unicode. Check the encoding of the terminal or the file it came from: it must be UTF-8.",
        )


def _holds_surrogates(body: bytes) -> bool:
    try:
        json.dumps(json.loads(body), ensure_ascii=False).encode("utf-8")
    except UnicodeEncodeError:
        return True
    except (ValueError, RecursionError):
        return False
    return False


def _error_status(error: BaseException | None) -> int:
    if isinstance(error, RequestValidationError):
        return 422
    return getattr(error, "status_code", 500)


class AuditedRoute(APIRoute):
    """A route that writes an audit record for each request it serves,
    allowed, denied or failed."""

    def get_route_handler(self) -> Callable:
        handler = super().get_route_handler()
        function_id = function_id_of(self)
        if function_id is None:
            return handler

        async def audited_handler(request: Request) -> Response:
            response: Response | None = None
            error: BaseException | None = None
            try:
                response = await handler(request)
                return response
            except Exception as exc:
                error = exc
                raise
            finally:
                try:
                    body = await request.body()
                except Exception:
                    body = b""
                await run_in_threadpool(
                    audit_service.record_request,
                    function_id=function_id,
                    context=getattr(request.state, "audit", None),
                    headers=request.headers,
                    client=client_address(request),
                    query=dict(request.query_params),
                    body=body,
                    status=response.status_code if response is not None else _error_status(error),
                    response_body=getattr(response, "body", None),
                    exc=error,
                    method=request.method,
                )

        return audited_handler


def build_router(prefix: str, tag: str, *, protected: bool = True) -> APIRouter:
    dependencies = [Depends(require_session)] if protected else []
    return APIRouter(prefix=f"/api/v1{prefix}", tags=[tag], dependencies=dependencies, route_class=AuditedRoute)


def register(
    router: APIRouter, routes: Sequence[RouteSpec], *, authorizer: Callable[[str], Callable] = authorize
) -> None:
    """Adds the routes, each authorized for its function before it runs: by the session token, or by what
    authorizer checks instead, such as a one-time link."""
    for path, handler, methods, function_id, *documented in routes:
        function = rbac.FUNCTIONS_BY_ID[function_id]
        dependencies = [] if function_id in rbac.PUBLIC_FUNCTIONS else [Depends(authorizer(function_id)), Depends(refuse_unreadable_text)]
        router.add_api_route(
            path,
            handler,
            methods=methods,
            response_model_exclude_unset=True,
            dependencies=dependencies,
            openapi_extra={FUNCTION_ID_KEY: function_id},
            description=_with_function_note(handler.__doc__, function),
            responses=documented[0] if documented else None,
        )


def _with_function_note(doc: str | None, function: rbac.Function) -> str:
    note = f"Function `{function.id}`: {function.name}."
    if function.id in rbac.PUBLIC_FUNCTIONS:
        note += " Needs no session."
    return f"{note}\n\n{inspect.cleandoc(doc)}" if doc else note
