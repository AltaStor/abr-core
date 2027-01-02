# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import io
import json
import unittest
from contextlib import redirect_stderr, redirect_stdout
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

from python.cli.cli_context import CliContext
from python.cli.cli_output_renderer import CliOutputRenderer
from python.cli.errors import CliStructuredError
from python.cli.exit_codes import INVALID_STATE
from python.cli.parsing.parser_builder import AltaStorParserBuilder
from python.cli.services.restore_service import RestoreService

START = [
    "restore", "start", "--restore-point", "rp-1", "--new-name", "web-01-moved",
    "--target-inventory", "pve-lab", "--target-host", "pve-1", "--datastore", "local-lvm",
]  # fmt: skip
CONTEXT = ["restore", "context", "--restore-point", "rp-1"]
REPORT = {
    "allowed": True,
    "needs_confirmation": True,
    "disk_only_possible": True,
    "refusals": [],
    "warnings": [{"code": "windows_activation", "text": "Windows may ask for its activation again"}],
    "not_carried": [{"code": "cd_media", "text": "The CD in the drive"}],
    "conversion": {
        "source_platform": "vsphere",
        "target_platform": "proxmox-ve",
        "mode": "adapt",
        "network": "keep",
        "preserve_mac_addresses": False,
        "remove_tools": True,
        "install_tools": True,
        "wait_for_first_boot": False,
        "disk_controller": "virtio-scsi",
        "adapter_model": "virtio",
    },
    "target_vm": {
        "firmware": "efi",
        "secure_boot": True,
        "tpm": False,
        "sockets": 1,
        "cores_per_socket": 4,
        "memory_mb": 8192,
        "disks": [{"label": "Hard disk 1", "capacity_bytes": 80 << 30, "boot": True, "target_datastore": "local-lvm"}],
        "adapters": [{"label": "Network adapter 1", "target_network": "vmbr0", "mac_address": None, "vlan": 12}],
    },
}
REFUSED = {
    **REPORT,
    "allowed": False,
    "refusals": [{"code": "shielded_vm", "text": "The VM is shielded"}],
}
STARTED = {"restore_session_id": "s-1", "status": "started"}


class Server:
    """Answers the CLI's requests and keeps them."""

    def __init__(self, report: dict[str, Any]) -> None:
        self.report = report
        # Answers that come before it
        self.reports: list[dict[str, Any]] = []
        self.posted: list[tuple[str, dict[str, Any]]] = []
        self.asked: list[tuple[str, Any]] = []
        self.context: dict[str, Any] = {"targets": {}, "conversion": None}

    def post(self, path: str, json: Any = None, **_: Any) -> dict[str, Any]:
        self.posted.append((path.rsplit("/", 1)[-1], dict(json, conversion=dict(json.get("conversion") or {}))))
        if not path.endswith("preflight"):
            return STARTED
        return self.reports.pop(0) if self.reports else self.report

    def get(self, path: str, params: Any = None, **_: Any) -> dict[str, Any]:
        self.asked.append((path, params))
        if path.endswith("inventories"):
            return {"items": [{"id": "inv-7", "name": "pve-lab"}]}
        return self.context


class ConversionCase(unittest.TestCase):
    def setUp(self) -> None:
        self.parser = AltaStorParserBuilder().build()
        self.server = Server(REPORT)

    def run_command(self, *argv: str, output: str = "table", answer: str | None = None) -> tuple[int, str, str]:
        """The exit code, the output and what went beside it. answer None is a run without a terminal."""
        args = self.parser.parse_args(["--output", output, *argv])
        context = CliContext(
            base_url="http://example.test", output=output, api_client=self.server, output_renderer=CliOutputRenderer()
        )
        args.context = context
        out, err = io.StringIO(), io.StringIO()
        terminal = SimpleNamespace(isatty=lambda: answer is not None, readline=lambda: f"{answer}\n")
        dependencies = SimpleNamespace(context=context, restore=RestoreService(context))
        with (
            patch("python.cli.commands.restore_commands.CommandDependencies", return_value=dependencies),
            patch("python.cli.commands.restore_commands.sys.stdin", terminal),
            patch("builtins.input", lambda *_: answer or ""),
            redirect_stdout(out),
            redirect_stderr(err),
        ):
            code = args.handler(args)
        return code, out.getvalue(), err.getvalue()


class OptionTests(ConversionCase):
    def payload(self, *extra: str) -> dict[str, Any]:
        context = CliContext(
            base_url="http://example.test", output="json", api_client=None, output_renderer=CliOutputRenderer()
        )
        return RestoreService(context).build_start_payload(self.parser.parse_args([*START, *extra]))

    def test_convert_alone_takes_the_defaults_of_the_server(self) -> None:
        payload = self.payload("--convert")

        self.assertEqual(payload["conversion"], {"mode": "adapt"})
        self.assertNotIn("preserve_mac_addresses", payload)

    def test_each_option_gives_its_choice(self) -> None:
        chosen = self.payload(
            "--convert", "adapt", "--guest-network", "dhcp", "--keep-old-tools", "--no-new-tools", "--wait-first-boot",
            "--power-on", "--disk-controller", "sata", "--adapter-model", "e1000e", "--nic-vlan", "net0=12",
        )["conversion"]  # fmt: skip

        self.assertEqual(
            chosen,
            {
                "mode": "adapt",
                "network": "dhcp",
                "remove_tools": False,
                "install_tools": False,
                "wait_for_first_boot": True,
                "disk_controller": "sata",
                "adapter_model": "e1000e",
                "adapter_vlans": ["net0=12"],
            },
        )
        self.assertEqual(self.payload("--convert", "disk-only")["conversion"], {"mode": "disk_only"})

    def test_new_and_kept_mac_addresses_are_both_a_choice(self) -> None:
        self.assertIs(self.payload("--convert", "--new-mac")["preserve_mac_addresses"], False)
        self.assertIs(self.payload("--convert", "--preserve-mac")["preserve_mac_addresses"], True)
        with self.assertRaises(SystemExit), redirect_stderr(io.StringIO()):
            self.parser.parse_args([*START, "--new-mac", "--preserve-mac"])

    def test_the_options_are_for_another_platform_alone(self) -> None:
        for option in (
            ["--guest-network", "dhcp"],
            ["--no-new-tools"],
            ["--nic-vlan", "net0=12"],
            ["--dry-run"],
            ["--yes"],
        ):
            with self.subTest(option=option[0]), self.assertRaisesRegex(ValueError, f"{option[0]}: only for a restore"):
                self.payload(*option)

    def test_an_in_place_restore_stays_on_its_platform(self) -> None:
        args = self.parser.parse_args(
            ["restore", "start", "--restore-point", "rp-1", "--in-place", "--force", "--convert"]
        )
        with self.assertRaisesRegex(ValueError, "cannot be combined with --in-place"):
            RestoreService(SimpleNamespace()).build_start_payload(args)


class StartTests(ConversionCase):
    def steps(self) -> list[str]:
        return [name for name, _ in self.server.posted]

    def test_a_dry_run_shows_the_report_and_starts_nothing(self) -> None:
        code, out, _ = self.run_command(*START, "--convert", "--dry-run")

        self.assertEqual((code, self.steps()), (0, ["preflight"]))
        for line in (
            "Restore from vsphere to proxmox-ve",
            "  Guest network: keep",
            "  Remove the old tools: yes",
            "  EFI, Secure Boot, 4 vCPU, 8.0 GB of memory",
            "  Hard disk 1: 80.0 GB on local-lvm, boot disk",
            "  Network adapter 1: vmbr0, MAC address new, VLAN 12",
            "  - Windows may ask for its activation again",
            "  - The CD in the drive",
        ):
            self.assertIn(line, out.splitlines())

    def test_a_dry_run_as_json_is_the_report_itself(self) -> None:
        self.server.report = REFUSED
        code, out, _ = self.run_command(*START, "--convert", "--dry-run", output="json")

        self.assertEqual((code, json.loads(out)), (INVALID_STATE, REFUSED))

    def test_the_restore_starts_once_the_user_accepts_the_warnings(self) -> None:
        code, out, err = self.run_command(*START, "--convert", answer="y")

        self.assertEqual((code, self.steps()), (0, ["preflight", "start"]))
        self.assertIs(self.server.posted[-1][1]["conversion"]["accept_warnings"], True)
        self.assertIn("Windows may ask for its activation again", err)
        self.assertNotIn("Windows may ask", out)

    def test_another_answer_starts_nothing(self) -> None:
        for answer in ("n", "", None):
            with self.subTest(answer=answer):
                self.server.posted.clear()
                with self.assertRaises(CliStructuredError) as caught:
                    self.run_command(*START, "--convert", answer=answer)
                self.assertEqual(caught.exception.code, "confirmation_required" if answer is None else "cancelled")
                self.assertEqual(self.steps(), ["preflight"])

    def test_yes_accepts_the_warnings_without_asking(self) -> None:
        code, _, _ = self.run_command(*START, "--convert", "--yes")

        self.assertEqual((code, self.steps()), (0, ["preflight", "start"]))
        self.assertIs(self.server.posted[-1][1]["conversion"]["accept_warnings"], True)

    def test_yes_does_not_start_a_refused_restore(self) -> None:
        self.server.report = REFUSED
        with self.assertRaises(CliStructuredError) as caught:
            self.run_command(*START, "--convert", "--yes")

        self.assertEqual((caught.exception.code, self.steps()), ("conversion_refused", ["preflight"]))

    def test_it_waits_until_the_server_has_read_the_guest(self) -> None:
        inspection = {"state": "running", "session_id": "i-1", "message": None}
        refusal = {"code": "guest_inspection_running", "text": "The guest is still being read"}
        reading = {**REPORT, "allowed": False, "refusals": [refusal], "guest": {"inspection": inspection}}
        guest = {"name": "Windows Server 2025 Standard", "family": "windows", "inspected": True, "version": "26100"}
        guest.update(architecture="x86_64", inspection={**inspection, "state": "done"})
        self.server.reports = [reading, reading, {**REPORT, "guest": guest}]
        with patch("python.cli.commands.restore_commands.time.sleep") as pause:
            code, out, err = self.run_command(*START, "--convert", "--dry-run")

        self.assertEqual((code, self.steps(), pause.call_count), (0, ["preflight"] * 3, 2))
        self.assertEqual(err.splitlines(), ["Reading the guest from the restore point, session i-1"])
        self.assertIn("  Windows Server 2025 Standard, build 26100, x86_64", out.splitlines())

    def test_a_refused_restore_is_not_offered(self) -> None:
        self.server.report = REFUSED
        with self.assertRaises(CliStructuredError) as caught:
            self.run_command(*START, "--convert", answer="y")

        self.assertEqual((caught.exception.code, self.steps()), ("conversion_refused", ["preflight"]))
        self.assertIn("The VM is shielded", caught.exception.message)

    def test_a_restore_to_the_same_platform_asks_for_no_report(self) -> None:
        self.run_command(*START)

        self.assertEqual(self.steps(), ["start"])


class ContextTests(ConversionCase):
    def test_the_inventory_is_given_by_name(self) -> None:
        self.run_command(*CONTEXT, "--target-inventory", "PVE-lab")

        self.assertEqual(self.server.asked[-1][1], {"restore_point_id": "rp-1", "target_inventory_id": "inv-7"})
        with self.assertRaisesRegex(ValueError, "No inventory is named 'other'"):
            self.run_command(*CONTEXT, "--target-inventory", "other")

    def test_the_choices_for_another_platform_are_shown(self) -> None:
        self.server.context["conversion"] = {
            "source_platform": "vsphere",
            "target_platform": "proxmox-ve",
            "disk_controllers": [{"id": "virtio-scsi"}, {"id": "sata"}],
            "adapter_models": [{"id": "virtio"}],
            "supports_adapter_vlans": True,
            "refusals": [{"text": "The VM is shielded"}],
        }
        self.server.context["capabilities"] = {"supports_preserve_mac": True, "preserve_mac_unavailable_reason": None}
        _, out, _ = self.run_command(*CONTEXT, "--target-inventory-id", "inv-7")

        self.assertIn("--disk-controller: virtio-scsi, sata", out)
        self.assertIn("--nic-vlan: possible", out)
        self.assertIn("--preserve-mac: possible", out)
        self.assertIn("Refused: The VM is shielded", out)

    def test_the_inventories_of_other_platforms_are_named(self) -> None:
        self.server.context["targets"] = {"other_platform_inventories": [{"name": "pve-lab", "type": "proxmox-ve"}]}
        _, out, _ = self.run_command(*CONTEXT)

        self.assertIn("with restore start --convert: pve-lab (proxmox-ve)", out)


if __name__ == "__main__":
    unittest.main()
