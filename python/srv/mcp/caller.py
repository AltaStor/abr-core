# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""Calls of the server's own API from inside the process, as the user who called the MCP endpoint.

A call runs the whole application: its middleware, the function check and the audit record of the route.
The interface name, the tool and the client go in the request scope, which no remote client can set.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote, urlencode

import anyio

from python.srv.api.auth_guard import INNER_CALL_KEY

INTERFACE = "mcp"


@dataclass(frozen=True)
class Caller:
    """Who called the MCP endpoint: the bearer token, the user it belongs to and what the client said of itself."""

    token: str
    user: str
    role: str | None
    address: str | None = None
    client_name: str | None = None
    client_version: str | None = None


@dataclass(frozen=True)
class Answer:
    status: int
    body: Any

    @property
    def ok(self) -> bool:
        return self.status < 400

    @property
    def error(self) -> dict[str, Any]:
        """The API's error as code and message, whatever shape the body has."""
        body = self.body if isinstance(self.body, dict) else {}
        inner = body.get("error") if isinstance(body.get("error"), dict) else body
        return {
            "code": str(inner.get("code") or f"http_{self.status}"),
            "message": str(inner.get("message") or inner.get("detail") or f"The API answered {self.status}."),
            **({"issues": inner["issues"]} if inner.get("issues") else {}),
        }


def api_path(template: str, values: dict[str, Any]) -> str:
    """The path of a route with its parameters filled in, each one quoted."""
    path = template
    for name, value in values.items():
        path = path.replace("{" + name + "}", quote(str(value), safe=""))
    return path


async def call_api(
    app: Any,
    caller: Caller,
    method: str,
    path: str,
    *,
    query: dict[str, Any] | None = None,
    body: Any = None,
    tool: str,
    operation: str | None = None,
    functions: frozenset[str] | None = None,
) -> Answer:
    """One request to the application, answered in-process.
    functions are those the interface serves for the caller: the route refuses a function beyond them."""
    payload = b"" if body is None else json.dumps(body).encode()
    headers = [
        (b"host", b"mcp.internal"),
        (b"accept", b"application/json"),
        (b"authorization", f"Bearer {caller.token}".encode()),
    ]
    if body is not None:
        headers += [(b"content-type", b"application/json"), (b"content-length", str(len(payload)).encode())]
    pairs = [(name, value) for name, value in (query or {}).items() if value is not None]
    details = {
        "tool": tool,
        "operation": operation,
        "client": caller.client_name,
        "client_version": caller.client_version,
    }
    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": method.upper(),
        "scheme": "https",
        "path": path,
        "raw_path": path.encode(),
        "root_path": "",
        "query_string": urlencode(pairs, doseq=True).encode(),
        "headers": headers,
        "client": (caller.address or "127.0.0.1", 0),
        "server": ("mcp.internal", 443),
        INNER_CALL_KEY: {
            "interface": INTERFACE,
            "details": {"mcp": {name: value for name, value in details.items() if value}},
            "functions": functions,
        },
    }
    started: dict[str, Any] = {}
    chunks: list[bytes] = []
    finished = anyio.Event()
    request_sent = False

    async def receive() -> dict[str, Any]:
        nonlocal request_sent
        if not request_sent:
            request_sent = True
            return {"type": "http.request", "body": payload, "more_body": False}
        # The application listens for a disconnect while it answers: there is none before the answer is whole.
        await finished.wait()
        return {"type": "http.disconnect"}

    async def send(message: dict[str, Any]) -> None:
        if message["type"] == "http.response.start":
            started.update(message)
        elif message["type"] == "http.response.body":
            chunks.append(message.get("body", b""))
            if not message.get("more_body"):
                finished.set()

    try:
        await app(scope, receive, send)
    except Exception:
        # The application answers an unexpected error with 500 and raises it again for the server's log.
        if not started:
            return Answer(500, {"error": {"code": "internal_error", "message": "The server hit an unexpected error."}})
    raw = b"".join(chunks)
    content_type = next((value.decode() for name, value in started.get("headers", []) if name == b"content-type"), "")
    if "json" in content_type and raw:
        return Answer(int(started.get("status", 500)), json.loads(raw))
    return Answer(int(started.get("status", 500)), raw.decode("utf-8", "replace") if raw else None)
