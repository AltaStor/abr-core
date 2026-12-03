# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from python.srv.core.mongo_db_wrapper import SYSTEM_STATE, TASKS
from python.srv.services import history_retention, rbac
from python.tests.srv.rbac.rbac_case import RbacApiCase

PATH = "/api/v1/system/history"


class HistorySettingsApiTests(RbacApiCase):
    def setUp(self) -> None:
        self.enterContext(patch.dict(SYSTEM_STATE, {}, clear=True))
        self.enterContext(patch.dict(TASKS, {}, clear=True))
        history_retention.take_sweep_request()
        self.addCleanup(history_retention.take_sweep_request)
        super().setUp()

    def put(self, role: str = rbac.ADMINISTRATOR, query: str = "", **body):
        return self.client.put(f"{PATH}{query}", json=body, headers=self.headers(role))

    def test_every_role_reads_the_defaults_with_nothing_stored(self) -> None:
        for role in self.tokens:
            response = self.client.get(PATH, headers=self.headers(role))
            self.assertEqual(response.status_code, 200, (role, response.text))
            body = response.json()
            self.assertTrue(body["is_default"])
            self.assertEqual(body["defaults"], history_retention.DEFAULTS)
            self.assertEqual({name: body[name] for name in history_retention.DEFAULTS}, history_retention.DEFAULTS)
            self.assertEqual(set(body["collections"]), {"sessions", "audit", "login_sessions"})

    def test_only_the_administrator_changes_the_limits(self) -> None:
        for role in self.tokens:
            if role == rbac.ADMINISTRATOR:
                continue
            response = self.put(role, session_days=30)
            self.assertEqual(response.status_code, 403, role)
            self.assertEqual(response.json()["error"]["code"], "permission_denied")
        self.assertNotIn("history", SYSTEM_STATE)

        response = self.put(session_days=30)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["session_days"], 30)
        self.assertFalse(response.json()["is_default"])
        self.assertFalse(response.json()["dry_run"])
        self.assertTrue(history_retention.sweep_requested())

    def test_a_value_out_of_range_is_refused_with_the_range(self) -> None:
        response = self.put(audit_days=10)

        self.assertEqual(response.status_code, 422)
        error = response.json()["error"]
        self.assertEqual(error["code"], "invalid_history_settings")
        self.assertIn("audit_days must be 0 or a whole number from 30 to 3,650", error["message"])
        self.assertEqual(error["details"]["fields"], {"audit_days": 10})
        self.assertNotIn("history", SYSTEM_STATE)

    def test_a_dry_run_counts_and_saves_nothing(self) -> None:
        old = (datetime.now(timezone.utc) - timedelta(days=40)).isoformat()
        for task_id in ("job-1", "job-2"):
            TASKS[task_id] = {"id": task_id, "task_type": "backup", "status": "completed", "job_id": "j", "resource_external_id": "v",
                              "created_at": old if task_id == "job-1" else datetime.now(timezone.utc).isoformat(), "result": {}}

        response = self.put(query="?dry_run=true", session_days=30)

        self.assertEqual(response.status_code, 200, response.text)
        self.assertTrue(response.json()["dry_run"])
        self.assertEqual(response.json()["to_remove"]["sessions"], 1)
        self.assertEqual(response.json()["session_days"], 30)
        self.assertNotIn("history", SYSTEM_STATE)
        self.assertFalse(history_retention.sweep_requested())
        self.assertEqual(self.client.get(PATH, headers=self.headers(rbac.ADMINISTRATOR)).json()["session_days"], 90)

    def test_the_audit_record_of_a_change_has_the_old_and_new_values(self) -> None:
        self.put(session_days=30)
        self.put(query="?dry_run=true", audit_count=20_000)
        self.put(rbac.AUDITOR, session_days=7)

        records = self.audit(function_id="system.history")
        self.assertEqual([record["result"] for record in records], ["allowed", "allowed", "denied"])
        change, dry_run = records[0]["details"], records[1]["details"]
        self.assertEqual(change["old"]["session_days"], 90)
        self.assertEqual(change["new"]["session_days"], 30)
        self.assertFalse(change["dry_run"])
        self.assertTrue(dry_run["dry_run"])
        self.assertEqual(dry_run["new"]["audit_count"], 20_000)

    def test_use_defaults_goes_back(self) -> None:
        self.put(session_days=30)
        response = self.put(use_defaults=True)

        self.assertEqual(response.status_code, 200, response.text)
        self.assertTrue(response.json()["is_default"])
        self.assertEqual(response.json()["session_days"], 90)
