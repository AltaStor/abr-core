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


def license_refusal_text(exc: BaseException, esxi_host: str, operation: str) -> str:
    fault = cause_named(exc, REFUSED_BY_LICENSE)
    if fault is None:
        return ""
    said = " ".join(str(getattr(fault, "msg", "") or "").split()).rstrip(".")
    return (
        f"The license of ESXi host {esxi_host} does not allow {operation}: a license that includes "
        f"{'them' if operation.endswith('s') else 'it'} is needed" + (f" (VMware says: {said})" if said else "")
    )
