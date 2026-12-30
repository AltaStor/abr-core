# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""gzip for the answers that gain from it: the scripts and styles of the console and the JSON of the API.

The middleware of Starlette packs every type. This one leaves out what is compressed already, downloads, which a client
is to get as they are stored, and answers without a length, which are sent as they are made.
"""

from __future__ import annotations

import zlib

from starlette.concurrency import run_in_threadpool
from starlette.datastructures import Headers, MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

COMPRESSED_TYPES = frozenset(
    {
        "application/javascript",
        "application/json",
        "image/svg+xml",
        "text/css",
        "text/html",
        "text/javascript",
        "text/plain",
    }
)
MINIMUM_BYTES = 1024
# The console asks for the same lists again and again, so the time counts more than the last percent.
LEVEL = 4
# A larger piece would hold up the other requests while it is packed.
PACKED_IN_THREAD_BYTES = 64 * 1024
_GZIP_FORMAT = 16 + zlib.MAX_WBITS


def is_compressed(status: int, headers: Headers) -> bool:
    length = headers.get("content-length", "")
    return (
        status == 200
        and length.isdecimal()
        and int(length) >= MINIMUM_BYTES
        and headers.get("content-type", "").partition(";")[0].strip().lower() in COMPRESSED_TYPES
        and "content-encoding" not in headers
        and "content-disposition" not in headers
    )


class CompressionMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if (
            scope["type"] != "http"
            or scope["method"] == "HEAD"
            or "gzip" not in Headers(scope=scope).get("accept-encoding", "").lower()
        ):
            await self.app(scope, receive, send)
            return
        packer = None

        async def packed(message: Message) -> None:
            nonlocal packer
            if message["type"] == "http.response.start":
                headers = MutableHeaders(raw=list(message["headers"]))
                if is_compressed(message["status"], headers):
                    packer = zlib.compressobj(LEVEL, zlib.DEFLATED, _GZIP_FORMAT)
                    del headers["content-length"]
                    headers["content-encoding"] = "gzip"
                    headers.add_vary_header("Accept-Encoding")
                    if (etag := headers.get("etag", "")).startswith('"'):
                        headers["etag"] = f"W/{etag}"
                    message = {**message, "headers": headers.raw}
            elif message["type"] == "http.response.body" and packer is not None:
                body = message.get("body", b"")
                if len(body) > PACKED_IN_THREAD_BYTES:
                    body = await run_in_threadpool(packer.compress, body)
                else:
                    body = packer.compress(body)
                if not message.get("more_body", False):
                    body += packer.flush()
                message = {**message, "body": body}
            await send(message)

        await self.app(scope, receive, packed)
