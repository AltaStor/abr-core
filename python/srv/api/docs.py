# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""The page that shows the API description, /docs, with Swagger UI 5.36.0 served from this server.

Its files come unchanged from the npm package swagger-ui-dist, except index.html and start.js, which are ours."""

from __future__ import annotations

from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

PAGE_ROOT = Path(__file__).parent / "docs_page"
# The page takes a session token from its user, so the browser may run and load only what this server sends.
PAGE_POLICY = (
    "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
    "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
)


def configure_docs(app: FastAPI) -> None:
    @app.get("/docs", include_in_schema=False)
    async def docs_page() -> FileResponse:
        return FileResponse(PAGE_ROOT / "index.html", headers={"Content-Security-Policy": PAGE_POLICY})

    app.mount("/docs", StaticFiles(directory=PAGE_ROOT), name="docs")
