# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""Tests of the MCP spike: the endpoint's protocol, what each role sees, the limits of the interface and the audit."""

from __future__ import annotations

import unittest
from unittest.mock import patch

import anyio
from fastapi.testclient import TestClient

from python.srv.backup_server import app
from python.srv.core.mongo_db_wrapper import SESSIONS, USERS
from python.srv.mcp import endpoint as mcp_endpoint
from python.srv.mcp.caller import Caller, call_api
from python.srv.mcp.catalog import LATER_PREFIXES, PRIMARY_ROUTES, build_operations
from python.srv.services import audit_service, auth_service, rbac
from python.tests.cheap_passwords import set_up_module

VERSION = "2026-07-28"
ENV = {"ABR_BOOTSTRAP_ADMIN_USER": "admin", "ABR_BOOTSTRAP_ADMIN_PASSWORD": "Sup3rSecretPW"}
if not any(getattr(route, "path", "") == "/mcp" for route in app.router.routes):
    mcp_endpoint.mount(app)


def setUpModule() -> None:
    set_up_module()


class McpSpikeTestCase(unittest.TestCase):
    def setUp(self) -> None:
        USERS.clear()
        SESSIONS.clear()
        auth_service.reset_login_lockout_state_for_testing()
        self.env = patch.dict("os.environ", ENV)
        self.env.start()
        self.client_cm = TestClient(app)
        self.client = self.client_cm.__enter__()
        self.admin = self.login("admin", "Sup3rSecretPW")
        for name, role in (("alice", rbac.AUDITOR), ("bob", rbac.BACKUP_OPERATOR)):
            made = self.client.post(
                "/api/v1/users",
                json={"name": name, "password": "Spike-pass-2026!", "role": role},
                headers=self.bearer(self.admin),
            )
            self.assertEqual(made.status_code, 200, made.text)
        self.auditor = self.login("alice", "Spike-pass-2026!")
        self.operator = self.login("bob", "Spike-pass-2026!")

    def tearDown(self) -> None:
        self.client_cm.__exit__(None, None, None)
        self.env.stop()
        USERS.clear()
        SESSIONS.clear()

    def login(self, name: str, password: str) -> str:
        answer = self.client.post("/api/v1/auth/login", json={"name": name, "password": password})
        self.assertEqual(answer.status_code, 200, answer.text)
        return answer.json()["token"]

    @staticmethod
    def bearer(token: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {token}"}

    def mcp(
        self,
        token: str,
        method: str,
        params: dict | None = None,
        *,
        flat: bool = False,
        headers: dict | None = None,
        version: str = VERSION,
    ):
        params = dict(params or {})
        params["_meta"] = {
            "io.modelcontextprotocol/protocolVersion": version,
            "io.modelcontextprotocol/clientInfo": {"name": "test-client", "version": "1"},
            "io.modelcontextprotocol/clientCapabilities": {},
        }
        send = {**self.bearer(token), "MCP-Protocol-Version": version, "Mcp-Method": method}
        if method == "tools/call":
            send["Mcp-Name"] = params["name"]
        send.update(headers or {})
        body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
        return self.client.post("/mcp" + ("?tools=all" if flat else ""), json=body, headers=send)

    def tool_names(self, token: str, flat: bool = False) -> list[str]:
        return [tool["name"] for tool in self.mcp(token, "tools/list", flat=flat).json()["result"]["tools"]]

    def tool(self, token: str, name: str, arguments: dict | None = None) -> dict:
        return self.mcp(token, "tools/call", {"name": name, "arguments": arguments or {}}).json()["result"]

    def test_a_request_without_a_token_is_refused(self) -> None:
        answer = self.client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        self.assertEqual(answer.status_code, 401)
        self.assertIn("Bearer", answer.headers["www-authenticate"])

    def test_the_stateless_revision_is_served_and_checked(self) -> None:
        found = self.mcp(self.admin, "server/discover").json()["result"]
        self.assertEqual(found["supportedVersions"], [VERSION])
        self.assertEqual(found["resultType"], "complete")
        mismatch = self.mcp(self.admin, "tools/list", headers={"Mcp-Method": "tools/call"})
        self.assertEqual((mismatch.status_code, mismatch.json()["error"]["code"]), (400, -32020))
        unknown = self.mcp(self.admin, "tools/list", version="2030-01-01")
        self.assertEqual(unknown.json()["error"]["data"], {"supported": [VERSION], "requested": "2030-01-01"})
        self.assertEqual(self.mcp(self.admin, "resources/list").status_code, 404)

    def test_a_client_of_the_handshake_revisions_is_served(self) -> None:
        params = {"protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": {"name": "old", "version": "1"}}
        answer = self.client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": params},
            headers=self.bearer(self.admin),
        )
        self.assertEqual(answer.json()["result"]["protocolVersion"], "2025-11-25")
        listed = self.client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            headers={**self.bearer(self.admin), "MCP-Protocol-Version": "2025-11-25"},
        )
        self.assertIn("get_status", [tool["name"] for tool in listed.json()["result"]["tools"]])
        note = self.client.post(
            "/mcp", json={"jsonrpc": "2.0", "method": "notifications/initialized"}, headers=self.bearer(self.admin)
        )
        self.assertEqual(note.status_code, 202)

    def test_each_role_sees_what_its_functions_allow(self) -> None:
        self.assertEqual(
            self.tool_names(self.admin),
            [
                "get_status",
                "list_jobs",
                "list_sessions",
                "get_session_log",
                "list_repositories",
                "discover",
                "execute_read",
            ],
        )
        self.assertTrue({"list_users", "search_audit"} <= set(self.tool_names(self.auditor, flat=True)))
        operator = self.tool_names(self.operator, flat=True)
        self.assertNotIn("list_users", operator)
        self.assertNotIn("discover", operator)
        found = self.tool(self.operator, "discover", {"query": "list users"})["structuredContent"]["results"]
        self.assertNotIn("list_users", [item["name"] for item in found])
        self.assertTrue(self.tool(self.operator, "execute_read", {"name": "list_users"})["isError"])

    def test_a_call_is_audited_under_the_mcp_interface(self) -> None:
        users = self.tool(self.auditor, "execute_read", {"name": "list_users"})
        self.assertFalse(users["isError"], users)
        record = next(
            item for item in audit_service.list_records(limit=50)["items"] if item["function_id"] == "user.view"
        )
        self.assertEqual(record["interface"], "mcp")
        self.assertEqual(
            record["details"]["mcp"],
            {"tool": "execute_read", "operation": "list_users", "client": "test-client", "client_version": "1"},
        )
        # A header cannot claim the interface: a plain API request stays an API request.
        self.client.get("/api/v1/users", headers={**self.bearer(self.admin), "X-Client-Type": "mcp"})
        latest = next(
            item for item in audit_service.list_records(limit=50)["items"] if item["function_id"] == "user.view"
        )
        self.assertEqual(latest["interface"], "api")

    def test_the_api_refuses_a_function_the_interface_does_not_serve(self) -> None:
        caller = Caller(token=self.admin, user="admin", role=rbac.ADMINISTRATOR)

        async def ask():
            return await call_api(app, caller, "GET", "/api/v1/users", tool="probe", functions=frozenset({"job.view"}))

        answer = anyio.run(ask)
        self.assertEqual((answer.status, answer.error["code"]), (403, "permission_denied"))
        self.assertIn("mcp interface", answer.error["message"])
        record = next(
            item for item in audit_service.list_records(limit=50)["items"] if item["function_id"] == "user.view"
        )
        self.assertEqual((record["interface"], record["result"]), ("mcp", "denied"))

    def test_the_server_can_leave_functions_out_of_mcp(self) -> None:
        with patch.dict("os.environ", {"ABR_MCP_EXCLUDED_FUNCTIONS": "user.view"}):
            self.assertNotIn("list_users", self.tool_names(self.admin, flat=True))
            self.assertTrue(self.tool(self.admin, "execute_read", {"name": "list_users"})["isError"])
        with patch.dict("os.environ", {"ABR_MCP_CATEGORIES": ""}):
            self.assertEqual(self.tool_names(self.admin), [])

    def test_every_read_route_is_a_tool_an_operation_or_kept_out(self) -> None:
        operations = build_operations(app.openapi())
        routes = {(operation.method, operation.path.removeprefix("/api/v1")) for operation in operations.values()}
        for path, methods in app.openapi()["paths"].items():
            for method, spec in methods.items():
                function = rbac.FUNCTIONS_BY_ID.get(spec.get("x-function-id") or "")
                if function is None or function.category != rbac.READ:
                    continue
                key = (method.upper(), path.removeprefix("/api/v1"))
                kept_out = key in PRIMARY_ROUTES or key[1].startswith(LATER_PREFIXES)
                self.assertTrue(kept_out or key in routes, f"{key} is neither an operation nor kept out")
        self.assertTrue(all(operation.tier == "read" for operation in operations.values()))


if __name__ == "__main__":
    unittest.main()
