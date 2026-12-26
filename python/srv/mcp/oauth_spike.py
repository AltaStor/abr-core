# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""A stand-in authorization server, only to watch what MCP clients do when they sign in with OAuth.

It has no sign-in page and no consent page: it approves every request as one configured user.
It must never ship. What it shows is the client's side: how a client finds the server, how it names itself,
where it wants to be sent back, and what it sends to the token endpoint.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import secrets
import time
from typing import Any
from urllib.parse import parse_qsl, urlencode

from fastapi import FastAPI, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse, RedirectResponse, Response

from python.srv.services import auth_service

CODES: dict[str, dict[str, Any]] = {}
REFRESH: dict[str, dict[str, Any]] = {}


def _issuer(request: Request) -> str:
    return f"https://{request.headers.get('host')}"


def resource_metadata_url(request: Request) -> str:
    return f"{_issuer(request)}/.well-known/oauth-protected-resource/mcp"


def _note(request: Request, what: str, **facts: Any) -> None:
    path = os.environ.get("ABR_MCP_TRACE_FILE")
    if not path:
        return
    line = {"at": time.strftime("%H:%M:%S"), "oauth": what, "user-agent": request.headers.get("user-agent"), **facts}
    with open(path, "a", encoding="utf-8") as out:
        out.write(json.dumps(line, default=str) + "\n")


def _new_tokens(grant: dict[str, Any]) -> dict[str, Any]:
    session = auth_service.login(
        os.environ["ABR_MCP_OAUTH_SPIKE_USER"], os.environ["ABR_MCP_OAUTH_SPIKE_PASSWORD"], client_type="cli"
    )
    refresh = "abr_ort_" + secrets.token_urlsafe(24)
    REFRESH[refresh] = grant
    token = session.get("token") or (session.get("session") or {}).get("token")
    return {
        "access_token": token,
        "token_type": "Bearer",
        "expires_in": 3600,
        "refresh_token": refresh,
        "scope": grant.get("scope") or "abr",
    }


def mount(app: FastAPI) -> None:
    dynamic_registration = os.environ.get("ABR_MCP_OAUTH_SPIKE_DCR") == "1"
    metadata_documents = os.environ.get("ABR_MCP_OAUTH_SPIKE_CIMD", "1") == "1"

    async def protected_resource(request: Request) -> Response:
        _note(request, "protected-resource metadata read", path=request.url.path)
        issuer = _issuer(request)
        return JSONResponse(
            {
                "resource": f"{issuer}/mcp",
                "authorization_servers": [issuer],
                "bearer_methods_supported": ["header"],
                "scopes_supported": ["abr"],
            }
        )

    async def server_metadata(request: Request) -> Response:
        _note(request, "authorization-server metadata read", path=request.url.path)
        issuer = _issuer(request)
        document = {
            "issuer": issuer,
            "authorization_endpoint": f"{issuer}/oauth/authorize",
            "token_endpoint": f"{issuer}/oauth/token",
            "response_types_supported": ["code"],
            "grant_types_supported": ["authorization_code", "refresh_token"],
            "code_challenge_methods_supported": ["S256"],
            "token_endpoint_auth_methods_supported": ["none"],
            "scopes_supported": ["abr"],
            "authorization_response_iss_parameter_supported": True,
        }
        if metadata_documents:
            document["client_id_metadata_document_supported"] = True
        if dynamic_registration:
            document["registration_endpoint"] = f"{issuer}/oauth/register"
        return JSONResponse(document)

    async def register(request: Request) -> Response:
        body = await request.json()
        _note(request, "dynamic registration", body=body)
        client_id = "abr_dcr_" + secrets.token_urlsafe(9)
        return JSONResponse({**body, "client_id": client_id, "client_id_issued_at": int(time.time())}, status_code=201)

    async def authorize(request: Request) -> Response:
        asked = dict(request.query_params)
        _note(request, "authorize", query=asked)
        if (
            asked.get("response_type") != "code"
            or asked.get("code_challenge_method") != "S256"
            or not asked.get("redirect_uri")
        ):
            return JSONResponse({"error": "invalid_request"}, status_code=400)
        code = "abr_oac_" + secrets.token_urlsafe(24)
        CODES[code] = {**asked, "made": time.time()}
        back = {"code": code, "iss": _issuer(request), **({"state": asked["state"]} if asked.get("state") else {})}
        return RedirectResponse(
            f"{asked['redirect_uri']}{'&' if '?' in asked['redirect_uri'] else '?'}{urlencode(back)}", status_code=302
        )

    async def token(request: Request) -> Response:
        # The body is form-encoded. It is parsed by hand: the form parser of the web framework needs one more package.
        form = dict(parse_qsl((await request.body()).decode()))
        shown = {
            name: (value if name not in ("code_verifier", "refresh_token", "code") else f"<{len(str(value))} chars>")
            for name, value in form.items()
        }
        _note(
            request,
            "token",
            form=shown,
            content_type=request.headers.get("content-type"),
            authorization=bool(request.headers.get("authorization")),
        )
        if form.get("grant_type") == "authorization_code":
            grant = CODES.pop(str(form.get("code")), None)
            digest = (
                base64.urlsafe_b64encode(hashlib.sha256(str(form.get("code_verifier") or "").encode()).digest())
                .rstrip(b"=")
                .decode()
            )
            if (
                grant is None
                or digest != grant.get("code_challenge")
                or form.get("redirect_uri") != grant.get("redirect_uri")
            ):
                return JSONResponse({"error": "invalid_grant"}, status_code=400)
        elif form.get("grant_type") == "refresh_token":
            grant = REFRESH.pop(str(form.get("refresh_token")), None)
            if grant is None:
                return JSONResponse({"error": "invalid_grant"}, status_code=400)
        else:
            return JSONResponse({"error": "unsupported_grant_type"}, status_code=400)
        return JSONResponse(await run_in_threadpool(_new_tokens, grant), headers={"Cache-Control": "no-store"})

    for path in ("/.well-known/oauth-protected-resource/mcp", "/.well-known/oauth-protected-resource"):
        app.add_api_route(path, protected_resource, methods=["GET"], include_in_schema=False)
    for path in ("/.well-known/oauth-authorization-server", "/.well-known/oauth-authorization-server/mcp"):
        app.add_api_route(path, server_metadata, methods=["GET"], include_in_schema=False)
    app.add_api_route("/oauth/authorize", authorize, methods=["GET"], include_in_schema=False)
    app.add_api_route("/oauth/token", token, methods=["POST"], include_in_schema=False)
    if dynamic_registration:
        app.add_api_route("/oauth/register", register, methods=["POST"], include_in_schema=False)
