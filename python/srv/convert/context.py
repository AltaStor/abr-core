# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""What the steps that change a guest work with."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping

from python.srv.convert import profiles


@dataclass
class Context:
    """source is None when the platform the guest comes from has no profile. replayed tells that the system had not
    closed its volumes. folder is a local one for files on their way: its part payload has what the guest gets from an
    ISO. first_boot has what is left for the first start of the guest, by the name of its step."""

    g: Any
    system: Mapping[str, Any]
    source: profiles.PlatformProfile | None
    target: profiles.PlatformProfile
    boot: profiles.Hardware
    network: profiles.Hardware
    options: Mapping[str, Any]
    replayed: bool = False
    folder: str = ""
    first_boot: dict[str, dict[str, Any]] = field(default_factory=dict)
    changes: list[str] = field(default_factory=list)
    warnings: list[dict[str, str]] = field(default_factory=list)

    def changed(self, text: str) -> None:
        self.changes.append(text)

    def warn(self, code: str, text: str) -> None:
        self.warnings.append({"code": code, "text": text})
