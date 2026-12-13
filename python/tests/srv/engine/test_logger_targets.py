# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import ast
import unittest

from python.tests.srv.engine import source_graph


def created_loggers() -> set[str]:
    names = set()
    for name, path in source_graph.production_modules().items():
        for node in ast.walk(source_graph.parsed(path)):
            if isinstance(node, ast.Call) and (source_graph.dotted(node.func) or "").endswith("getLogger") and node.args:
                first = node.args[0]
                if isinstance(first, ast.Name) and first.id == "__name__":
                    names.add(name)
                elif isinstance(first, ast.Constant) and isinstance(first.value, str):
                    names.add(first.value)
    return names


def module_globals(path) -> set[str]:
    found = set()
    for node in source_graph.parsed(path).body:
        targets = node.targets if isinstance(node, ast.Assign) else [node.target] if isinstance(node, ast.AnnAssign) else []
        found |= {target.id for target in targets if isinstance(target, ast.Name)}
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            found |= {alias.asname or alias.name.split(".")[0] for alias in node.names}
    return found


class LoggerTargetTests(unittest.TestCase):
    def test_log_assertions_watch_a_logger_the_code_writes_to(self) -> None:
        loggers = created_loggers()
        production = source_graph.production_modules()
        wrong = []
        for name, path in source_graph.test_modules().items():
            tree = source_graph.parsed(path)
            aliases = source_graph.module_aliases(name, tree, source_graph.test_modules())
            for node in ast.walk(tree):
                called = source_graph.dotted(node.func) if isinstance(node, ast.Call) else None
                if not called or called.rpartition(".")[2] not in ("assertLogs", "assertNoLogs") or not node.args:
                    continue
                first = node.args[0]
                where = f"{source_graph.module_path(name)}:{node.lineno}"
                if isinstance(first, ast.Constant) and isinstance(first.value, str):
                    if not any(logger == first.value or logger.startswith(first.value + ".") for logger in loggers):
                        wrong.append(f"{where} watches {first.value!r}, which no module logs to")
                elif isinstance(first, ast.Attribute) and isinstance(first.value, ast.Name) and first.value.id in aliases:
                    owner = aliases[first.value.id]
                    if first.attr not in module_globals(production[owner]):
                        wrong.append(f"{where} watches {owner}.{first.attr}, which that module does not define")
        self.assertEqual(sorted(wrong), [], "a log assertion on a logger nobody writes to passes without checking anything:\n" + "\n".join(sorted(wrong)))


if __name__ == "__main__":
    unittest.main()
