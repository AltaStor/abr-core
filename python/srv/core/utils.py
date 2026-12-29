# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

from datetime import datetime, timezone


REFUSED_BY_LICENSE = frozenset({"RestrictedVersion"})


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def cause_named(exc: BaseException, names: frozenset[str]) -> BaseException | None:
    seen: set[int] = set()
    item: BaseException | None = exc
    while item is not None and id(item) not in seen:
        seen.add(id(item))
        if {cls.__name__.rsplit(".", 1)[-1] for cls in type(item).__mro__} & names:
            return item
        item = item.__cause__ or item.__context__
    return None

