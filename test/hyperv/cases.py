# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)
#
# The registry of test cases. A case is a function of the lab that raises CheckFailed when a check does not hold and
# may return notes for the results, such as measured times.

import importlib


class Case:
    def __init__(self, name, title, tags, function):
        self.name = name
        self.title = title
        self.tags = tags
        self.function = function

    def run(self, lab):
        return self.function(lab)


REGISTRY = {}


def case(name, title, *tags):
    def register(function):
        REGISTRY[name] = Case(name, title, list(tags), function)
        return function

    return register


def select(names):
    if names == ["all"]:
        return list(REGISTRY.values())
    chosen = []
    for name in names:
        matches = [c for c in REGISTRY.values() if c.name == name or name in c.tags]
        if not matches:
            raise SystemExit(f"no case or tag named {name}")
        chosen.extend(c for c in matches if c not in chosen)
    return chosen


for module in ("cases_backup", "cases_disks", "cases_restore", "cases_control"):
    try:
        importlib.import_module(module)
    except ModuleNotFoundError as exc:
        if exc.name != module:
            raise
