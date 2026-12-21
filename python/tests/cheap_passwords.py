# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""A cheap work factor for the passwords of tests that sign users in.

The server derives a password with 600 000 iterations of PBKDF2, about a tenth of a second each time. A test that
creates and signs in the users of the built-in roles spent most of its time there, and the suite about four minutes.
A stored hash names its own count, so a hash made with fewer iterations is checked like any other.
The tests of the hashing itself keep the server's count.
"""

from __future__ import annotations

import unittest
from unittest.mock import patch

from python.srv.services import auth_service

ITERATIONS = 1000


def use_cheap_passwords(case: unittest.TestCase) -> None:
    """For the test that runs: call it first in setUp, before the API starts and hashes its first password."""
    case.enterContext(patch.object(auth_service, "PASSWORD_ITERATIONS", ITERATIONS))


def set_up_module() -> None:
    """For every test of a module: call it from the module's setUpModule."""
    patcher = patch.object(auth_service, "PASSWORD_ITERATIONS", ITERATIONS)
    patcher.start()
    unittest.addModuleCleanup(patcher.stop)
