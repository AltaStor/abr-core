# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import asyncio
import gzip
import unittest

from starlette.responses import JSONResponse, Response, StreamingResponse

from python.srv.api.compression import CompressionMiddleware
from python.srv.backup_server import app

BIG = {"items": [{"id": f"point-{n}", "state": "available"} for n in range(5000)]}


def _ask(answer, *, method: str = "GET", encodings: str = "gzip, br") -> tuple[int, dict[str, str], bytes]:
    """What goes over the wire: a test client would unpack it unseen."""
    sent = []

    async def send(message) -> None:
        sent.append(message)

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    scope = {
        "type": "http",
        "asgi": {"spec_version": "2.4"},
        "method": method,
        "path": "/",
        "headers": [(b"accept-encoding", encodings.encode())],
    }
    asyncio.run(CompressionMiddleware(answer)(scope, receive, send))
    headers = {name.decode(): value.decode() for name, value in sent[0]["headers"]}
    return sent[0]["status"], headers, b"".join(message.get("body", b"") for message in sent[1:])


class CompressionTests(unittest.TestCase):
    def _unchanged(self, answer, body: bytes, **request) -> None:
        _, headers, wire = _ask(answer, **request)
        self.assertNotIn("content-encoding", headers)
        self.assertEqual(wire, body)

    def test_a_long_json_answer_is_packed(self) -> None:
        plain = JSONResponse(BIG)
        status, headers, wire = _ask(plain)
        self.assertEqual((status, headers["content-encoding"], headers["vary"]), (200, "gzip", "Accept-Encoding"))
        self.assertNotIn("content-length", headers)
        self.assertEqual(gzip.decompress(wire), plain.body)
        self.assertLess(len(wire) * 5, len(plain.body))

    def test_an_answer_in_pieces_is_one_archive(self) -> None:
        async def pieces():
            for _ in range(10):
                yield b"abc " * 1000

        answer = StreamingResponse(pieces(), media_type="text/css", headers={"Content-Length": "40000", "ETag": '"1"'})
        _, headers, wire = _ask(answer)
        self.assertEqual(gzip.decompress(wire), b"abc " * 10000)
        self.assertEqual(headers["etag"], 'W/"1"')

    def test_a_client_that_does_not_ask_for_it_gets_the_answer_as_it_is(self) -> None:
        self._unchanged(JSONResponse(BIG), JSONResponse(BIG).body, encodings="identity")

    def test_what_would_not_gain_is_left_as_it_is(self) -> None:
        text = b"text " * 1000
        for what, answer, body in (
            ("short", JSONResponse({"status": "ok"}), b'{"status":"ok"}'),
            ("an archive", Response(text, media_type="application/zip"), text),
            ("packed already", Response(text, media_type="text/css", headers={"Content-Encoding": "br"}), text),
            ("a part", Response(text, status_code=206, media_type="text/plain"), text),
        ):
            with self.subTest(what):
                _, headers, wire = _ask(answer)
                self.assertNotEqual(headers.get("content-encoding"), "gzip")
                self.assertEqual(wire, body)

    def test_downloads_arrive_as_they_are_stored(self) -> None:
        text = b"line\n" * 1000
        attachment = {"Content-Disposition": 'attachment; filename="notes.txt"'}
        self._unchanged(Response(text, media_type="text/plain", headers=attachment), text)

        async def made_on_the_way():
            yield text

        self._unchanged(StreamingResponse(made_on_the_way(), media_type="text/plain"), text)

    def test_the_server_uses_it(self) -> None:
        self.assertIn(CompressionMiddleware, [middleware.cls for middleware in app.user_middleware])


if __name__ == "__main__":
    unittest.main()
