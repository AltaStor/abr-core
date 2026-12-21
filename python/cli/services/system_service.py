# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import base64
import io
import json
import os
import tempfile
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from python.cli.core.logger_conf import COMPONENT_LOG_FILENAMES, _resolve_log_dir
from python.cli.core.logger_conf import is_worth_collecting as _is_worth_collecting
from python.cli.core.logger_conf import redact_log_bytes as _redact_log_bytes

from ..cli_context import CliContext
from ..errors import CliStructuredError
from ..exit_codes import GENERAL_ERROR
from .server_defaults_template import render_recovered_server_defaults

def _default_support_bundle_filename() -> str:
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return f"support-bundle-{timestamp}.zip"


def _is_writable_dir(directory: Path) -> bool:
    try:
        probe = directory / f".abr-write-test-{os.getpid()}"
        probe.touch()
        probe.unlink()
        return True
    except OSError:
        return False


def _default_support_bundle_destination() -> Path:
    candidates: list[Path] = []
    try:
        candidates.append(Path.cwd())
    except OSError:
        pass

    home = os.path.expanduser("~")
    if home and home != "~":
        candidates.append(Path(home))

    for directory in candidates:
        if _is_writable_dir(directory):
            return directory / _default_support_bundle_filename()

    return Path(tempfile.gettempdir()) / _default_support_bundle_filename()


def _find_local_cli_logs() -> list[Path]:
    log_dir = Path(_resolve_log_dir("cli"))
    pattern = COMPONENT_LOG_FILENAMES["cli"] + "*"
    try:
        return sorted(p for p in log_dir.glob(pattern) if p.is_file() and _is_worth_collecting(p))
    except OSError:
        return []


def _add_local_cli_logs(entries: dict[str, bytes], manifest: dict, log_files: list[Path]) -> bool:
    changed = False

    for log_file in log_files:
        try:
            content = _redact_log_bytes(log_file.read_bytes())
        except OSError:
            continue

        if entries.get(f"logs/cli/{log_file.name}") == content:
            continue

        arcname = f"logs/cli-local/{log_file.name}"
        entries[arcname] = content
        manifest["files"].append(arcname)
        changed = True

    return changed


def _merge_local_diagnostics_into_bundle(
    archive_bytes: bytes, manifest: dict
) -> tuple[bytes, dict]:
    log_files = _find_local_cli_logs()
    if not log_files:
        return archive_bytes, manifest

    try:
        with zipfile.ZipFile(io.BytesIO(archive_bytes)) as src:
            entries = {name: src.read(name) for name in src.namelist() if name != "manifest.json"}
    except (zipfile.BadZipFile, OSError) as exc:
        degraded = dict(manifest)
        degraded["warnings"] = [
            *manifest.get("warnings", []),
            f"Could not merge this machine's CLI logs into the bundle: {exc}",
        ]
        return archive_bytes, degraded

    merged_manifest = dict(manifest)
    merged_manifest["files"] = list(manifest.get("files", []))
    merged_manifest["warnings"] = list(manifest.get("warnings", []))

    if not _add_local_cli_logs(entries, merged_manifest, log_files):
        return archive_bytes, manifest

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, mode="w", compression=zipfile.ZIP_DEFLATED) as out:
        for arcname, content in entries.items():
            out.writestr(arcname, content)
        out.writestr(
            "manifest.json", json.dumps(merged_manifest, indent=2, sort_keys=True, default=str)
        )

    return buffer.getvalue(), merged_manifest


def _write_archive(destination: Path, archive_bytes: bytes, *, what: str) -> None:
    try:
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(archive_bytes)
    except OSError as exc:
        raise CliStructuredError(
            code="write_failed",
            message=f"Cannot write the {what} to {destination}: {exc.strerror or exc}",
            exit_code=GENERAL_ERROR,
        ) from exc


class SystemService:
    def __init__(self, context: CliContext) -> None:
        self.context = context

    def get_support_bundle(self, *, file: str | None) -> dict[str, Any]:
        result = self.context.api_client.post("api/v1/system/support-bundle")

        archive_bytes = base64.b64decode(result["archive_base64"])
        archive_bytes, manifest = _merge_local_diagnostics_into_bundle(
            archive_bytes, result.get("manifest", {})
        )

        destination = Path(file) if file else _default_support_bundle_destination()
        _write_archive(destination, archive_bytes, what="support bundle")

        return {
            "file": str(destination.resolve()),
            "size_bytes": len(archive_bytes),
            "manifest": manifest,
        }

    def export_catalog(self, *, file: str, password: str) -> dict[str, Any]:
        result = self.context.api_client.post(
            "api/v1/system/catalog-snapshot", json={"password": password}
        )

        destination = Path(file)
        _write_archive(
            destination, base64.b64decode(result["archive_base64"]), what="catalog export"
        )

        return {"file": str(destination), "manifest": result.get("manifest", {})}

    def export_catalog_to_repository(self, *, repo: str | None, repo_id: str | None, password: str) -> dict[str, Any]:
        body: dict[str, Any] = {"password": password}
        body.update({"repo": repo} if repo else {"repo_id": repo_id})
        return self.context.api_client.post("api/v1/system/catalog-snapshot", json=body)

    def import_catalog_from_repository(
        self,
        *,
        repo: str | None,
        repo_id: str | None,
        password: str,
        which: str = "current",
        from_server: str | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"password": password, "which": which}
        body.update({"repo": repo} if repo else {"repo_id": repo_id})
        if from_server:
            body["from_server"] = from_server
        return self.context.api_client.post("api/v1/system/catalog-restore", json=body)

    def import_catalog(self, *, file: str, password: str) -> dict[str, Any]:
        archive_base64 = base64.b64encode(Path(file).read_bytes()).decode("ascii")

        result = self.context.api_client.post(
            "api/v1/system/catalog-restore",
            json={"password": password, "archive_base64": archive_base64},
        )
        configuration = (
            result.get("configuration") if isinstance(result, dict) else None
        )

        if configuration:
            recovered_path = write_beside(
                Path(file).with_name(Path(file).name + "-default.env"),
                render_recovered_server_defaults(configuration),
            )
            result = {**result, "recovered_configuration_file": str(recovered_path)}

        return result


def write_beside(wanted: Path, text: str) -> Path:
    for number in range(1, 1000):
        path = wanted if number == 1 else wanted.with_name(f"{wanted.stem}-{number}{wanted.suffix}")
        try:
            descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            continue
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(text)
        return path
    raise FileExistsError(f"No free file name beside {wanted}")
