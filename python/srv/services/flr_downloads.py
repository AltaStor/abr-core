# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""One-time download links of file-level restore sessions, and the stream that carries an archive to the response.

A download is asked for with a selection and a format and answered with a link that holds a random token, so that
a browser can start it with a plain GET, which carries no session token. A link serves once, for the user who asked
for it, within its time; that user must still be enabled and allowed downloads when the link is used. Links live in
this server process, as the sessions do, and only a digest of each token is kept.

The archive is made by the session's worker as it is sent: nothing is staged on the server. A download that cannot
start answers with an error; one that breaks off later aborts the response, so that the client never takes a cut
archive for a whole one.
"""

from __future__ import annotations

import hashlib
import logging
import queue
import re
import secrets
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, AsyncIterator, Mapping

import anyio

from python.srv.core.mongo_db_wrapper import TASKS
from python.srv.core.server_defaults import env_int
from python.srv.services import flr_sessions
from python.srv.services.api_errors import ApiError, api_error

LOGGER = logging.getLogger(__name__)

DOWNLOAD_PATH = "/api/v1/restore/files/downloads"
FORMATS = ("tar.gz", "zip")
COMPRESSIONS = ("deflate", "store")
# gzip is the file's own format, not a Content-Encoding: a browser would undo that and save a plain tar.
MEDIA_TYPES = {"tar.gz": "application/gzip", "zip": "application/zip"}
LINKS_PER_USER = 16
SELECTION_MAX = 10_000
AUDITED_PATHS = 10
QUEUE_CHUNKS = 8
WAIT_STEP_SECONDS = 1.0

_END = object()


@dataclass(frozen=True)
class DownloadLink:
    session_id: str
    user_id: str
    user_name: str
    items: tuple[dict[str, str], ...]
    archive_format: str
    compression: str
    filename: str
    vm_name: str
    point_id: str
    expires_at: float
    expires_utc: str

    @property
    def target(self) -> dict[str, Any]:
        return {"type": "session", "id": self.session_id, "name": self.vm_name or None}


_LINKS: dict[str, DownloadLink] = {}
_LOCK = threading.Lock()


def _digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _prune(now: float) -> None:
    for key in [key for key, link in _LINKS.items() if link.expires_at <= now]:
        _LINKS.pop(key, None)


def item_text(item: Mapping[str, str]) -> str:
    return f"{item.get('volume')}:{item.get('path')}"


def audit_details(items: list[Mapping[str, str]] | tuple[Mapping[str, str], ...], **extra: Any) -> dict[str, Any]:
    """What an audit record tells of a selection: how many paths, and the first ones."""
    return {**extra, "paths_count": len(items), "paths": [item_text(item) for item in items[:AUDITED_PATHS]]}


def selection(items: Any, volumes: list[Mapping[str, Any]] | None = None) -> list[dict[str, str]]:
    """The selection of a request as volume and path pairs, each on a volume of the session when volumes are given."""
    if not isinstance(items, list) or not items:
        raise api_error(422, "invalid_argument", "items lists the files and folders: each a volume and a path")
    if len(items) > SELECTION_MAX:
        raise api_error(422, "invalid_argument", f"A selection holds at most {SELECTION_MAX} items",
                        items=len(items))
    known = {str(volume.get("id")): volume for volume in volumes or []}
    found = []
    for index, item in enumerate(items):
        volume = item.get("volume") if isinstance(item, dict) else None
        path = item.get("path", "/") if isinstance(item, dict) else None
        if not isinstance(volume, str) or not volume or not isinstance(path, str) or not path:
            raise api_error(422, "invalid_argument", f"items[{index}] needs a volume and a path", index=index)
        if volumes is not None and volume not in known:
            raise api_error(404, "flr_volume_not_found", f"The session has no volume {volume}", volume=volume)
        if volumes is not None and known[volume].get("state") != "mounted":
            raise api_error(409, "flr_volume_unreadable",
                            f"Volume {volume} cannot be read: {known[volume].get('reason') or 'not mounted'}",
                            volume=volume)
        found.append({"volume": volume, "path": path})
    return found


def _filename(task: Mapping[str, Any], archive_format: str) -> str:
    """The VM's name and the point's time, in characters that every browser and file system takes."""
    parameters = task.get("parameters") if isinstance(task.get("parameters"), dict) else {}
    browse = (task.get("result") or {}).get("file_browse") or {}
    name = re.sub(r"[^A-Za-z0-9._-]+", "-", str(parameters.get("vm_name") or "restore-point")).strip("-.") or "files"
    taken = re.sub(r"[^0-9]", "", str(browse.get("point_created_at") or ""))[:14]
    stamp = f"-{taken[:8]}-{taken[8:]}" if len(taken) == 14 else ""
    return f"{name}{stamp}.{archive_format}"


def create_link(
    session_id: str,
    user: Mapping[str, Any],
    items: Any,
    *,
    archive_format: str | None = None,
    compression: str | None = None,
) -> dict[str, Any]:
    """A one-time link that downloads the selection from a ready session of the user's as a tar.gz or zip."""
    task = flr_sessions.ready_record(session_id, user)
    browse = (task.get("result") or {}).get("file_browse") or {}
    chosen = selection(items, browse.get("volumes") or [])
    archive_format = archive_format or flr_sessions.default_format(session_id, chosen)
    if archive_format not in FORMATS:
        raise api_error(422, "invalid_argument", "format is tar.gz or zip", format=archive_format)
    compression = compression or "deflate"
    if compression not in COMPRESSIONS:
        raise api_error(422, "invalid_argument", "compression is deflate or store", compression=compression)
    parameters = task.get("parameters") if isinstance(task.get("parameters"), dict) else {}
    seconds = env_int("ALTASTOR_FLR_DOWNLOAD_LINK_SECONDS")
    user_id = str(user.get("user_id") or "")
    token = secrets.token_urlsafe(32)
    expires_utc = (datetime.now(timezone.utc) + timedelta(seconds=seconds)).strftime("%Y-%m-%dT%H:%M:%SZ")
    link = DownloadLink(
        session_id=session_id,
        user_id=user_id,
        user_name=str(user.get("user_name") or ""),
        items=tuple(chosen),
        archive_format=archive_format,
        compression=compression,
        filename=_filename(task, archive_format),
        vm_name=str(parameters.get("vm_name") or ""),
        point_id=str(parameters.get("point_id") or ""),
        expires_at=time.monotonic() + seconds,
        expires_utc=expires_utc,
    )
    with _LOCK:
        _prune(time.monotonic())
        mine = sum(1 for other in _LINKS.values() if other.user_id == user_id)
        if mine >= LINKS_PER_USER:
            raise api_error(409, "flr_download_links", f"You have {mine} download links not used yet, as many as a user "
                            "may: use them or let them expire first", limit=LINKS_PER_USER)
        _LINKS[_digest(token)] = link
    return {
        "token": token,
        "url": f"{DOWNLOAD_PATH}/{token}",
        "expires_at": expires_utc,
        "format": archive_format,
        "compression": compression,
        "filename": link.filename,
        "items": len(chosen),
    }


def link_holder(token: str) -> dict[str, Any] | None:
    """Who may use a link and what it downloads from, for its authorization; the link stays until it is taken."""
    with _LOCK:
        link = _LINKS.get(_digest(token)) if token else None
        if link is None or link.expires_at <= time.monotonic():
            return None
        return {"user_id": link.user_id, "target": link.target}


def take_link(token: str, user_id: str) -> DownloadLink:
    """The link, used up: a second request for it finds nothing. Another user's link is left alone."""
    with _LOCK:
        key = _digest(token)
        link = _LINKS.get(key)
        if link is not None and link.user_id == str(user_id or ""):
            _LINKS.pop(key, None)
            if link.expires_at > time.monotonic():
                return link
    raise api_error(404, "link_not_found", "The link is unknown, used already or expired: ask for a new one.")


def clear_links() -> None:
    with _LOCK:
        _LINKS.clear()


@dataclass
class ArchiveStream:
    """The session's archive of a link's selection, made in a thread of its own and read here chunk by chunk."""

    link: DownloadLink
    user: Mapping[str, Any]
    chunks: queue.Queue = field(default_factory=lambda: queue.Queue(QUEUE_CHUNKS))
    cancelled: threading.Event = field(default_factory=threading.Event)
    result: dict[str, Any] | None = None
    broken: str | None = None

    def start(self) -> bytes:
        """Starts the archive and waits for its first bytes, so that a selection that cannot be read answers with
        the error; the bytes are the start of the stream."""
        threading.Thread(target=self._produce, name=f"flr-download-{self.link.session_id[:8]}", daemon=True).start()
        first = self._take()
        if first is _END:
            return b""
        if isinstance(first, BaseException):
            raise first
        return first

    def _produce(self) -> None:
        try:
            self.result = flr_sessions.archive(
                self.link.session_id,
                self.user,
                list(self.link.items),
                self._put,
                archive_format=self.link.archive_format,
                compression=self.link.compression,
                filename=self.link.filename,
            )
            self._put(_END, final=True)
        except BaseException as exc:  # noqa: BLE001 - the reader raises it
            self._put(exc, final=True)

    def _put(self, item: Any, *, final: bool = False) -> None:
        while True:
            if self.cancelled.is_set():
                if final:
                    return
                raise BrokenPipeError("The client stopped the download")
            try:
                self.chunks.put(item, timeout=WAIT_STEP_SECONDS)
                return
            except queue.Full:
                continue

    def _take(self) -> Any:
        while True:
            try:
                return self.chunks.get(timeout=WAIT_STEP_SECONDS)
            except queue.Empty:
                if self.cancelled.is_set():
                    return _END

    async def iterate(self, first: bytes) -> AsyncIterator[bytes]:
        """The archive's bytes. When the archive breaks off, the iteration ends with broken set, and the response
        is left unfinished."""
        if first:
            yield first
        while True:
            item = await anyio.to_thread.run_sync(self._take)
            if item is _END:
                return
            if isinstance(item, Exception):
                self.broken = item.message if isinstance(item, ApiError) else str(item) or type(item).__name__
                LOGGER.warning("File-level restore session %s: the download of %s broke off: %s",
                               self.link.session_id, self.link.user_name or self.link.user_id, self.broken)
                return
            if isinstance(item, BaseException):
                raise item
            yield item

    def cancel(self) -> None:
        self.cancelled.set()


def _session_parameter(session_id: str, key: str) -> str | None:
    task = TASKS.get(session_id) or {}
    parameters = task.get("parameters") if isinstance(task.get("parameters"), dict) else {}
    return str(parameters.get(key) or "") or None


def session_vm_name(session_id: str) -> str | None:
    return _session_parameter(session_id, "vm_name")


def session_point_id(session_id: str) -> str | None:
    return _session_parameter(session_id, "point_id")
