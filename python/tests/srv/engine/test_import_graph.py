# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import re
import unittest

from python.tests.srv.engine import source_graph
from python.tests.srv.engine.engine_layers import ENGINE_LAYERS, LAZY_BACK_EDGES

REEXPORTS = ("python.srv.services.abr_v41", "python.srv.services.replication_service")
ABR_V41_IMPORTERS = 140
CONSTANT_NAME = re.compile(r"_?[A-Z][A-Z0-9_]*")
REWRITE_HINT = (
    'when the change is intended, rewrite the list with: .venv/bin/python -c '
    '"from python.tests.srv.engine import source_graph; source_graph.write_known_cycles()"'
)


def _engine_module(name: str) -> str | None:
    prefix = source_graph.ENGINE_PACKAGE + "."
    return name[len(prefix):] if name.startswith(prefix) else None


class ImportGraphTests(unittest.TestCase):
    def test_top_level_imports_form_no_cycle(self) -> None:
        top_level = tuple(edge for edge in source_graph.import_edges() if not edge.lazy)
        component = source_graph.strongly_connected(top_level)
        looping = sorted(
            f"{edge.where()} imports {edge.target}"
            for edge in top_level
            if component[edge.source] == component[edge.target]
        )
        self.assertEqual(looping, [], "top-level imports go round in a circle:\n" + "\n".join(looping))

    def test_no_import_closes_a_new_cycle(self) -> None:
        known = source_graph.known_cycle_pairs()
        fresh = []
        for edge in source_graph.cycle_edges():
            pair = f"{source_graph.short(edge.source)} -> {source_graph.short(edge.target)}"
            if pair not in known:
                back = " -> ".join(source_graph.short(name) for name in source_graph.path_between(edge.target, edge.source))
                fresh.append(f"{edge.where()} imports {edge.target}; the way back: {back}")
        self.assertEqual(sorted(set(fresh)), [], "these imports close an import cycle:\n" + "\n".join(sorted(set(fresh))) + "\n" + REWRITE_HINT)

    def test_the_known_cycles_list_holds_only_live_cycles(self) -> None:
        stale = sorted(source_graph.known_cycle_pairs() - source_graph.cycle_pairs())
        self.assertEqual(stale, [], "these pairs no longer sit on a cycle, take them off the list:\n" + "\n".join(stale) + "\n" + REWRITE_HINT)

    def test_engine_modules_are_listed_with_their_layer(self) -> None:
        listed = {name for name, _layer in ENGINE_LAYERS}
        present = {_engine_module(name) for name in source_graph.production_modules()} - {None, ""}
        self.assertEqual(sorted(present - listed), [], "add these engine modules to ENGINE_LAYERS in engine_layers.py")
        self.assertEqual(len(listed), len(ENGINE_LAYERS), "a module is listed twice in ENGINE_LAYERS")

    def test_engine_modules_import_only_modules_listed_before_them(self) -> None:
        rank = {name: index for index, (name, _layer) in enumerate(ENGINE_LAYERS)}
        layer = dict(ENGINE_LAYERS)
        upward = []
        for edge in source_graph.import_edges():
            source, target = _engine_module(edge.source), _engine_module(edge.target)
            if edge.lazy and f"{source} -> {target}" in LAZY_BACK_EDGES:
                continue
            if source in rank and target in rank and rank[target] >= rank[source]:
                upward.append(
                    f"{edge.where()}: {source} (layer {layer[source]}) imports {target} (layer {layer[target]}); "
                    "move the helper down or call it from a module listed after both"
                )
        self.assertEqual(sorted(upward), [], "\n".join(sorted(upward)))

    def test_the_lazy_back_edges_list_holds_only_live_lazy_imports(self) -> None:
        live = set()
        for edge in source_graph.import_edges():
            source, target = _engine_module(edge.source), _engine_module(edge.target)
            if edge.lazy and source and target:
                live.add(f"{source} -> {target}")
        stale = sorted(LAZY_BACK_EDGES - live)
        self.assertEqual(stale, [], "these lazy back edges are gone, take them off LAZY_BACK_EDGES in engine_layers.py")

    def test_engine_modules_never_import_a_reexport_module(self) -> None:
        reaching = sorted(
            f"{edge.where()} imports {edge.target}; import the module that owns the name"
            for edge in source_graph.import_edges()
            if _engine_module(edge.source) is not None and edge.target in REEXPORTS
        )
        self.assertEqual(reaching, [], "\n".join(reaching))

    def test_engine_functions_are_reached_through_their_module(self) -> None:
        bound = []
        sources = {**source_graph.production_modules(), **source_graph.test_modules()}
        for name, path in sources.items():
            for origin, imported, line, _lazy in source_graph.imported_modules(name, path):
                full = f"{origin}.{imported}" if imported else origin
                if _engine_module(origin) and imported and full not in sources and not CONSTANT_NAME.fullmatch(imported):
                    bound.append(
                        f"{source_graph.module_path(name)}:{line} imports {imported} from {origin}; "
                        f"import the module and call {origin.rpartition('.')[2]}.{imported} so a test patch reaches it"
                    )
        self.assertEqual(sorted(bound), [], "\n".join(sorted(bound)))

    def test_fewer_files_import_abr_v41_over_time(self) -> None:
        sources = {**source_graph.production_modules(), **source_graph.test_modules()}
        importers = sorted(
            name
            for name, path in sources.items()
            if name != REEXPORTS[0]
            and any(
                (f"{origin}.{imported}" if imported else origin).startswith(REEXPORTS[0])
                for origin, imported, _line, _lazy in source_graph.imported_modules(name, path)
            )
        )
        self.assertLessEqual(len(importers), ABR_V41_IMPORTERS, "a new file imports abr_v41; import the engine module that owns the name")
        self.assertEqual(len(importers), ABR_V41_IMPORTERS, f"fewer files import abr_v41 now: set ABR_V41_IMPORTERS to {len(importers)}")


if __name__ == "__main__":
    unittest.main()
