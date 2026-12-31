# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import ast
import os
import subprocess
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from python.tests.srv.engine import source_graph
from python.tests.srv.engine.engine_layers import ENGINE_LAYERS, MAX_ENGINE_MODULE_LINES

ENGINE_STATE = {
    "inventory_admin": {"AUTO_DISCOVER_ON_INVENTORY_ADD", "_INVENTORY_DISCOVERY_REGISTRY_LOCK", "_INVENTORY_DISCOVERY_LOCKS"},
    "chain_retention": {"_RETENTION_LOCK_REPORTED"},
    "chain_verify": {"_VERIFY_RUNS", "_VERIFY_RUNS_LOCK"},
    "chain_deletion": {"_RECYCLE_BIN_LOCK"},
    "point_records": {"_BEING_DELETED_LOCK"},
    "job_start": {"_START_LOCKS", "_START_LOCKS_GUARD"},
    "restore_start": {"_RESTORE_START_LOCK"},
    "repository_storage": {"_LOCK", "_RUNNING"},
}
FOREIGN_MODULE_WRITES = {
    ("python/srv/backup_server.py", "python.srv.services.engine.inventory_admin", "AUTO_DISCOVER_ON_INVENTORY_ADD"): 2,
}
SILENCED_UNDEFINED_NAMES: dict[str, int] = {}
STATE_FACTORIES = {"Lock", "RLock", "Event", "Condition", "Semaphore", "BoundedSemaphore", "set", "dict", "list", "defaultdict", "OrderedDict", "deque", "WeakValueDictionary", "WeakSet"}


def _engine_files() -> dict[str, Path]:
    prefix = source_graph.ENGINE_PACKAGE + "."
    return {
        "" if name == source_graph.ENGINE_PACKAGE else name[len(prefix):]: path
        for name, path in source_graph.production_modules().items()
        if name == source_graph.ENGINE_PACKAGE or name.startswith(prefix)
    }


def _module_state(tree: ast.Module) -> set[str]:
    state = set()
    for node in tree.body:
        if isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value is not None:
            value = node.value
            called = source_graph.dotted(value.func).rpartition(".")[2] if isinstance(value, ast.Call) and source_graph.dotted(value.func) else ""
            empty = isinstance(value, (ast.Dict, ast.List, ast.Set)) and not getattr(value, "keys", getattr(value, "elts", None))
            if called in STATE_FACTORIES or empty:
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                state |= {target.id for target in targets if isinstance(target, ast.Name)}
    return state


class EngineShapeTests(unittest.TestCase):
    def test_engine_modules_stay_small(self) -> None:
        long = sorted(
            f"{path.relative_to(source_graph.ROOT)}: {lines} lines"
            for name, path in _engine_files().items()
            if (lines := len(path.read_text(encoding="utf-8").splitlines())) > MAX_ENGINE_MODULE_LINES
        )
        self.assertEqual(long, [], f"split these modules, the limit is {MAX_ENGINE_MODULE_LINES} lines:\n" + "\n".join(long))

    def test_the_engine_package_root_holds_no_code(self) -> None:
        root = _engine_files().get("")
        body = [] if root is None else [node for node in source_graph.parsed(root).body if not isinstance(node, ast.ImportFrom) or node.module != "__future__"]
        self.assertEqual(body, [], "engine/__init__.py must stay empty so importing one module loads only that module")

    def test_engine_state_lives_only_with_its_owner(self) -> None:
        stray = []
        for name, path in _engine_files().items():
            tree = source_graph.parsed(path)
            extra = _module_state(tree) - ENGINE_STATE.get(name, set())
            stray += [f"{path.relative_to(source_graph.ROOT)}: {state}" for state in sorted(extra)]
            stray += [f"{path.relative_to(source_graph.ROOT)}:{node.lineno} uses global" for node in ast.walk(tree) if isinstance(node, ast.Global)]
        self.assertEqual(stray, [], "module state found outside ENGINE_STATE; keep each lock, set or flag in one owner:\n" + "\n".join(stray))

    def test_each_engine_module_imports_alone(self) -> None:
        names = sorted(name for name in _engine_files() if name)
        root = str(source_graph.ROOT)

        def load(name: str) -> tuple[str, int, str]:
            done = subprocess.run(
                [sys.executable, "-c", f"import {source_graph.ENGINE_PACKAGE}.{name}"],
                cwd=root, env={**os.environ, "PYTHONPATH": root}, capture_output=True, text=True, timeout=120, check=False,
            )
            error = done.stderr.strip().splitlines()
            return name, done.returncode, error[-1] if error else ""

        with ThreadPoolExecutor(max_workers=8) as pool:
            failed = [f"{name}: {error}" for name, code, error in pool.map(load, names) if code]
        self.assertEqual(failed, [], "these engine modules fail when imported first:\n" + "\n".join(failed))

    def test_every_listed_layer_is_a_known_number(self) -> None:
        self.assertEqual({layer for _name, layer in ENGINE_LAYERS} - set(range(6)), set())


class SourceRuleTests(unittest.TestCase):
    def test_production_code_does_not_write_into_other_modules(self) -> None:
        modules = source_graph.production_modules()
        writes: dict[tuple[str, str, str], int] = {}
        for name, path in modules.items():
            tree = source_graph.parsed(path)
            aliases = source_graph.module_aliases(name, tree, modules)
            for node in ast.walk(tree):
                if isinstance(node, ast.Attribute) and isinstance(node.ctx, (ast.Store, ast.Del)):
                    owner = aliases.get(source_graph.dotted(node.value) or "") or (source_graph.dotted(node.value) if source_graph.dotted(node.value) in modules else None)
                    if owner and owner != name:
                        key = (source_graph.module_path(name), owner, node.attr)
                        writes[key] = writes.get(key, 0) + 1
        self.assertEqual(writes, FOREIGN_MODULE_WRITES, "set a module's state through a function of that module, not from outside")

    def test_undefined_names_are_not_silenced(self) -> None:
        silenced = {}
        for name, path in source_graph.production_modules().items():
            lines = path.read_text(encoding="utf-8").splitlines()
            count = sum(1 for line in lines if "noqa: F821" in line or "reportUndefinedVariable" in line)
            if count:
                silenced[source_graph.module_path(name)] = count
        self.assertEqual(silenced, SILENCED_UNDEFINED_NAMES, "an undefined name raises NameError at run time; define it instead of silencing the warning")


if __name__ == "__main__":
    unittest.main()
