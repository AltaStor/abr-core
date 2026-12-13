# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import ast
from dataclasses import dataclass
from functools import cache
from pathlib import Path

ROOT = Path(__file__).resolve().parents[4]
PRODUCTION = (ROOT / "python" / "srv", ROOT / "python" / "cli")
TESTS = ROOT / "python" / "tests"
ENGINE_PACKAGE = "python.srv.services.engine"


@dataclass(frozen=True)
class Edge:
    source: str
    target: str
    line: int
    lazy: bool

    def where(self) -> str:
        kind = "in-function" if self.lazy else "top-level"
        return f"{module_path(self.source)}:{self.line} ({kind})"


def module_name(path: Path) -> str:
    parts = list(path.relative_to(ROOT).with_suffix("").parts)
    if parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


@cache
def production_modules() -> dict[str, Path]:
    return {
        module_name(path): path
        for folder in PRODUCTION
        for path in sorted(folder.rglob("*.py"))
        if "__pycache__" not in path.parts
    }


@cache
def test_modules() -> dict[str, Path]:
    return {module_name(path): path for path in sorted(TESTS.rglob("*.py")) if "__pycache__" not in path.parts}


def module_path(name: str) -> str:
    path = production_modules().get(name) or test_modules().get(name)
    return str(path.relative_to(ROOT)) if path else name


@cache
def parsed(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"))


def _package_parts(name: str, path: Path) -> list[str]:
    parts = name.split(".")
    return parts if path.name == "__init__.py" else parts[:-1]


def _known(name: str) -> str | None:
    modules = production_modules()
    while name:
        if name in modules:
            return name
        name = name.rpartition(".")[0]
    return None


def _walk_with_scope(tree: ast.AST):
    stack = [(tree, False)]
    while stack:
        node, lazy = stack.pop()
        yield node, lazy
        inner = lazy or isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda))
        stack.extend((child, inner) for child in ast.iter_child_nodes(node))


def imported_modules(name: str, path: Path) -> list[tuple[str, str | None, int, bool]]:
    found = []
    for node, lazy in _walk_with_scope(parsed(path)):
        if isinstance(node, ast.Import):
            found += [(alias.name, None, node.lineno, lazy) for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                package = _package_parts(name, path)
                base = package[: len(package) - node.level + 1]
                origin = ".".join([*base, *([node.module] if node.module else [])])
            else:
                origin = node.module or ""
            found += [(origin, alias.name, node.lineno, lazy) for alias in node.names]
    return found


@cache
def import_edges() -> tuple[Edge, ...]:
    modules = production_modules()
    edges = []
    for name, path in modules.items():
        for origin, imported, line, lazy in imported_modules(name, path):
            candidate = f"{origin}.{imported}" if imported else origin
            target = candidate if candidate in modules else _known(origin)
            if target and target != name:
                edges.append(Edge(name, target, line, lazy))
    return tuple(edges)


def strongly_connected(edges: tuple[Edge, ...]) -> dict[str, int]:
    graph: dict[str, set[str]] = {}
    for edge in edges:
        graph.setdefault(edge.source, set()).add(edge.target)
        graph.setdefault(edge.target, set())
    index: dict[str, int] = {}
    low: dict[str, int] = {}
    on_stack: set[str] = set()
    stack: list[str] = []
    component: dict[str, int] = {}
    counter = 0
    for root in sorted(graph):
        if root in index:
            continue
        work = [(root, iter(sorted(graph[root])))]
        index[root] = low[root] = counter
        counter += 1
        stack.append(root)
        on_stack.add(root)
        while work:
            node, children = work[-1]
            child = next(children, None)
            if child is None:
                work.pop()
                if work:
                    low[work[-1][0]] = min(low[work[-1][0]], low[node])
                if low[node] == index[node]:
                    while True:
                        member = stack.pop()
                        on_stack.discard(member)
                        component[member] = index[node]
                        if member == node:
                            break
            elif child not in index:
                index[child] = low[child] = counter
                counter += 1
                stack.append(child)
                on_stack.add(child)
                work.append((child, iter(sorted(graph[child]))))
            elif child in on_stack:
                low[node] = min(low[node], index[child])
    return component


def cycle_edges() -> list[Edge]:
    edges = import_edges()
    component = strongly_connected(edges)
    return [edge for edge in edges if component[edge.source] == component[edge.target]]


def path_between(source: str, target: str) -> list[str]:
    graph: dict[str, list[str]] = {}
    for edge in import_edges():
        graph.setdefault(edge.source, []).append(edge.target)
    seen = {source: ""}
    queue = [source]
    while queue:
        node = queue.pop(0)
        if node == target:
            break
        for nxt in sorted(set(graph.get(node, []))):
            if nxt not in seen:
                seen[nxt] = node
                queue.append(nxt)
    if target not in seen:
        return []
    chain = [target]
    while chain[-1] != source:
        chain.append(seen[chain[-1]])
    return chain[::-1]


def module_aliases(name: str, tree: ast.Module, known: dict[str, Path]) -> dict[str, str]:
    modules = production_modules()
    package = name.split(".") if known[name].name == "__init__.py" else name.split(".")[:-1]
    aliases = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.asname and alias.name in modules:
                    aliases[alias.asname] = alias.name
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                base = package[: len(package) - node.level + 1]
                origin = ".".join([*base, *([node.module] if node.module else [])])
            else:
                origin = node.module or ""
            for alias in node.names:
                if f"{origin}.{alias.name}" in modules:
                    aliases[alias.asname or alias.name] = f"{origin}.{alias.name}"
    return aliases


def dotted(node: ast.AST) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        head = dotted(node.value)
        return f"{head}.{node.attr}" if head else None
    return None


KNOWN_CYCLES_FILE = Path(__file__).with_name("known_import_cycles.txt")


def short(name: str) -> str:
    return name.removeprefix("python.")


def cycle_pairs() -> set[str]:
    return {f"{short(edge.source)} -> {short(edge.target)}" for edge in cycle_edges()}


def known_cycle_pairs() -> set[str]:
    lines = KNOWN_CYCLES_FILE.read_text(encoding="utf-8").splitlines()
    return {line.strip() for line in lines if line.strip()}


def write_known_cycles() -> None:
    KNOWN_CYCLES_FILE.write_text("".join(f"{pair}\n" for pair in sorted(cycle_pairs())), encoding="utf-8")
