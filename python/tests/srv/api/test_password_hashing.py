# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import base64
import hashlib
import unittest
from unittest.mock import patch

from python.srv.core import mongo_db_wrapper
from python.srv.core.mongo_db_wrapper import USERS, persist_user
from python.srv.db.db_manager import Database
from python.srv.services import auth_service
from python.srv.services.api_errors import api_error

from .test_auth import AuthApiTestCase
from .test_two_factor import ADMIN_PASSWORD, _TwoFactorCase


def legacy(name: str, password: str) -> str:
    return hashlib.sha256(f"{name},{password}".encode()).hexdigest()


def stored(user_name: str) -> dict:
    return next(user for user in USERS.values() if user["name"] == user_name)


class StoredHashTests(unittest.TestCase):
    def test_a_password_is_stored_as_salted_pbkdf2_with_600000_iterations(self) -> None:
        scheme, iterations, salt, digest = auth_service.hash_password("secret pass").split("$")

        self.assertEqual((scheme, iterations), ("pbkdf2_sha256", "600000"))
        self.assertEqual(len(base64.b64decode(salt)), 16)
        self.assertEqual(
            base64.b64decode(digest),
            hashlib.pbkdf2_hmac("sha256", b"secret pass", base64.b64decode(salt), 600_000),
        )

    def test_the_same_password_never_gives_the_same_value(self) -> None:
        values = {auth_service.hash_password("secret pass") for _ in range(5)}

        self.assertEqual(len(values), 5)
        self.assertEqual(len({value.split("$")[2] for value in values}), 5)

    def test_the_value_holds_neither_the_password_nor_the_plain_sha256(self) -> None:
        value = auth_service.hash_password("secret pass")

        self.assertNotIn("secret pass", value)
        self.assertNotIn(legacy("alice", "secret pass"), value)

    def test_a_password_checks_against_its_value_and_others_do_not(self) -> None:
        user = {"id": "u", "name": "Глеб", "passwd": auth_service.hash_password("парольок-1")}

        self.assertTrue(auth_service._verify_password(user, "парольок-1"))
        for other in ("парольок-2", "ПАРОЛЬОК-1", "", "парольок-1 "):
            with self.subTest(other=other):
                self.assertFalse(auth_service._verify_password(user, other))

    def test_a_legacy_value_still_checks_with_the_name_it_was_made_with(self) -> None:
        plain = {"id": "u", "name": "alice", "passwd": legacy("alice", "secret pass")}
        renamed = {"id": "u", "name": "alicia", "passwd": legacy("alice", "secret pass"), "passwd_name": "alice"}

        self.assertTrue(auth_service._verify_password(plain, "secret pass"))
        self.assertFalse(auth_service._verify_password(plain, "secret pasS"))
        self.assertTrue(auth_service._verify_password(renamed, "secret pass"))

    def test_a_damaged_value_refuses_every_password_without_an_error(self) -> None:
        good = auth_service.hash_password("secret pass").split("$")
        damaged = (
            "",
            "pbkdf2_sha256$600000$",
            "$".join(good[:3]),
            "$".join([*good, "extra"]),
            "$".join([good[0], "0", *good[2:]]),
            "$".join([good[0], "-5", *good[2:]]),
            "$".join([good[0], "99999999999", *good[2:]]),
            "$".join([good[0], "many", *good[2:]]),
            "$".join([*good[:2], "not base64!", good[3]]),
            "$".join([*good[:3], "%%%"]),
            "md5$1$abc$def",
            "$".join([good[0], "²", *good[2:]]),
            "$".join([good[0], "６００", *good[2:]]),
            "ölegacy-value-with-non-ascii",
            "é" * 64,
        )
        for value in damaged:
            with self.subTest(value=value[:40]):
                self.assertFalse(auth_service._verify_password({"id": "u", "name": "alice", "passwd": value}, "secret pass"))

    def test_only_a_value_of_the_current_scheme_and_work_factor_is_kept(self) -> None:
        cheaper = auth_service.hash_password("secret pass").split("$")
        cheaper[1] = "1000"

        self.assertFalse(auth_service._needs_rehash({"passwd": auth_service.hash_password("secret pass")}))
        for value in (legacy("alice", "secret pass"), "$".join(cheaper), "", "garbage"):
            with self.subTest(value=value[:20]):
                self.assertTrue(auth_service._needs_rehash({"passwd": value}))

    def test_a_cheaper_stored_value_still_checks(self) -> None:
        salt = b"0123456789abcdef"
        digest = hashlib.pbkdf2_hmac("sha256", b"secret pass", salt, 1000)
        value = f"pbkdf2_sha256$1000${base64.b64encode(salt).decode()}${base64.b64encode(digest).decode()}"

        self.assertTrue(auth_service._verify_password({"id": "u", "name": "a", "passwd": value}, "secret pass"))


class SpentTimeTests(unittest.TestCase):
    def setUp(self) -> None:
        USERS.clear()
        auth_service.reset_login_lockout_state_for_testing()
        self.addCleanup(USERS.clear)
        self.addCleanup(auth_service.reset_login_lockout_state_for_testing)
        self.derived = []
        real = auth_service._derive
        self.enterContext(
            patch.object(
                auth_service, "_derive", side_effect=lambda *args: self.derived.append(args[2]) or real(*args)
            )
        )

    def test_an_unknown_name_costs_what_a_wrong_password_costs(self) -> None:
        persist_user({"id": "u1", "name": "alice", "role": "administrator", "passwd": auth_service.hash_password("pw-1")})
        persist_user({"id": "u2", "name": "bob", "role": "administrator", "passwd": legacy("bob", "pw-2")})
        self.derived.clear()

        for name in ("nobody", "alice", "bob"):
            with self.subTest(name=name), self.assertRaises(auth_service.ApiError):
                auth_service.login(name, "wrong-password")

        self.assertEqual(self.derived, [600_000, 600_000, 600_000])


class SignInMigrationTests(AuthApiTestCase):
    def _legacy_user(self, name: str = "olga", password: str = "OlgaPassw0rd", **extra) -> None:
        persist_user({
            "id": f"id-{name}",
            "name": name,
            "fullName": "",
            "role": "auditor",
            "enabled": True,
            "passwd": legacy(extra.pop("hash_name", name), password),
            **extra,
        })

    def test_a_legacy_user_signs_in_and_the_value_is_replaced(self) -> None:
        self._legacy_user()
        before = dict(stored("olga"))

        self.assertEqual(self._login("olga", "OlgaPassw0rd").status_code, 200)

        after = stored("olga")
        self.assertTrue(after["passwd"].startswith("pbkdf2_sha256$600000$"))
        self.assertEqual({key: value for key, value in after.items() if key != "passwd"},
                         {key: value for key, value in before.items() if key != "passwd"})
        self.assertEqual(self._login("olga", "OlgaPassw0rd").status_code, 200)
        self.assertEqual(self._login("olga", "OlgaPassw0rD").status_code, 401)

    def test_a_refused_sign_in_leaves_the_legacy_value(self) -> None:
        self._legacy_user()

        self.assertEqual(self._login("olga", "wrong-password").status_code, 401)

        self.assertEqual(stored("olga")["passwd"], legacy("olga", "OlgaPassw0rd"))

    def test_a_disabled_legacy_user_is_refused_and_keeps_the_value(self) -> None:
        self._legacy_user(enabled=False)

        self.assertEqual(self._login("olga", "OlgaPassw0rd").status_code, 403)

        self.assertEqual(stored("olga")["passwd"], legacy("olga", "OlgaPassw0rd"))

    def test_a_legacy_user_renamed_without_a_new_password_signs_in_and_loses_the_old_name(self) -> None:
        self._legacy_user("olga.k", hash_name="olga", passwd_name="olga")

        self.assertEqual(self._login("olga.k", "OlgaPassw0rd").status_code, 200)

        self.assertNotIn("passwd_name", stored("olga.k"))
        self.assertTrue(stored("olga.k")["passwd"].startswith("pbkdf2_sha256$"))
        self.assertEqual(self._login("olga.k", "OlgaPassw0rd").status_code, 200)

    def test_a_legacy_user_signs_in_whatever_the_case_of_the_name_typed(self) -> None:
        self._legacy_user("Olga")

        self.assertEqual(self._login("olga", "OlgaPassw0rd").status_code, 200)

    def test_a_user_with_the_current_value_keeps_it(self) -> None:
        value = stored("admin")["passwd"]

        self.assertEqual(self._login().status_code, 200)

        self.assertEqual(stored("admin")["passwd"], value)

    def test_a_catalog_that_cannot_be_written_does_not_stop_the_sign_in(self) -> None:
        self._legacy_user()

        refusal = api_error(503, "catalog_unavailable", "The catalog database is unavailable.")
        with patch.object(auth_service, "replace_user_password", side_effect=refusal), \
                self.assertLogs(auth_service.LOGGER, "WARNING") as logs:
            self.assertEqual(self._login("olga", "OlgaPassw0rd").status_code, 200)

        self.assertIn("Could not store the new password hash of user olga", "\n".join(logs.output))
        self.assertNotIn("OlgaPassw0rd", "\n".join(logs.output))
        self.assertEqual(stored("olga")["passwd"], legacy("olga", "OlgaPassw0rd"))
        self.assertEqual(self._login("olga", "OlgaPassw0rd").status_code, 200)
        self.assertTrue(stored("olga")["passwd"].startswith("pbkdf2_sha256$"))

    def test_a_password_changed_meanwhile_is_not_overwritten(self) -> None:
        self._legacy_user()
        seen = dict(stored("olga"))
        persist_user({**seen, "passwd": auth_service.hash_password("NewOlgaPass1")})

        auth_service._rehash_after_sign_in(seen, "OlgaPassw0rd")

        self.assertTrue(auth_service._verify_password(stored("olga"), "NewOlgaPass1"))
        self.assertFalse(auth_service._verify_password(stored("olga"), "OlgaPassw0rd"))

    def test_an_edit_made_meanwhile_is_kept(self) -> None:
        self._legacy_user()
        seen = dict(stored("olga"))
        persist_user({**seen, "fullName": "Olga K", "role": "operator"})

        auth_service._rehash_after_sign_in(seen, "OlgaPassw0rd")

        self.assertEqual((stored("olga")["fullName"], stored("olga")["role"]), ("Olga K", "operator"))
        self.assertTrue(stored("olga")["passwd"].startswith("pbkdf2_sha256$"))

    def test_a_rename_of_a_user_with_the_current_value_needs_no_old_name(self) -> None:
        admin = self._auth_headers(self._login().json()["token"])
        created = self.client.post(
            "/api/v1/users", json={"name": "petro", "password": "PetroPassw0rd", "role": "auditor"}, headers=admin
        ).json()

        renamed = self.client.patch(f"/api/v1/users/{created['id']}", json={"name": "petro.k"}, headers=admin)

        self.assertEqual(renamed.status_code, 200, renamed.text)
        self.assertNotIn("passwd_name", stored("petro.k"))
        self.assertEqual(self._login("petro.k", "PetroPassw0rd").status_code, 200)
        self.assertEqual(self._login("petro", "PetroPassw0rd").status_code, 401)

    def test_a_rename_of_a_legacy_user_still_keeps_the_old_name(self) -> None:
        self._legacy_user()
        admin = self._auth_headers(self._login().json()["token"])

        self.client.patch("/api/v1/users/id-olga", json={"name": "olga.k"}, headers=admin)

        self.assertEqual(stored("olga.k").get("passwd_name"), "olga")
        self.assertEqual(self._login("olga.k", "OlgaPassw0rd").status_code, 200)

    def test_change_password_of_a_legacy_user_checks_the_old_value_and_stores_the_new_scheme(self) -> None:
        self._legacy_user()
        persist_user({**stored("olga"), "role": "administrator"})
        token = self.client.post("/api/v1/auth/login", json={"name": "olga", "password": "OlgaPassw0rd"}).json()["token"]
        persist_user({**stored("olga"), "passwd": legacy("olga", "OlgaPassw0rd")})

        wrong = self.client.post(
            "/api/v1/auth/change-password",
            json={"current_password": "nope-nope-1", "new_password": "OlgaNewPass1"},
            headers=self._auth_headers(token),
        )
        changed = self.client.post(
            "/api/v1/auth/change-password",
            json={"current_password": "OlgaPassw0rd", "new_password": "OlgaNewPass1"},
            headers=self._auth_headers(token),
        )

        self.assertEqual((wrong.status_code, changed.status_code), (401, 200))
        self.assertTrue(stored("olga")["passwd"].startswith("pbkdf2_sha256$600000$"))
        self.assertEqual(self._login("olga", "OlgaNewPass1").status_code, 200)
        self.assertEqual(self._login("olga", "OlgaPassw0rd").status_code, 401)


class RecordingCatalog:
    def __init__(self) -> None:
        self.writes: list[tuple[dict, tuple[str, ...]]] = []

    def upsert(self, collection: str, id_field: str, document: dict, *, unset: tuple[str, ...] = ()) -> None:
        self.writes.append((dict(document), unset))

    def update_if(self, collection: str, match: dict, fields: dict, *, unset: tuple[str, ...] = ()) -> bool:
        self.writes.append(({**match, **fields}, unset))
        return True


class StoredRecordTests(unittest.TestCase):
    def setUp(self) -> None:
        USERS.clear()
        self.addCleanup(USERS.clear)
        self.catalog = RecordingCatalog()
        self.enterContext(patch.object(mongo_db_wrapper, "get_database", return_value=self.catalog))

    def test_the_old_name_is_removed_from_the_database_when_the_value_is_replaced(self) -> None:
        persist_user({"id": "u", "name": "olga.k", "role": "auditor", "passwd": legacy("olga", "pw-12345"), "passwd_name": "olga"})

        auth_service._rehash_after_sign_in(dict(USERS["u"]), "pw-12345")

        document, unset = self.catalog.writes[-1]
        self.assertEqual(unset, ("passwd_name",))
        self.assertNotIn("passwd_name", document)
        self.assertTrue(document["passwd"].startswith("pbkdf2_sha256$"))

    def test_the_replacement_writes_only_the_password_and_only_over_the_verified_value(self) -> None:
        persist_user({"id": "u", "name": "olga", "role": "auditor", "passwd": legacy("olga", "pw-12345")})
        self.catalog.writes.clear()

        auth_service._rehash_after_sign_in(dict(USERS["u"]), "pw-12345")

        (document, unset), = self.catalog.writes
        self.assertEqual(set(document), {"id", "passwd"})
        self.assertEqual(unset, ("passwd_name",))

    def test_a_second_factor_change_made_meanwhile_is_kept(self) -> None:
        persist_user({"id": "u", "name": "olga", "role": "auditor", "passwd": legacy("olga", "pw-12345"),
                      "totp_enabled": True, "totp_last_step": 10, "totp_recovery": ["a", "b"]})
        seen = dict(USERS["u"])
        persist_user({**seen, "totp_last_step": 11, "totp_recovery": ["b"]})

        auth_service._rehash_after_sign_in(seen, "pw-12345")

        self.assertEqual((USERS["u"]["totp_last_step"], USERS["u"]["totp_recovery"]), (11, ["b"]))
        self.assertTrue(USERS["u"]["passwd"].startswith("pbkdf2_sha256$"))

    def test_a_database_that_holds_another_value_by_now_is_not_overwritten(self) -> None:
        persist_user({"id": "u", "name": "olga", "role": "auditor", "passwd": legacy("olga", "pw-12345")})
        self.catalog.update_if = lambda *_args, **_kwargs: False

        auth_service._rehash_after_sign_in(dict(USERS["u"]), "pw-12345")

        self.assertEqual(USERS["u"]["passwd"], legacy("olga", "pw-12345"))

    def test_other_writes_remove_nothing(self) -> None:
        persist_user({"id": "u", "name": "olga", "role": "auditor", "passwd": auth_service.hash_password("pw-12345")})
        persist_user({**USERS["u"], "fullName": "Olga"})

        self.assertEqual([unset for _, unset in self.catalog.writes], [(), ()])

    def test_the_database_layer_unsets_what_it_is_told_and_sets_the_rest(self) -> None:
        updates = []
        database = Database.__new__(Database)
        database._db = {"users": type("C", (), {"update_one": lambda _self, *args, **kwargs: updates.append(args)})()}

        database.upsert("users", "id", {"id": "u", "passwd": "x"}, unset=("passwd_name",))
        database.upsert("users", "id", {"id": "u", "passwd": "y"})

        self.assertEqual(updates[0][1]["$unset"], {"passwd_name": ""})
        self.assertEqual(updates[0][1]["$set"]["passwd"], "x")
        self.assertNotIn("$unset", updates[1][1])

    def test_the_conditional_update_matches_the_old_value_and_says_whether_it_did(self) -> None:
        calls = []

        class Collection:
            def update_one(self, match, update):
                calls.append((match, update))
                return type("R", (), {"matched_count": int(match.get("passwd") == "old")})()

        database = Database.__new__(Database)
        database._db = {"users": Collection()}

        self.assertTrue(database.update_if("users", {"id": "u", "passwd": "old"}, {"passwd": "new"}, unset=("passwd_name",)))
        self.assertFalse(database.update_if("users", {"id": "u", "passwd": "other"}, {"passwd": "new"}))
        self.assertEqual(calls[0][1]["$set"]["passwd"], "new")
        self.assertEqual(calls[0][1]["$unset"], {"passwd_name": ""})
        self.assertNotIn("$unset", calls[1][1])


class TwoFactorMigrationTests(_TwoFactorCase):
    def test_a_legacy_value_still_opens_the_second_factor_settings(self) -> None:
        persist_user({**self._admin(), "passwd": legacy("admin", ADMIN_PASSWORD)})

        self.assertEqual(self._post("setup", {"password": ADMIN_PASSWORD}).status_code, 200)
        self.assertEqual(self._error(self._post("setup", {"password": "wrong-one"})), (422, "invalid_password"))

    def test_a_legacy_value_is_replaced_only_after_the_second_factor(self) -> None:
        secret, _ = self._turn_on()
        persist_user({**self._admin(), "passwd": legacy("admin", ADMIN_PASSWORD)})

        self.assertEqual(self._error(self._sign_in()), (401, "totp_required"))
        self.assertEqual(self._error(self._sign_in(totp_code="000000"))[0], 401)
        self.assertEqual(self._admin()["passwd"], legacy("admin", ADMIN_PASSWORD))

        self._advance()
        self.assertEqual(self._sign_in(totp_code=self._code(secret)).status_code, 200)
        self.assertTrue(self._admin()["passwd"].startswith("pbkdf2_sha256$600000$"))


if __name__ == "__main__":
    unittest.main()
