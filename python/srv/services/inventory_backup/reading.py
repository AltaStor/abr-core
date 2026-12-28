# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""Reading inventory backups where they are stored, without a node: listing, opening, verifying, extracting, comparing,
and the restore guide each platform writes from a backup.

Listing needs no secret, since the envelope is in clear: it goes over the folder of inventory backups of every
repository, or of the one named, and reads the envelope of each backup, which is kept in memory once read because an
object never changes.
Opening takes the password of the job that made the backup or its recovery key.
Without either, the server tries the passwords of its own inventory-backup jobs of the same inventory, so an
administrator of the server that made the backup does not type them again.
A comparison of two backups lists the files added, removed and changed; for a file that holds secrets it says only
that it changed, and for other text files it gives the lines that changed.
Every secret and every file's content stays out of the logs.
"""

from __future__ import annotations

import contextlib
import difflib
import json
import os
import shutil
import tempfile
import threading
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterator

from python.srv.core.mongo_db_wrapper import HYPERVISORS, REPOSITORIES, catalog_records
from python.srv.core.storage_tool import (
    MetadataNotFound,
    StorageToolError,
    inventory_backup_folder,
    is_abr_repository,
    is_s3_repository,
    load_metadata_to_file,
)
from python.srv.services.api_errors import ApiError, api_error
from python.srv.services.share_mount import mount_id

from . import envelope as envelopes
from . import sealing, service, store
from .archive import ArchiveError, Extraction, Item, Manifest, check_member_path
from .envelope import EnvelopeError, parse_object_name
from .guide import GuideError, GuideSource, render_text
from .job_settings import is_inventory_backup_job, settings_of
from .provider import InventoryBackupProvider, NoProvider, provider_for
from .sealing import SealError, WrongSecretError

LOAD_TIMEOUT_SECONDS = 900
ENVELOPE_CACHE_SIZE = 4096
# Files larger than this are compared by their checksums only
DIFF_FILE_LIMIT = 1 << 20
DIFF_LINES_PER_FILE = 400
DIFF_LINES_TOTAL = 5000
DIFF_LINE_CHARS = 400
# The largest file a guide reads, such as a node's report
GUIDE_FILE_LIMIT = 16 << 20
DAMAGE = (SealError, ArchiveError, EnvelopeError)

_ENVELOPES: OrderedDict[tuple[str, str], dict[str, Any]] = OrderedDict()
_ENVELOPES_LOCK = threading.Lock()


@dataclass
class Opened:
    """A backup opened in a private folder, and what opened it."""

    repository: dict[str, Any]
    name: str
    backup: service.OpenedBackup
    provider: InventoryBackupProvider
    # password or recovery_key when the caller gave the secret, job_password when one of the server's jobs had it
    opened_with: str


@dataclass
class Export:
    """A download made ready: the tar in clear in a private folder, which the caller removes once it is sent."""

    folder: Path
    path: Path
    filename: str
    extraction: Extraction


# ---- where the backups are ------------------------------------------------------------------------------------


def _time_of(compact: str) -> str:
    """20261215T123000Z as 2026-12-15T12:30:00Z."""
    return f"{compact[0:4]}-{compact[4:6]}-{compact[6:8]}T{compact[9:11]}:{compact[11:13]}:{compact[13:15]}Z"


def checked_name(name: Any) -> str:
    """The name of an inventory backup without .abrm; 422 for any other name."""
    text = str(name or "").strip().removesuffix(".abrm")
    if parse_object_name(text) is None:
        raise api_error(
            422,
            "invalid_argument",
            f"{text!r} is not the name of an inventory backup, which is "
            "abr-inventory-<inventory ID>-<UTC time>-job-<job ID>",
        )
    return text


def repository_by_id(repository_id: str) -> dict[str, Any]:
    from python.srv.services.engine import repository_records

    return repository_records.stored_repository(record_id=str(repository_id or "").strip() or None)


def _repositories(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """The repository the request names, or every repository that can hold inventory backups."""
    from python.srv.services.engine import repository_records

    name, record_id = str(payload.get("repo") or "").strip(), str(payload.get("repo_id") or "").strip()
    if name or record_id:
        return [repository_records.stored_repository(name=name or None, record_id=record_id or None)]
    chosen = [dict(record) for record in catalog_records(REPOSITORIES) if is_abr_repository(record)]
    return sorted(chosen, key=lambda record: str(record.get("name") or "").lower())


def _inventory_filter(payload: dict[str, Any]) -> str | None:
    """The inventory ID to list the backups of: one of the catalog by name, or any ID, so that the backups of an
    inventory the catalog no longer holds can be listed too."""
    from python.srv.services.engine import inventory_records

    name, record_id = str(payload.get("inventory") or "").strip(), str(payload.get("inventory_id") or "").strip()
    if name:
        return str(inventory_records.resolve_inventory(name=name, record_id=record_id or None)["id"])
    return record_id or None


def _load(repository: dict[str, Any], name: str, target: Path) -> None:
    try:
        load_metadata_to_file(
            repository, inventory_backup_folder(repository), name, target, timeout=LOAD_TIMEOUT_SECONDS
        )
    except MetadataNotFound as exc:
        raise api_error(
            404, "inventory_backup_not_found", f"Repository {repository.get('name')} holds no inventory backup {name}"
        ) from exc
    except StorageToolError as exc:
        raise api_error(
            502,
            "repository_unavailable",
            f"Inventory backup {name} cannot be read from repository {repository.get('name')}: {exc}",
        ) from exc


def read_envelope(repository: dict[str, Any], name: str) -> dict[str, Any]:
    """The envelope of a stored backup, read once and then kept, since a stored object never changes."""
    key = (str(repository.get("id") or ""), name)
    with _ENVELOPES_LOCK:
        if key in _ENVELOPES:
            _ENVELOPES.move_to_end(key)
            return dict(_ENVELOPES[key])
    with tempfile.TemporaryDirectory(prefix="abr-inventory-envelope-") as folder:
        path = Path(folder) / "object.abrm"
        _load(repository, name, path)
        try:
            document = envelopes.read_envelope(path)
        except EnvelopeError as exc:
            raise api_error(422, "invalid_inventory_backup", f"Inventory backup {name} cannot be read: {exc}") from exc
    with _ENVELOPES_LOCK:
        _ENVELOPES[key] = document
        while len(_ENVELOPES) > ENVELOPE_CACHE_SIZE:
            _ENVELOPES.popitem(last=False)
    return dict(document)


def forget_envelopes() -> None:
    with _ENVELOPES_LOCK:
        _ENVELOPES.clear()


def _reference(repository: dict[str, Any], name: str) -> dict[str, Any]:
    """Where a backup is and what its name says: the inventory and the time."""
    inventory_id, compact = parse_object_name(name)
    known = HYPERVISORS.get(inventory_id)
    return {
        "repository_id": str(repository.get("id") or ""),
        "repository_name": repository.get("name"),
        "name": name,
        "location": store.location(repository, name),
        "inventory_id": inventory_id,
        "inventory_name": known.get("name") if isinstance(known, dict) else None,
        "inventory_in_catalog": isinstance(known, dict),
        "created_at": _time_of(compact),
    }


def _envelope_view(document: dict[str, Any]) -> dict[str, Any]:
    """What the envelope says, without the key slots themselves: only which secrets open the backup."""
    from python.srv.services import server_identity

    kinds = sealing.slot_types(envelopes.slots_of(document))
    return {
        "inventory_name": document.get("inventory_name"),
        "platform": document.get("platform"),
        "platform_version": document.get("platform_version"),
        "product_version": document.get("product_version"),
        "server_id": document.get("server_id"),
        "this_server": bool(document.get("server_id")) and document.get("server_id") == server_identity.server_id(),
        "cluster_name": document.get("cluster_name"),
        "node_names": list(document.get("node_names") or []),
        "parts": list(document.get("parts") or []),
        "counts": dict(document.get("counts") or {}),
        "sizes": dict(document.get("sizes") or {}),
        "partial": bool(document.get("partial")),
        "opens_with": ["recovery_key" if kind == "recovery" else kind for kind in kinds],
    }


def describe(repository: dict[str, Any], name: str, *, details: bool = True, strict: bool = False) -> dict[str, Any]:
    """A stored backup as the listing shows it; with details, what its envelope says.

    An envelope that cannot be read is an error with strict, and otherwise the reason in the item's error.
    """
    item = _reference(repository, name)
    if not details:
        return item
    try:
        view = _envelope_view(read_envelope(repository, name))
    except (ApiError, EnvelopeError) as exc:
        if strict:
            raise
        item["error"] = getattr(exc, "message", str(exc))
        return item
    # The name the inventory had when the backup was made; the catalog's current name stays beside it
    item["catalog_inventory_name"] = item["inventory_name"]
    item.update(view)
    return item


def _start_opening(repository: dict[str, Any]) -> Any:
    from python.srv.services.engine import repository_storage

    path = str(repository.get("path") or "")
    if not path or is_s3_repository(repository):
        return None
    folder = Path(inventory_backup_folder(repository))
    return repository_storage.start_reading(
        "inventory-backups", str(repository.get("id") or ""), path, mount_id(path), lambda: (os.statvfs(path), folder.is_dir())
    )


def list_backups(payload: dict[str, Any]) -> dict[str, Any]:
    """The inventory backups in the repositories, newest first, with the outcome of listing each repository."""
    from python.srv.services.engine import repository_storage

    inventory_id = _inventory_filter(payload)
    details = payload.get("details") is not False
    items: list[dict[str, Any]] = []
    repositories: list[dict[str, Any]] = []
    chosen = [(repository, _start_opening(repository)) for repository in _repositories(payload)]
    for repository, folder in chosen:
        entry = {"id": str(repository.get("id") or ""), "name": repository.get("name")}
        try:
            if folder is not None:
                folder.wait()
            names = store.stored_names(repository, inventory_id)
        except (StorageToolError, repository_storage.StorageNotAnswering) as exc:
            repositories.append({**entry, "status": "unavailable", "error": str(exc)})
            continue
        repositories.append({**entry, "status": "ok", "backups": len(names)})
        items.extend(describe(repository, name, details=details) for name, _, _ in names)
    # Newest first; the copies of one backup in the order of their repositories' names
    items.sort(key=lambda item: str(item.get("repository_name") or "").lower())
    items.sort(key=lambda item: item["created_at"], reverse=True)
    return {"items": items, "repositories": repositories}


def show_backup(repository_id: str, name: str) -> dict[str, Any]:
    return describe(repository_by_id(repository_id), checked_name(name), strict=True)


# ---- opening -------------------------------------------------------------------------------------------------


def _inventory_backup_jobs(inventory_id: str) -> list[dict[str, Any]]:
    """This server's inventory-backup jobs of the inventory."""
    from python.srv.services.engine import job_records

    return [
        job
        for job in job_records.normalized_job_records()
        if is_inventory_backup_job(job) and str(job.get("inventory_id") or "") == inventory_id
    ]


def _job_passwords(inventory_id: str) -> list[str]:
    """The passwords of this server's inventory-backup jobs of the inventory, each once."""
    from python.srv.core.credential_encryption import is_encrypted

    found: list[str] = []
    for job in _inventory_backup_jobs(inventory_id):
        password = str(settings_of(job).get("encryption_key") or "")
        if password and not is_encrypted(password) and password not in found:
            found.append(password)
    return found


def open_stored(
    repository: dict[str, Any], name: str, payload: dict[str, Any], folder: Path, *, check: bool = False
) -> Opened:
    """Load a backup into folder and open it with the secret of the request, or with the passwords of the server's
    jobs of its inventory.

    Raises ApiError when it cannot be loaded or opened, and SealError, ArchiveError or EnvelopeError when it is
    damaged, for the caller to report as it needs.
    """
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = folder / "object.abrm"
    _load(repository, name, path)
    try:
        document = envelopes.read_envelope(path)
        provider = provider_for(str(document["platform"]))
    except EnvelopeError as exc:
        raise api_error(422, "invalid_inventory_backup", f"Inventory backup {name} cannot be read: {exc}") from exc
    except NoProvider as exc:
        raise api_error(422, "invalid_inventory_backup", f"Inventory backup {name} cannot be opened: {exc}") from exc
    given = payload.get("password")
    if given is not None and not isinstance(given, str):
        raise api_error(422, "invalid_argument", "password is the password of the backup's job or its recovery key")
    if given:
        candidates = [(given, "recovery_key" if sealing.looks_like_recovery_key(given) else "password")]
    else:
        candidates = [(password, "job_password") for password in _job_passwords(str(document["inventory_id"]))]
    if not candidates:
        raise api_error(
            422,
            "password_required",
            f"Inventory backup {name} needs the password of the job that made it, or its recovery key: no "
            "inventory-backup job of this server backs up its inventory",
        )
    reason = ""
    for secret, how in candidates:
        try:
            opened = service.open_backup(path, secret, provider, folder / "open", check=check)
        except WrongSecretError as exc:
            reason = str(exc)
            continue
        return Opened(repository, name, opened, provider, how)
    if given:
        raise api_error(422, "wrong_password", f"Inventory backup {name} cannot be opened: {reason}")
    raise api_error(
        422,
        "wrong_password",
        f"No password of this server's inventory-backup jobs opens inventory backup {name}: give the password it was "
        "made with, or its recovery key",
    )


@contextlib.contextmanager
def _workspace() -> Iterator[Path]:
    """A private folder for the objects and archives a request reads, removed afterwards whatever happens."""
    with tempfile.TemporaryDirectory(prefix="abr-inventory-read-") as folder:
        yield Path(folder)


def _damaged(name: str, exc: Exception) -> ApiError:
    return api_error(422, "inventory_backup_damaged", f"Inventory backup {name} is damaged: {exc}")


def _counts(manifest: Manifest) -> dict[str, Any]:
    files = [item for item in manifest.items if item.type == "file"]
    return {
        "files": len(files),
        "links": len(manifest.items) - len(files),
        "bytes": sum(item.size for item in files),
        "partial": bool(manifest.fields.get("partial")),
        "warnings": [str(line) for line in manifest.fields.get("warnings") or []],
    }


def verify_backup(repository_id: str, name: str, payload: dict[str, Any]) -> dict[str, Any]:
    """Open a backup and check every file against its manifest, then let the provider check its own parts.

    result is ok, problems when the provider found something wrong in an archive that is whole, or damaged.
    """
    repository, name = repository_by_id(repository_id), checked_name(name)
    answer = _reference(repository, name)
    with _workspace() as folder:
        try:
            opened = open_stored(repository, name, payload, folder, check=True)
        except DAMAGE as exc:
            return {**answer, "result": "damaged", "problems": [str(exc)]}
        backup = opened.backup
        return {
            **answer,
            "result": "problems" if backup.problems else "ok",
            "problems": list(backup.problems),
            "opened_with": opened.opened_with,
            **_counts(backup.manifest),
        }


def _item_view(item: Item, provider: InventoryBackupProvider) -> dict[str, Any]:
    return {**item.as_json(), "secret": provider.secret(item.path)}


def _selection(paths: Any, *manifests: Manifest) -> Callable[[str], bool] | None:
    """What a list of paths selects: each member it names and everything under it; None selects everything.

    422 for a path that is not a member's name or selects nothing in any of the manifests.
    """
    if paths in (None, "", []):
        return None
    if isinstance(paths, str):
        paths = [paths]
    if not isinstance(paths, list):
        raise api_error(422, "invalid_argument", "paths is a list of the members to take, as files lists them")
    wanted: list[str] = []
    for value in paths:
        text = str(value or "").strip().strip("/")
        try:
            wanted.append(check_member_path(text))
        except ArchiveError as exc:
            raise api_error(422, "invalid_argument", str(exc)) from exc

    def under(path: str, prefix: str) -> bool:
        return path == prefix or path.startswith(prefix + "/")

    def select(path: str) -> bool:
        return any(under(path, prefix) for prefix in wanted)

    members = [item.path for manifest in manifests for item in manifest.items]
    unmatched = [prefix for prefix in wanted if not any(under(path, prefix) for path in members)]
    if unmatched:
        raise api_error(422, "invalid_argument", "Nothing in the backup is under " + ", ".join(unmatched))
    return select


def list_files(repository_id: str, name: str, payload: dict[str, Any]) -> dict[str, Any]:
    """The members of a backup with their sizes, checksums, modes and owners, and what the manifest says beside them."""
    repository, name = repository_by_id(repository_id), checked_name(name)
    with _workspace() as folder:
        try:
            opened = open_stored(repository, name, payload, folder)
        except DAMAGE as exc:
            raise _damaged(name, exc) from exc
        manifest = opened.backup.manifest
        select = _selection(payload.get("paths"), manifest)
        items = [_item_view(item, opened.provider) for item in manifest.items if select is None or select(item.path)]
        return {
            **_reference(repository, name),
            "opened_with": opened.opened_with,
            **_counts(manifest),
            "manifest": {key: value for key, value in manifest.fields.items() if key != "warnings"},
            "items": items,
        }


def export_backup(repository_id: str, name: str, payload: dict[str, Any]) -> Export:
    """The selected members of a backup as a gzip-compressed tar in clear, in a private folder the caller removes."""
    repository, name = repository_by_id(repository_id), checked_name(name)
    folder = Path(tempfile.mkdtemp(prefix="abr-inventory-export-"))
    try:
        try:
            opened = open_stored(repository, name, payload, folder / "read")
        except DAMAGE as exc:
            raise _damaged(name, exc) from exc
        select = _selection(payload.get("paths"), opened.backup.manifest)
        target = folder / f"{name}.tar.gz"
        with target.open("xb") as out:
            try:
                extraction = opened.backup.archive.export(out, opened.backup.manifest, select=select)
            except DAMAGE as exc:
                raise _damaged(name, exc) from exc
        # Only the tar in clear stays while it is sent: the object and the sealed archive go now
        shutil.rmtree(folder / "read", ignore_errors=True)
        return Export(folder, target, target.name, extraction)
    except BaseException:
        shutil.rmtree(folder, ignore_errors=True)
        raise


# ---- comparing -----------------------------------------------------------------------------------------------


def _previous(repository: dict[str, Any], name: str) -> str:
    """The newest backup of the same inventory in the repository that is older than name."""
    inventory_id, compact = parse_object_name(name)
    try:
        names = store.stored_names(repository, inventory_id)
    except StorageToolError as exc:
        raise api_error(
            502, "repository_unavailable", f"Repository {repository.get('name')} cannot be listed: {exc}"
        ) from exc
    older = [entry[0] for entry in names if entry[2] < compact]
    if not older:
        raise api_error(
            422,
            "no_earlier_backup",
            f"Repository {repository.get('name')} holds no backup of this inventory older than {name}: name the "
            "backup to compare with",
        )
    return older[0]


def _mode_text(mode: int | None) -> str | None:
    return None if mode is None else f"{mode:04o}"


def _owner_text(item: Item) -> str | None:
    return None if item.uid is None and item.gid is None else f"{item.uid}:{item.gid}"


def _short(item: Item, secret: bool) -> dict[str, Any]:
    entry: dict[str, Any] = {"path": item.path, "type": item.type, "secret": secret}
    if not secret:
        entry.update({"size": item.size} if item.type == "file" else {"link": item.link})
    return entry


def _spread(value: Any) -> Any:
    """A JSON value with each text of several lines as a list of its lines, and JSON inside a text as a value."""
    if isinstance(value, dict):
        return {key: _spread(entry) for key, entry in value.items()}
    if isinstance(value, list):
        return [_spread(entry) for entry in value]
    if isinstance(value, str):
        if value[:1] in ("{", "["):
            with contextlib.suppress(ValueError):
                return _spread(json.loads(value))
        if "\n" in value.rstrip("\n"):
            return value.splitlines()
    return value


def _formatted_json(text: str) -> str | None:
    """JSON text laid out over many lines, its keys in order, or None when the text is not a JSON document."""
    if text.lstrip()[:1] not in ("{", "["):
        return None
    try:
        return json.dumps(_spread(json.loads(text)), indent=2, sort_keys=True, ensure_ascii=False)
    except (ValueError, RecursionError):
        return None


def _cut(line: str) -> str:
    more = len(line) - DIFF_LINE_CHARS
    return line if more <= 0 else f"{line[:DIFF_LINE_CHARS]} ... {more} more characters"


def _text_diff(path: str, before: bytes, after: bytes, limit: int) -> tuple[list[str] | None, str | None]:
    """The changed lines of a text member and what was done to show them; no lines for a binary one.

    JSON written as one long line is compared laid out over lines, and other long lines are cut.
    """
    try:
        old, new = before.decode("utf-8"), after.decode("utf-8")
    except UnicodeDecodeError:
        return None, "binary"
    if "\x00" in old or "\x00" in new:
        return None, "binary"
    notes: list[str] = []
    if any(len(line) > DIFF_LINE_CHARS for text in (old, new) for line in text.splitlines()):
        laid_out = _formatted_json(old), _formatted_json(new)
        if laid_out[0] is not None and laid_out[1] is not None:
            old, new = laid_out
            notes.append("JSON, compared laid out over lines")
    lines = list(
        difflib.unified_diff(old.splitlines(), new.splitlines(), fromfile=f"a/{path}", tofile=f"b/{path}", lineterm="")
    )
    if notes and not lines:
        notes.append("the same values in another order or layout")
    if len(lines) > limit:
        notes.append(f"cut at {limit} of {len(lines)} lines")
        lines = lines[:limit]
    if any(len(line) > DIFF_LINE_CHARS for line in lines):
        notes.append(f"long lines cut at {DIFF_LINE_CHARS} characters")
        lines = [_cut(line) for line in lines]
    return lines, "; ".join(notes) or None


def compare_manifests(
    older: Manifest,
    newer: Manifest,
    secret: Callable[[str], bool],
    select: Callable[[str], bool] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], int]:
    """Added, removed and changed members from older to newer, and how many are the same, of those select takes.

    A member that holds secrets is named with what changed about it, never with its sizes or content.
    """
    before, after = (
        {path: item for path, item in manifest.by_path.items() if select is None or select(path)}
        for manifest in (older, newer)
    )
    added = [_short(after[path], secret(path)) for path in sorted(after.keys() - before.keys())]
    removed = [_short(before[path], secret(path)) for path in sorted(before.keys() - after.keys())]
    changed: list[dict[str, Any]] = []
    common = sorted(before.keys() & after.keys())
    for path in common:
        one, two = before[path], after[path]
        what: list[str] = []
        if one.type != two.type:
            what.append("type")
        elif one.type == "link" and one.link != two.link:
            what.append("link")
        elif one.type == "file" and (one.sha256 != two.sha256 or one.size != two.size):
            what.append("content")
        if one.mode != two.mode:
            what.append("mode")
        if (one.uid, one.gid) != (two.uid, two.gid):
            what.append("owner")
        if not what:
            continue
        hidden = secret(path)
        entry: dict[str, Any] = {"path": path, "type": two.type, "secret": hidden, "what": what}
        if "mode" in what:
            entry.update(mode_from=_mode_text(one.mode), mode_to=_mode_text(two.mode))
        if "owner" in what:
            entry.update(owner_from=_owner_text(one), owner_to=_owner_text(two))
        if not hidden and "type" not in what:
            if two.type == "file":
                entry.update(size_from=one.size, size_to=two.size)
            elif "link" in what:
                entry.update(link_from=one.link, link_to=two.link)
        changed.append(entry)
    return added, removed, changed, len(common) - len(changed)


def _add_text_diffs(older: Opened, newer: Opened, changed: list[dict[str, Any]], *, each_run: bool) -> None:
    """The changed lines of the text files that hold no secrets, within the limits of a file and of the answer.

    each_run: also those of the files that change on every run, which are otherwise only noted as such.
    """
    wanted = set()
    for entry in changed:
        if entry["secret"] or entry["what"][:1] != ["content"] or entry["type"] != "file":
            continue
        if entry.get("each_run") and not each_run:
            entry["diff_note"] = "changes on every run, lines left out"
            continue
        wanted.add(entry["path"])
    if not wanted:
        return
    before = older.backup.archive.read_files(wanted, older.backup.manifest, limit=DIFF_FILE_LIMIT)
    after = newer.backup.archive.read_files(wanted, newer.backup.manifest, limit=DIFF_FILE_LIMIT)
    budget = DIFF_LINES_TOTAL
    for entry in changed:
        path = entry["path"]
        if path not in wanted:
            continue
        if path not in before or path not in after:
            entry["diff_note"] = f"larger than {DIFF_FILE_LIMIT} bytes, compared by checksum"
            continue
        if budget <= 0:
            entry["diff_note"] = "left out: the answer holds its most lines already"
            continue
        lines, note = _text_diff(path, before[path], after[path], min(DIFF_LINES_PER_FILE, budget))
        if lines is not None:
            entry["diff"] = lines
            budget -= len(lines)
        if note:
            entry["diff_note"] = note


def diff_backups(repository_id: str, name: str, payload: dict[str, Any]) -> dict[str, Any]:
    """Compare a backup with another, by default the one before it in the same repository, from the older to the
    newer; paths limits the comparison to the members they name and what is under them."""
    repository, name = repository_by_id(repository_id), checked_name(name)
    other_repository = (
        repository_by_id(payload["other_repository_id"]) if payload.get("other_repository_id") else repository
    )
    other = checked_name(payload["other"]) if payload.get("other") else _previous(repository, name)
    if other == name and str(other_repository.get("id")) == str(repository.get("id")):
        raise api_error(422, "invalid_argument", "A backup is compared with another backup, not with itself")
    other_payload = {"password": payload.get("other_password") or payload.get("password")}
    with _workspace() as folder:
        try:
            one = open_stored(repository, name, payload, folder / "one")
        except DAMAGE as exc:
            raise _damaged(name, exc) from exc
        try:
            two = open_stored(other_repository, other, other_payload, folder / "two")
        except DAMAGE as exc:
            raise _damaged(other, exc) from exc
        # From the older to the newer; of two copies of one time the backup asked about is the newer
        older, newer = sorted((two, one), key=lambda opened: parse_object_name(opened.name)[1])

        def secret(path: str) -> bool:
            return older.provider.secret(path) or newer.provider.secret(path)

        manifests = older.backup.manifest, newer.backup.manifest
        select = _selection(payload.get("paths"), *manifests)
        added, removed, changed, same = compare_manifests(*manifests, secret, select)
        for entry in changed:
            if newer.provider.changes_each_run(entry["path"]):
                entry["each_run"] = True
        if payload.get("content") is not False:
            try:
                _add_text_diffs(older, newer, changed, each_run=select is not None)
            except DAMAGE as exc:
                raise _damaged(name, exc) from exc
        return {
            "from": _reference(older.repository, older.name),
            "to": _reference(newer.repository, newer.name),
            "added": added,
            "removed": removed,
            "changed": changed,
            "unchanged": same,
        }


# ---- the restore guide ---------------------------------------------------------------------------------------


def guide_backup(repository_id: str, name: str, payload: dict[str, Any]) -> dict[str, Any]:
    """The restore guide for one failure, written by the platform's provider from the backup: as data and as text.

    payload names the failure and, where it needs them, the node and the member path. 422 when the platform has no
    guide for the failure or the backup does not hold what the payload names.
    """
    repository, name = repository_by_id(repository_id), checked_name(name)
    failure = str(payload.get("failure") or "").strip()
    reference = _reference(repository, name)
    with _workspace() as folder:
        try:
            opened = open_stored(repository, name, payload, folder)
        except DAMAGE as exc:
            raise _damaged(name, exc) from exc
        backup = opened.backup
        manifest = backup.manifest

        def read(paths: set[str]) -> dict[str, bytes]:
            return backup.archive.read_files(set(paths), manifest, limit=GUIDE_FILE_LIMIT)

        inventory_id = str(reference["inventory_id"])
        source = GuideSource(
            name=name,
            repository_name=str(repository.get("name") or ""),
            created_at=str(reference["created_at"]),
            # The name the catalog knows the inventory by now, which the guide's commands use
            inventory_name=reference["inventory_name"] or backup.envelope.get("inventory_name"),
            manifest=manifest,
            read=read,
            job_names=[str(job["name"]) for job in _inventory_backup_jobs(inventory_id) if job.get("name")],
        )
        options = {key: payload.get(key) for key in ("node", "path") if payload.get(key) is not None}
        try:
            guide = opened.provider.guide(source, failure, options)
        except GuideError as exc:
            raise api_error(422, "invalid_argument", str(exc)) from exc
        except DAMAGE as exc:
            raise _damaged(name, exc) from exc
        return {
            **reference,
            "opened_with": opened.opened_with,
            "failures": [entry.as_json() for entry in opened.provider.failures()],
            **guide.as_json(),
            "text": render_text(guide),
        }
