# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""The restore guide of an inventory backup: what the administrator does after a failure, written from the backup.

A provider writes the guide of its platform for each failure it knows, with the cluster's own names, addresses, disks
and files filled in. The guide is data, for the web UI to lay out, and text, for the CLI to print: facts the backup
holds, warnings, and numbered steps, each with where it runs, what it is for and the commands to type.
Nothing in a guide is secret: it names files that hold keys, never their content.
"""

from __future__ import annotations

import shlex
import textwrap
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable

from .archive import Manifest

TEXT_WIDTH = 100
COMMAND_WIDTH = 96


class GuideError(Exception):
    """The guide cannot be written as asked: an unknown failure, a node the backup does not hold, a missing path."""


@dataclass
class Fact:
    label: str
    value: str

    def as_json(self) -> dict[str, str]:
        return {"label": self.label, "value": self.value}


@dataclass
class FactGroup:
    """Facts that belong together, such as those of one node."""

    title: str
    facts: list[Fact] = field(default_factory=list)

    def add(self, label: str, value: Any) -> None:
        """Adds a fact; an empty value is left out, a list becomes one line for each entry."""
        if value is None or value == "" or value == []:
            return
        text = "\n".join(str(entry) for entry in value) if isinstance(value, list) else str(value)
        self.facts.append(Fact(label, text))

    def as_json(self) -> dict[str, Any]:
        return {"title": self.title, "facts": [fact.as_json() for fact in self.facts]}


@dataclass
class Step:
    """One step: where it runs, what it does and why, and the commands to type there, each a whole shell command."""

    title: str
    where: str | None = None
    text: list[str] = field(default_factory=list)
    commands: list[str] = field(default_factory=list)
    # Members of the backup the step uses
    members: list[str] = field(default_factory=list)

    def as_json(self) -> dict[str, Any]:
        return {
            "title": self.title,
            "where": self.where,
            "text": list(self.text),
            "commands": list(self.commands),
            "members": list(self.members),
        }


@dataclass
class Guide:
    failure: str
    title: str
    summary: list[str] = field(default_factory=list)
    facts: list[FactGroup] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    steps: list[Step] = field(default_factory=list)
    # What the provider read from the backup, for a reader that lays the guide out itself
    data: dict[str, Any] = field(default_factory=dict)

    def as_json(self) -> dict[str, Any]:
        return {
            "failure": self.failure,
            "title": self.title,
            "summary": list(self.summary),
            "facts": [group.as_json() for group in self.facts if group.facts],
            "warnings": list(self.warnings),
            "steps": [step.as_json() for step in self.steps],
            "data": self.data,
        }


@dataclass
class Failure:
    """A failure a provider writes a guide for, and what the guide asks for besides the backup."""

    id: str
    title: str
    # node when the guide is about one node, path when it is about one file; optional ones may be left out
    needs: list[str] = field(default_factory=list)
    optional: list[str] = field(default_factory=list)

    def as_json(self) -> dict[str, Any]:
        return {"id": self.id, "title": self.title, "needs": list(self.needs), "optional": list(self.optional)}


@dataclass
class GuideSource:
    """What a provider writes a guide from: the backup's name and place, its manifest, and its files on request."""

    name: str
    repository_name: str
    created_at: str
    inventory_name: str | None
    manifest: Manifest
    # The content of the named files, read in one pass; a file the archive lacks or that is too large is left out
    read: Callable[[set[str]], dict[str, bytes]]
    # The server's inventory-backup jobs of the inventory, by name, for a guide that runs one
    job_names: list[str] = field(default_factory=list)


def command(words: Iterable[str], *, width: int = COMMAND_WIDTH, quote: bool = True) -> str:
    """One shell command from its words, quoted where needed and continued over lines with a backslash when long.

    A word given as ("raw", text) is taken as it is, for a pattern or a redirection.
    """
    parts = [word[1] if isinstance(word, tuple) else (shlex.quote(word) if quote else word) for word in words]
    lines: list[str] = []
    line = ""
    for part in parts:
        candidate = f"{line} {part}" if line else part
        if line and len(candidate) > width - 2:
            lines.append(line + " \\")
            line = "    " + part
        else:
            line = candidate
    lines.append(line)
    return "\n".join(lines)


def pipeline(*commands: str, width: int = COMMAND_WIDTH) -> str:
    """Commands joined by pipes, each that would make the line too long continued on a line of its own."""
    text = commands[0]
    for part in commands[1:]:
        last = text.rsplit("\n", 1)[-1]
        text += f" | {part}" if len(last) + len(part) + 3 <= width - 2 else f" \\\n    | {part}"
    return text


def _lines(text: str, width: int, first: str = "", rest: str | None = None) -> list[str]:
    """Wrapped at spaces only, so that names with hyphens and long paths stay whole."""
    return textwrap.wrap(
        text,
        width=width,
        initial_indent=first,
        subsequent_indent=first if rest is None else rest,
        break_on_hyphens=False,
        break_long_words=False,
    )


def _wrap(text: str, indent: str, width: int) -> list[str]:
    lines: list[str] = []
    for paragraph in text.split("\n"):
        lines += _lines(paragraph, width, indent) or [indent]
    return lines


def render_text(guide: Guide, heading: list[str] | None = None, *, width: int = TEXT_WIDTH) -> str:
    """The guide as text for a terminal: heading, summary, facts, warnings, then the numbered steps."""
    lines: list[str] = [guide.title, "=" * min(len(guide.title), width)]
    lines += heading or []
    for paragraph in guide.summary:
        lines.append("")
        lines += _wrap(paragraph, "", width)
    for group in guide.facts:
        if not group.facts:
            continue
        lines += ["", group.title]
        label_width = min(max(len(fact.label) for fact in group.facts) + 2, 24)
        for fact in group.facts:
            first, *rest = fact.value.split("\n")
            pad = " " * (2 + label_width)
            wrapped = _lines(first, width - len(pad)) or [""]
            lines.append(f"  {fact.label.ljust(label_width)}{wrapped[0]}")
            lines += [pad + more for more in wrapped[1:]]
            for entry in rest:
                lines += _wrap(entry, pad, width)
    if guide.warnings:
        lines += ["", "Warnings"]
        for warning in guide.warnings:
            wrapped = _lines(warning, width - 4) or [""]
            lines.append("  - " + wrapped[0])
            lines += ["    " + more for more in wrapped[1:]]
    for number, step in enumerate(guide.steps, start=1):
        title = f"{number}. {step.title}"
        lines += ["", title + (f"  [{step.where}]" if step.where else "")]
        for paragraph in step.text:
            lines += _wrap(paragraph, "   ", width)
        if step.commands:
            lines.append("")
            for entry in step.commands:
                lines += ["     " + line for line in entry.split("\n")]
    return "\n".join(lines).rstrip() + "\n"
