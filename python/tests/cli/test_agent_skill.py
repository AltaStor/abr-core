# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""The agent skill shipped with the CLI must follow the CLI it describes.

Every abr command the skill names has to parse, its read commands must run read functions only, and the commands it
lets an agent run on the user's request must be operate functions.
"""

from __future__ import annotations

import argparse
import json
import re
import shlex
import unittest
from pathlib import Path

from python.cli.parsing.parser_builder import build_parser
from python.srv.services import rbac

SKILL_DIR = Path(__file__).resolve().parents[2] / "cli" / "agent_skills" / "abr-cli"
SKILL_FILE = SKILL_DIR / "SKILL.md"
REFERENCE_FILE = SKILL_DIR / "references" / "commands.md"

# Global options that take a value and may stand before the command.
GLOBAL_OPTIONS_WITH_VALUE = {"--output", "--base-url", "--log-level"}
# Placeholders the skill writes in angle brackets, with a value of the right type for each.
PLACEHOLDER_VALUES = {"n": "1", "ISO time": "2026-01-01", "date": "2026-01-01"}

OPERATE_HEADING = "### Only when the user asks"


def _frontmatter(text: str) -> dict[str, str]:
    lines = text.splitlines()
    end = lines.index("---", 1)
    fields: dict[str, str] = {}
    for line in lines[1:end]:
        key, _, value = line.partition(":")
        value = value.strip()
        fields[key.strip()] = json.loads(value) if value.startswith('"') else value
    return fields


def _section(text: str, heading: str) -> str:
    body = text.split(heading, 1)[1]
    return re.split(r"\n#{2,3} ", body, maxsplit=1)[0]


def _inline_commands(text: str) -> list[str]:
    return [span for span in re.findall(r"`([^`\n]+)`", text) if span.startswith("abr ")]


def _block_commands(text: str) -> list[str]:
    commands = []
    for block in re.findall(r"```[a-z]*\n(.*?)```", text, flags=re.S):
        commands += [line.strip() for line in block.splitlines() if line.strip().startswith("abr ")]
    return commands


def _concrete(command: str) -> list[str] | None:
    """Turns a command as the skill writes it into arguments that argparse can take, or None for a pattern."""
    if "..." in command or "<command>" in command:
        return None
    command = command.split(" | ", 1)[0]
    command = re.sub(r"\[([^\]]*)\]", r"\1", command)
    command = re.sub(r"(--[a-z-]+) ([a-z_]+)(?:\|[a-z_]+)+", r"\1 \2", command)
    command = re.sub(r"<([^>]+)>", lambda match: PLACEHOLDER_VALUES.get(match.group(1), "x"), command)
    return shlex.split(command)[1:]


def _leaf_parser(parser: argparse.ArgumentParser, arguments: list[str]) -> argparse.ArgumentParser:
    position = 0
    while position < len(arguments):
        token = arguments[position]
        if token in GLOBAL_OPTIONS_WITH_VALUE:
            position += 2
            continue
        subparsers = next(
            (action for action in parser._actions if isinstance(action, argparse._SubParsersAction)), None
        )
        if subparsers is None or token not in subparsers.choices:
            break
        parser = subparsers.choices[token]
        position += 1
    return parser


def _function_of(arguments: list[str]) -> str:
    help_text = _leaf_parser(build_parser(), arguments).format_help()
    match = re.search(r"Permission: ([a-z_]+\.[a-z_]+)", help_text)
    if match is None:
        raise AssertionError(f"abr {' '.join(arguments)}: its help names no permission")
    return match.group(1)


class AgentSkillTests(unittest.TestCase):
    def setUp(self) -> None:
        self.skill = SKILL_FILE.read_text(encoding="utf-8")
        self.reference = REFERENCE_FILE.read_text(encoding="utf-8")

    def test_frontmatter_follows_the_agent_skills_format(self) -> None:
        fields = _frontmatter(self.skill)

        self.assertEqual(fields["name"], SKILL_DIR.name)
        self.assertRegex(fields["name"], r"^[a-z0-9]+(-[a-z0-9]+)*$")
        self.assertLessEqual(len(fields["name"]), 64)
        self.assertTrue(fields["description"])
        self.assertLessEqual(len(fields["description"]), 1024)
        self.assertLessEqual(len(fields.get("compatibility", "")), 500)

    def test_every_named_command_parses(self) -> None:
        parser = build_parser()
        commands = _inline_commands(self.skill) + _block_commands(self.skill) + _inline_commands(self.reference)
        self.assertGreater(len(commands), 30)
        for command in commands:
            arguments = _concrete(command)
            if arguments is None:
                continue
            with self.subTest(command=command):
                try:
                    parser.parse_args(arguments)
                except SystemExit as error:
                    self.fail(f"{command!r} does not parse (exit {error.code})")

    def test_read_commands_run_read_functions_only(self) -> None:
        commands = ["abr auth whoami"] + _block_commands(self.skill) + _inline_commands(self.reference)
        for command in commands:
            arguments = _concrete(command)
            if arguments is None:
                continue
            with self.subTest(command=command):
                function_id = _function_of(arguments)
                self.assertEqual(rbac.FUNCTIONS_BY_ID[function_id].category, rbac.READ, function_id)

    def test_commands_on_request_run_operate_functions(self) -> None:
        commands = re.findall(r"^- `(abr [^`]+)`", _section(self.skill, OPERATE_HEADING), flags=re.M)
        self.assertEqual(len(commands), 6)
        for command in commands:
            with self.subTest(command=command):
                function_id = _function_of(_concrete(command))
                self.assertEqual(rbac.FUNCTIONS_BY_ID[function_id].category, rbac.OPERATE, function_id)


if __name__ == "__main__":
    unittest.main()
