# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import os
import re
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from python.srv.api.docs import configure_docs
from python.srv.backup_server import allow_other_origins, app, configure_web_ui

CONSOLE = "http://localhost:5173"


class DocsPageTests(unittest.TestCase):
    """The page takes a session token from its user, so nothing on it may come from another server."""

    def setUp(self) -> None:
        self.client = TestClient(app, base_url="https://testserver")

    def test_the_page_loads_only_files_of_this_server(self) -> None:
        page = self.client.get("/docs")

        self.assertEqual(page.status_code, 200)
        addresses = re.findall(r'(?:src|href)="([^"]*)"', page.text)
        self.assertEqual(addresses, ["data:,", "/docs/swagger-ui.css", "/docs/swagger-ui-bundle.js", "/docs/start.js"])
        for address in addresses[1:]:
            self.assertEqual(self.client.get(address).status_code, 200, address)

    def test_the_browser_is_told_to_load_nothing_from_elsewhere(self) -> None:
        policy = self.client.get("/docs").headers["content-security-policy"]

        rules = dict(rule.strip().split(" ", 1) for rule in policy.split(";"))
        self.assertEqual(
            (rules["default-src"], rules["script-src"], rules["connect-src"]), ("'none'", "'self'", "'self'")
        )
        self.assertEqual((rules["frame-ancestors"], rules["base-uri"]), ("'none'", "'none'"))

    def test_the_description_is_not_sent_to_a_public_validator(self) -> None:
        self.assertIn("validatorUrl: null", self.client.get("/docs/start.js").text)

    def test_the_description_stays_open_and_is_shown_on_one_page_only(self) -> None:
        self.assertEqual(self.client.get("/openapi.json").status_code, 200)
        self.assertEqual(self.client.get("/redoc").status_code, 404)

    def test_the_page_is_there_beside_a_web_console(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            Path(folder, "index.html").write_text("the console")
            server = FastAPI(docs_url=None, redoc_url=None)
            configure_docs(server)
            configure_web_ui(server, Path(folder))
            browser = TestClient(server, headers={"Accept": "text/html"})

            self.assertIn("swagger-ui", browser.get("/docs").text)
            self.assertEqual(browser.get("/docs/start.js").status_code, 200)
            self.assertEqual(browser.get("/docs/missing.js").status_code, 404)
            self.assertEqual(browser.get("/jobs").text, "the console")

    def test_the_examples_name_no_address_of_a_real_network(self) -> None:
        text = self.client.get("/openapi.json").text

        self.assertEqual(re.findall(r"\b192\.168\.\d+\.\d+\b", text), [])


class OtherOriginsTests(unittest.TestCase):
    def _headers(self, server: FastAPI, origin: str) -> dict[str, str]:
        client = TestClient(server)
        asked = {
            "Origin": origin,
            "Access-Control-Request-Method": "GET",
            "Access-Control-Request-Headers": "authorization",
        }
        answers = client.options("/health", headers=asked), client.get("/health", headers={"Origin": origin})
        return {
            name: value
            for answer in answers
            for name, value in answer.headers.items()
            if name.startswith("access-control")
        }

    def _server(self, origins: str) -> FastAPI:
        server = FastAPI()
        server.get("/health")(lambda: {"status": "ok"})
        with patch.dict(os.environ, {"ABR_CORS_ORIGINS": origins}):
            allow_other_origins(server)
        return server

    def test_an_installed_server_allows_none(self) -> None:
        self.assertEqual(self._headers(app, CONSOLE), {})

    def test_a_development_server_allows_those_it_is_given(self) -> None:
        server = self._server(f" {CONSOLE} , http://localhost:3000,")

        for origin in (CONSOLE, "http://localhost:3000"):
            self.assertEqual(self._headers(server, origin)["access-control-allow-origin"], origin)
        self.assertNotIn("access-control-allow-origin", self._headers(server, "http://localhost:9999"))


if __name__ == "__main__":
    unittest.main()
