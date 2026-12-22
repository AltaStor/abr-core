# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""The limits of sign-in: what a stranger, a colleague behind the same router and the administrator may still do."""

from __future__ import annotations

import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from fastapi.testclient import TestClient

from python.srv.backup_server import app
from python.srv.core.mongo_db_wrapper import USERS, persist_user
from python.srv.services import auth_service, sign_in_limits
from python.srv.services.api_errors import ApiError
from python.tests.cheap_passwords import set_up_module
from python.tests.srv.api.test_auth import AuthApiTestCase

MINUTE = 60
HOUR = 60 * MINUTE

OFFICE = "10.0.0.5"
HOME = "10.0.9.9"
THIS_SERVER = "127.0.0.1"

AUTHENTICATOR_SECRET = "JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP"


def setUpModule() -> None:
    set_up_module()


class LimitsCase(unittest.TestCase):
    """Signs in as alice, whose password is known, from any address and at any time."""

    def setUp(self) -> None:
        USERS.clear()
        sign_in_limits.forget_all_for_testing()
        self.addCleanup(USERS.clear)
        self.addCleanup(sign_in_limits.forget_all_for_testing)
        for name in ("alice", "bob"):
            persist_user({"id": name, "name": name, "role": "administrator", "passwd": auth_service.hash_password("right")})
        self.now = 1000.0

    def later(self, seconds: float) -> None:
        self.now += seconds

    def sign_in(self, name: str = "alice", password: str = "right", *, address: str = OFFICE, code: str | None = None) -> str:
        """What the server answers: "ok" or the code of the refusal."""
        with patch.object(sign_in_limits.time, "monotonic", lambda: self.now):
            try:
                auth_service.login(name, password, client_address=address, totp_code=code)
            except ApiError as refusal:
                self.refusal = refusal
                return refusal.code
        return "ok"

    def fail(self, times: int, name: str = "alice", *, address: str = OFFICE) -> list[str]:
        return [self.sign_in(name, "wrong", address=address) for _ in range(times)]

    def fail_from_many_addresses(self, times: int, name: str = "alice") -> set[str]:
        return {self.sign_in(name, "wrong", address=f"172.16.{index // 200}.{index % 200}") for index in range(times)}


class OneNameFromOneAddressTests(LimitsCase):
    def test_five_wrong_passwords_refuse_the_name_from_this_address_only(self) -> None:
        self.assertEqual(self.fail(5), ["invalid_credentials"] * 5)

        self.assertEqual(self.sign_in(), "too_many_attempts")
        self.assertEqual(self.sign_in(address=HOME), "ok")
        self.assertEqual(self.sign_in("bob"), "ok")

    def test_it_ends_after_five_minutes(self) -> None:
        self.fail(5)
        self.later(5 * MINUTE - 1)
        self.assertEqual(self.sign_in(), "too_many_attempts")
        self.later(1)
        self.assertEqual(self.sign_in(), "ok")

    def test_signing_in_clears_the_count_of_this_name_and_address(self) -> None:
        self.fail(4)
        self.assertEqual(self.sign_in(), "ok")
        self.assertEqual(self.fail(4), ["invalid_credentials"] * 4)

    def test_a_name_nobody_has_is_refused_the_same_way(self) -> None:
        self.assertEqual(self.fail(6, "nobody"), ["invalid_credentials"] * 5 + ["too_many_attempts"])

    def test_case_and_spaces_do_not_make_another_name(self) -> None:
        self.assertEqual([self.sign_in(name, "wrong") for name in ("alice", "ALICE", " alice", "Alice ", "aLice")][-1], "invalid_credentials")
        self.assertEqual(self.sign_in("ALICE"), "too_many_attempts")

    def test_the_answer_says_how_long(self) -> None:
        self.fail(5)
        self.later(MINUTE)
        self.sign_in()

        self.assertEqual(self.refusal.status_code, 429)
        self.assertEqual(self.refusal.headers, {"Retry-After": "240"})
        self.assertEqual(self.refusal.details, {"retry_after_seconds": 240})
        self.assertEqual(
            self.refusal.message, "Too many failed attempts for this user name from this address. Try again in 4 minutes."
        )

    def test_a_disabled_account_does_not_count(self) -> None:
        persist_user({**USERS["alice"], "enabled": False})
        self.assertEqual([self.sign_in() for _ in range(7)], ["account_disabled"] * 7)


class OneAddressTests(LimitsCase):
    def test_twenty_wrong_passwords_an_hour_refuse_the_address_for_every_name(self) -> None:
        for index in range(20):
            self.assertEqual(self.sign_in(f"guess-{index}", "wrong"), "invalid_credentials")

        self.assertEqual(self.sign_in("bob"), "too_many_attempts")
        self.assertEqual(self.sign_in("bob", address=HOME), "ok")
        self.later(HOUR)
        self.assertEqual(self.sign_in("bob"), "ok")

    def test_an_account_of_ones_own_does_not_clear_it(self) -> None:
        answers = []
        for index in range(20):
            answers.append(self.sign_in(f"guess-{index}", "wrong"))
            answers.append(self.sign_in("bob"))
        self.assertEqual(answers[-2:], ["invalid_credentials", "too_many_attempts"])

    def test_a_hundred_users_behind_one_router_can_sign_in(self) -> None:
        for index in range(100):
            persist_user({**USERS["alice"], "id": f"u{index}", "name": f"user{index}"})
        self.assertEqual({self.sign_in(f"user{index}") for index in range(100)}, {"ok"})

    def test_an_ipv6_client_is_counted_by_its_network(self) -> None:
        for index in range(20):
            self.sign_in(f"guess-{index}", "wrong", address=f"2001:db8:1:1::{index:x}")
        self.assertEqual(self.sign_in(address="2001:db8:1:1:ffff::1"), "too_many_attempts")
        self.assertEqual(self.sign_in(address="2001:db8:1:2::1"), "ok")

    def test_an_ipv4_client_is_the_same_over_an_ipv6_socket(self) -> None:
        self.fail(5)
        self.assertEqual(self.sign_in(address=f"::ffff:{OFFICE}"), "too_many_attempts")


class OneNameFromAllAddressesTests(LimitsCase):
    def test_a_hundred_wrong_passwords_an_hour_refuse_the_name(self) -> None:
        self.assertEqual(self.fail_from_many_addresses(100), {"invalid_credentials"})

        self.assertEqual(self.sign_in(address=HOME), "too_many_attempts")
        self.assertIn("for this user name. Try again in 60 minutes", self.refusal.message)
        self.assertEqual(self.sign_in("bob", address=HOME), "ok")
        self.later(HOUR)
        self.assertEqual(self.sign_in(address=HOME), "ok")

    def test_twenty_wrong_codes_an_hour_refuse_the_name(self) -> None:
        persist_user({**USERS["alice"], "totp_enabled": True, "totp_secret": AUTHENTICATOR_SECRET})
        answers = {self.sign_in(address=f"172.16.0.{index}", code="000000") for index in range(20)}
        self.assertEqual(answers, {"invalid_totp_code"})
        self.assertEqual(self.sign_in(address=HOME), "too_many_attempts")

    def test_wrong_passwords_do_not_count_as_wrong_codes(self) -> None:
        persist_user({**USERS["alice"], "totp_enabled": True, "totp_secret": AUTHENTICATOR_SECRET})
        self.fail_from_many_addresses(30)
        self.assertEqual(self.sign_in(address=HOME), "totp_required")


class OnTheServerItselfTests(LimitsCase):
    def test_an_administrator_can_sign_in_while_strangers_try(self) -> None:
        self.fail_from_many_addresses(100)
        self.assertEqual(self.sign_in(address=HOME), "too_many_attempts")
        for address in (THIS_SERVER, "::1", "::ffff:127.0.0.1"):
            with self.subTest(address=address):
                self.assertEqual(self.sign_in(address=address), "ok")

    def test_a_script_with_an_old_password_locks_out_nobody_else(self) -> None:
        for _ in range(30):
            self.fail(5, address=THIS_SERVER)
            self.later(5 * MINUTE)
        self.assertEqual(self.fail(6, address=THIS_SERVER)[-1], "too_many_attempts")

        self.assertEqual(self.sign_in("bob", address=THIS_SERVER), "ok")
        self.assertEqual(self.sign_in(address=HOME), "ok")


class ManyAtOnceTests(LimitsCase):
    """Attempts sent at the same time. Each password takes a moment to check, and the clock is the real one."""

    def setUp(self) -> None:
        super().setUp()
        self.checked = 0
        self.at_once = 0
        self.most_at_once = 0
        self.counting = threading.Lock()
        real = auth_service._derive

        def slow(*args):
            with self.counting:
                self.checked += 1
                self.at_once += 1
                self.most_at_once = max(self.most_at_once, self.at_once)
            time.sleep(self.seconds_each)
            with self.counting:
                self.at_once -= 1
            return real(*args)

        self.seconds_each = 0.02
        self.enterContext(patch.object(auth_service, "_derive", slow))
        self.enterContext(patch.dict("os.environ", {"ABR_LOGIN_PARALLEL_CHECKS": "2"}))

    def answers(self, count: int, password: str) -> list[str]:
        def one(_: int) -> str:
            try:
                auth_service.login("alice", password, client_address=OFFICE)
            except ApiError as refusal:
                return refusal.code
            return "ok"

        with ThreadPoolExecutor(count) as threads:
            return list(threads.map(one, range(count)))

    def test_forty_wrong_passwords_at_once_check_only_five(self) -> None:
        answers = self.answers(40, "wrong")
        self.assertEqual((answers.count("invalid_credentials"), answers.count("too_many_attempts")), (5, 35))
        self.assertEqual(self.checked, 5)

    def test_ten_right_passwords_at_once_all_sign_in(self) -> None:
        self.assertEqual(self.answers(10, "right"), ["ok"] * 10)
        self.assertEqual(self.most_at_once, 2)

    def test_more_than_can_wait_are_refused_at_once(self) -> None:
        self.seconds_each = 0.2
        answers = self.answers(30, "right")
        self.assertEqual((answers.count("ok"), answers.count("too_many_attempts")), (10, 20))

    def test_nobody_waits_longer_than_a_second(self) -> None:
        self.seconds_each = 0.5
        with patch.object(sign_in_limits, "MAX_WAIT_SECONDS", 0.1):
            self.assertEqual(sorted(self.answers(4, "right")), ["ok", "ok", "too_many_attempts", "too_many_attempts"])

    def test_an_attempt_that_breaks_gives_its_place_back(self) -> None:
        with patch.object(auth_service, "_find_user_by_name", side_effect=RuntimeError("broken")):
            for _ in range(10):
                with self.assertRaises(RuntimeError):
                    auth_service.login("alice", "right", client_address=OFFICE)
        self.assertEqual(self.answers(1, "right"), ["ok"])


class MemoryTests(LimitsCase):
    def kept(self) -> list[int]:
        return [len(limit._refused) for limit in sign_in_limits._LIMITS]

    def test_what_has_expired_is_forgotten(self) -> None:
        for index in range(30):
            self.sign_in(f"nobody-{index}", "wrong", address=f"172.16.0.{index}")
        self.assertEqual(self.kept(), [30, 30, 30, 0])
        self.later(HOUR)
        self.fail(1)
        self.assertEqual(self.kept(), [1, 1, 1, 0])

    def test_no_more_than_the_most_recent_are_kept(self) -> None:
        with patch.object(sign_in_limits, "MAX_ENTRIES", 10):
            for index in range(30):
                self.sign_in(f"nobody-{index}", "wrong", address=f"172.16.0.{index}")
        self.assertEqual(self.kept(), [10, 10, 10, 0])

    def test_a_very_long_name_is_not_kept_in_full(self) -> None:
        self.sign_in("n" * 100_000, "wrong")
        self.assertLess(max(len(part) for limit in sign_in_limits._LIMITS for key in limit._refused for part in key), 100)

    def test_a_finished_attempt_leaves_nothing_open(self) -> None:
        self.sign_in()
        self.fail(6)
        self.assertEqual([dict(limit._open) for limit in sign_in_limits._LIMITS], [{}, {}, {}, {}])


class OverTheApiTests(AuthApiTestCase):
    def test_the_address_of_the_request_counts_for_every_way_to_try_a_password(self) -> None:
        headers = self._auth_headers(self._login().json()["token"])
        office = TestClient(app, client=(OFFICE, 50000))
        wrong = {"current_password": "wrong", "new_password": "NewPassw0rd1"}
        office.post("/api/v1/auth/change-password", json=wrong, headers=headers)
        office.post("/api/v1/auth/totp/setup", json={"password": "wrong"}, headers=headers)
        for _ in range(3):
            office.post("/api/v1/auth/login", json={"name": "admin", "password": "wrong"})

        refused = office.post("/api/v1/auth/totp/setup", json={"password": "Sup3rSecretPW"}, headers=headers)
        self.assertEqual((refused.status_code, refused.json()["error"]["code"]), (429, "too_many_attempts"))
        self.assertEqual(refused.headers["Retry-After"], str(refused.json()["error"]["details"]["retry_after_seconds"]))
        self.assertEqual(self._login().status_code, 200)
