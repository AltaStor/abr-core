# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import ast
import unittest
from functools import cache

from python.tests.srv.engine import source_graph

ABR_V41 = "python.srv.services.abr_v41"
FORWARDING_TEST = "python.tests.srv.engine.test_abr_v41_forwarding"


@cache
def looked_up() -> set[tuple[str, str]]:
    modules = source_graph.production_modules()
    found = set()
    for name, path in modules.items():
        tree = source_graph.parsed(path)
        found |= {(name, node.id) for node in ast.walk(tree) if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load)}
        aliases = source_graph.module_aliases(name, tree, modules)
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Load):
                owner = source_graph.dotted(node.value)
                if owner in aliases:
                    found.add((aliases[owner], node.attr))
                elif owner in modules:
                    found.add((owner, node.attr))
        for origin, imported, _line, lazy in source_graph.imported_modules(name, path):
            if lazy and imported and origin in modules:
                found.add((origin, imported))
    moved = forwarded_names()
    found |= {(moved[attribute], attribute) for owner, attribute in found if owner == ABR_V41 and attribute in moved}
    return found


def _split_target(text: str) -> tuple[str, str] | None:
    modules = source_graph.production_modules()
    parts = text.split(".")
    for cut in range(len(parts) - 1, 0, -1):
        owner = ".".join(parts[:cut])
        if owner in modules:
            rest = parts[cut:]
            return (owner, rest[0]) if len(rest) == 1 else None
    return None


def _loop_rows(node: ast.AST, width: int | None) -> list[list[ast.AST]] | None:
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in ("items", "keys") and isinstance(node.func.value, ast.Dict):
        node = node.func.value
    if isinstance(node, ast.Dict):
        return [[key] for key in node.keys] if width is None else None
    if not isinstance(node, (ast.Tuple, ast.List, ast.Set)):
        return None
    rows = []
    for element in node.elts:
        if width is None:
            rows.append([element])
        elif isinstance(element, (ast.Tuple, ast.List)) and len(element.elts) == width:
            rows.append(list(element.elts))
        else:
            return None
    return rows


def _literal_names(tree: ast.Module) -> dict[str, ast.AST]:
    found: dict[str, ast.AST] = {}
    for holder in [tree, *(node for node in ast.walk(tree) if isinstance(node, ast.ClassDef))]:
        for node in holder.body:
            if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
                found[node.targets[0].id] = node.value
    return found


def _loop_iter(node: ast.AST, literals: dict[str, ast.AST]) -> ast.AST:
    if isinstance(node, ast.Name) and node.id in literals:
        return literals[node.id]
    if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id in ("self", "cls") and node.attr in literals:
        return literals[node.attr]
    return node


def _loop_names(tree: ast.Module) -> dict[int, dict[str, list[ast.AST]]]:
    scopes: dict[int, dict[str, list[ast.AST]]] = {}
    literals = _literal_names(tree)
    for loop in ast.walk(tree):
        if isinstance(loop, ast.For):
            heads = [(loop.target, loop.iter)]
        elif isinstance(loop, (ast.ListComp, ast.SetComp, ast.GeneratorExp, ast.DictComp)):
            heads = [(generator.target, generator.iter) for generator in loop.generators]
        else:
            continue
        for target, iterated in heads:
            targets = [target] if isinstance(target, ast.Name) else list(target.elts) if isinstance(target, ast.Tuple) else []
            rows = _loop_rows(_loop_iter(iterated, literals), None if isinstance(target, ast.Name) else len(targets))
            if rows is None:
                continue
            bound = {name.id: [row[position] for row in rows] for position, name in enumerate(targets) if isinstance(name, ast.Name)}
            for inner in ast.walk(loop):
                scopes.setdefault(id(inner), {}).update(bound)
    return scopes


def _owner_module(node: ast.AST, aliases: dict[str, str]) -> str | None:
    text = source_graph.dotted(node) or ""
    if text in aliases:
        return aliases[text]
    head, _, rest = text.partition(".")
    owner = aliases.get(head)
    modules = source_graph.production_modules()
    for part in rest.split(".") if rest and owner else []:
        if owner not in modules:
            return None
        owner = source_graph.module_aliases(owner, source_graph.parsed(modules[owner]), modules).get(part)
    return owner if rest else None


def forwarded_names() -> dict[str, str]:
    tree = source_graph.parsed(source_graph.production_modules()[ABR_V41])
    for node in tree.body:
        if isinstance(node, ast.Assign) and [getattr(t, "id", None) for t in node.targets] == ["_MOVED_TO"] and isinstance(node.value, ast.Dict):
            return {
                element.value: key.value
                for key, names in zip(node.value.keys, node.value.values)
                if isinstance(key, ast.Constant) and isinstance(names, ast.Tuple)
                for element in names.elts
                if isinstance(element, ast.Constant)
            }
    return {}


def _keyword_names_of_calls(tree: ast.Module) -> dict[int, list[str]]:
    callers: dict[str, set[str]] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            called = (source_graph.dotted(node.func) or "").rpartition(".")[2]
            callers.setdefault(called, set()).update(keyword.arg for keyword in node.keywords if keyword.arg)
    found = {}
    for function in ast.walk(tree):
        if isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)) and function.args.kwarg:
            for inner in ast.walk(function):
                found[id(inner)] = (function.args.kwarg.arg, sorted(callers.get(function.name, set())))
    return found


def _patch_sites() -> tuple[list[tuple[str, int, str, str]], list[str]]:
    found = []
    unresolved = []
    tests = source_graph.test_modules()
    modules = source_graph.production_modules()
    for name, path in tests.items():
        tree = source_graph.parsed(path)
        aliases = source_graph.module_aliases(name, tree, tests)
        loops = _loop_names(tree)
        keyword_calls = _keyword_names_of_calls(tree)
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            called = source_graph.dotted(node.func) or ""
            first = node.args[0] if node.args else None
            where = f"{source_graph.module_path(name)}:{node.lineno}"
            if called.split(".")[-1] == "patch" and isinstance(first, ast.Constant) and isinstance(first.value, str):
                target = _split_target(first.value)
                if target:
                    found.append((name, node.lineno, *target))
            elif called.endswith("patch.object") and len(node.args) > 1:
                bound = loops.get(id(node), {})
                if _owner_module(first, aliases):
                    owners = [first]
                elif isinstance(first, ast.Name) and first.id in bound:
                    owners = bound[first.id]
                else:
                    continue
                attribute = node.args[1]
                if isinstance(attribute, ast.Name) and attribute.id in bound:
                    names = bound[attribute.id]
                    owners = owners * len(names) if len(owners) == 1 else owners
                else:
                    names = [attribute] * len(owners)
                for owner_node, name_node in zip(owners, names):
                    owner = _owner_module(owner_node, aliases)
                    if owner not in modules:
                        continue
                    if isinstance(name_node, ast.Constant) and isinstance(name_node.value, str):
                        found.append((name, node.lineno, owner, name_node.value))
                    else:
                        unresolved.append(f"{where} patches {owner} through a name the finder cannot read")
            elif called.endswith("patch.multiple") and first is not None:
                owner = first.value if isinstance(first, ast.Constant) else _owner_module(first, aliases)
                if owner not in modules:
                    continue
                found += [(name, node.lineno, owner, keyword.arg) for keyword in node.keywords if keyword.arg]
                for keyword in node.keywords:
                    if keyword.arg is None:
                        spread = keyword_calls.get(id(node))
                        if isinstance(keyword.value, ast.Name) and spread and spread[0] == keyword.value.id:
                            found += [(name, node.lineno, owner, value) for value in spread[1]]
                        else:
                            unresolved.append(f"{where} patches {owner} with keywords the finder cannot read")
    return found, unresolved


def patch_targets() -> list[tuple[str, int, str, str]]:
    return _patch_sites()[0]


class PatchTargetTests(unittest.TestCase):
    def test_every_patch_replaces_a_name_its_module_looks_up(self) -> None:
        reads = looked_up()
        idle = sorted(
            f"{source_graph.module_path(test)}:{line} patches {owner}.{attribute}, but nothing looks {attribute} up there"
            f"; patch the module whose code reads {attribute}"
            for test, line, owner, attribute in patch_targets()
            if (owner, attribute) not in reads and test != FORWARDING_TEST
        )
        self.assertEqual(idle, [], "these patches change nothing the code under test reads:\n" + "\n".join(idle))

    def test_no_patch_replaces_a_name_abr_v41_only_forwards(self) -> None:
        moved = forwarded_names()
        forwarded = sorted(
            f"{source_graph.module_path(test)}:{line} patches abr_v41.{attribute}, which moved to {moved[attribute]}; patch it there"
            for test, line, owner, attribute in patch_targets()
            if owner == ABR_V41 and attribute in moved and test != FORWARDING_TEST
        )
        self.assertEqual(forwarded, [], "abr_v41 refuses these patches at run time:\n" + "\n".join(forwarded))

    def test_every_patch_on_production_code_names_its_attribute_where_the_finder_reads_it(self) -> None:
        unresolved = sorted(_patch_sites()[1])
        self.assertEqual(unresolved, [], "name the patched attribute with a string, a literal loop or keywords:\n" + "\n".join(unresolved))

    def test_the_patch_finder_sees_the_usual_patch_styles(self) -> None:
        self.assertGreater(len(patch_targets()), 1000)


if __name__ == "__main__":
    unittest.main()
