# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import ast
import importlib
import unittest
from unittest.mock import patch

from python.srv.services import abr_v41
from python.tests.srv.engine import source_graph


class AbrV41ForwardingTests(unittest.TestCase):
    def test_each_moved_name_is_the_object_of_its_owner(self) -> None:
        for name, owner in abr_v41._OWNER_OF.items():
            with self.subTest(name=name):
                self.assertIs(getattr(abr_v41, name), getattr(importlib.import_module(owner), name))

    def test_a_moved_name_cannot_be_set_deleted_or_patched_on_abr_v41(self) -> None:
        with self.assertRaisesRegex(AttributeError, "moved to"):
            abr_v41.REPO_TYPES = ()
        with self.assertRaisesRegex(AttributeError, "moved to"):
            del abr_v41.REPO_TYPES
        with self.assertRaisesRegex(AttributeError, "moved to"), patch.object(abr_v41, "REPO_TYPES", ()):
            pass
        self.assertIs(abr_v41.REPO_TYPES, importlib.import_module(abr_v41._OWNER_OF["REPO_TYPES"]).REPO_TYPES)

    def test_a_name_that_never_lived_in_abr_v41_is_still_missing(self) -> None:
        self.assertFalse(hasattr(abr_v41, "no_such_name_in_abr_v41"))

    def test_abr_v41_does_not_define_a_moved_name_again(self) -> None:
        tree = source_graph.parsed(source_graph.production_modules()[source_graph.ENGINE_PACKAGE.rpartition(".")[0] + ".abr_v41"])
        defined = set()
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                defined.add(node.name)
            elif isinstance(node, (ast.Assign, ast.AnnAssign)):
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                defined |= {target.id for target in targets if isinstance(target, ast.Name)}
        self.assertEqual(sorted(defined & set(abr_v41._OWNER_OF)), [])


if __name__ == "__main__":
    unittest.main()
