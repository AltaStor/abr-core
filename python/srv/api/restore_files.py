# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""File-level restore: sessions that open a restore point's file systems, their folders, search and downloads.

A session is seen and used by the user who opened it and by administrators; for anyone else it does not exist.
Downloads go through one-time links, which a browser opens without the session token.
"""

from __future__ import annotations

from functools import partial
from typing import Any

from fastapi import Body, Depends, Query, Request
from fastapi.responses import StreamingResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from python.srv.services import flr_downloads, flr_sessions
from python.srv.services.api_errors import api_error

from ._routing import build_router, register
from .auth_guard import authorize_link, require_session
from .schemas import (
    FLR_PATH,
    FLR_VOLUME,
    FileDetailsDTO,
    FileDownloadLinkDTO,
    FileDownloadRequest,
    FileListingDTO,
    FileSelectionRequest,
    FileSelectionSizeDTO,
    FileSessionDTO,
    FileSessionList,
    FindFilesRequest,
    FindFilesResult,
    OpenFileSessionRequest,
    unset_excluded,
)

router = build_router("/restore/files", tag="file-level restore")
# The download link carries its own authorization, so that a browser can open it.
download_router = build_router("/restore/files", tag="file-level restore", protected=False)


def _user(session: dict) -> dict[str, Any]:
    return {"user_id": session.get("user_id"), "user_name": session.get("user_name"), "role": session.get("role")}


def _audit(request: Request, *, target: dict[str, Any] | None = None, **details: Any) -> None:
    """Adds to the request's audit record what the generic record leaves out: the VM and the paths."""
    context = getattr(request.state, "audit", None)
    if context is None:
        return
    if target is not None:
        context.target = target
    context.details.update({key: value for key, value in details.items() if value is not None})


def _session_target(session_id: str) -> dict[str, Any]:
    return {"type": "session", "id": session_id, "name": flr_downloads.session_vm_name(session_id)}


def _body(payload: Any) -> dict[str, Any]:
    return unset_excluded(payload)


def _text(body: dict[str, Any], key: str, *, required: bool = False, default: str | None = None) -> str | None:
    value = body.get(key)
    if value is None or value == "":
        if required:
            raise api_error(422, "invalid_argument", f"{key} is required", field=key)
        return default
    if not isinstance(value, str):
        raise api_error(422, "invalid_argument", f"{key} is a text", field=key)
    return value


def open_file_session(
    request: Request,
    payload: OpenFileSessionRequest = Body(default_factory=OpenFileSessionRequest),
    session: dict = Depends(require_session),
) -> FileSessionDTO:
    """Opens a restore point's file systems.

    Answers at once with the session in state starting; GET the session until its file_browse.state is ready (its
    volumes are then listed) or failed. The session reads the point's chain as a restore does: retention keeps it
    and it cannot be deleted while the session is open. Sessions are limited per server and per user, and close
    after their idle time or their lifetime.
    """
    opened = flr_sessions.open_session(_body(payload), _user(session))
    _audit(request, target={"type": "restore_point", "id": opened.get("restore_point_id"), "name": opened.get("vm_name")})
    return opened


def list_file_sessions(
    ended: bool = Query(default=False, description="true lists ended sessions too; false or omitted: only open ones"),
    session: dict = Depends(require_session),
) -> FileSessionList:
    """The caller's file-level restore sessions, every user's for an administrator, newest first."""
    return {"items": flr_sessions.list_sessions(_user(session), active_only=not ended)}


def get_file_session(request: Request, session_id: str, session: dict = Depends(require_session)) -> FileSessionDTO:
    """One session: its state, the operating systems and the volumes found, and why a volume cannot be read."""
    _audit(request, target=_session_target(session_id))
    return flr_sessions.get_session(session_id, _user(session))


def list_entries(
    request: Request,
    session_id: str,
    volume: str = Query(..., description=FLR_VOLUME),
    path: str = Query(default="/", description=f"The folder to list; omitted: the root. {FLR_PATH}"),
    cursor: str | None = Query(default=None, description="next_cursor of the previous page; omitted: the first page"),
    limit: int = Query(default=1000, ge=1, le=1000, description="Entries per page, 1 to 1,000 (1,000 when omitted)"),
    session: dict = Depends(require_session),
) -> FileListingDTO:
    """One page of a folder, sorted by name, with each entry's type, size, times, owner, mode and link target."""
    _audit(request, target=_session_target(session_id), volume=volume, path=path)
    return flr_sessions.list_folder(session_id, _user(session), volume, path, cursor=cursor, limit=limit)


def get_entry(
    request: Request,
    session_id: str,
    volume: str = Query(..., description=FLR_VOLUME),
    path: str = Query(..., description=f"The file or folder. {FLR_PATH}"),
    session: dict = Depends(require_session),
) -> FileDetailsDTO:
    """Details of one file or folder, with its extended attributes and ACLs where the file system has them."""
    _audit(request, target=_session_target(session_id), volume=volume, path=path)
    return flr_sessions.entry(session_id, _user(session), volume, path)


def find_files(
    request: Request,
    session_id: str,
    payload: FindFilesRequest = Body(default_factory=FindFilesRequest),
    session: dict = Depends(require_session),
) -> FindFilesResult:
    """Searches below a folder by name, bounded by a number of matches and a time; there is no file index."""
    body = _body(payload)
    volume = _text(body, "volume", required=True)
    path = _text(body, "path", default="/")
    pattern = _text(body, "pattern", required=True)
    _audit(request, target=_session_target(session_id), volume=volume, path=path, pattern=pattern)
    limits = {key: body.get(key) for key in ("limit", "seconds", "case_sensitive")}
    return flr_sessions.find(session_id, _user(session), volume, path, pattern, **limits)


def selection_size(
    request: Request,
    session_id: str,
    payload: FileSelectionRequest = Body(default_factory=FileSelectionRequest),
    session: dict = Depends(require_session),
) -> FileSelectionSizeDTO:
    """Counts the files and bytes of a selection, to show before a download."""
    body = _body(payload)
    items = flr_downloads.selection(body.get("items"))
    _audit(request, target=_session_target(session_id), **flr_downloads.audit_details(items))
    return flr_sessions.size(session_id, _user(session), items, seconds=body.get("seconds"))


def create_download(
    request: Request,
    session_id: str,
    payload: FileDownloadRequest = Body(default_factory=FileDownloadRequest),
    session: dict = Depends(require_session),
) -> FileDownloadLinkDTO:
    """Asks for a download of files and folders as one tar.gz or zip: answers with a one-time link.

    GET the link's url to download, once, before it expires; it needs no session token, so a browser can open it.
    The archive is made while it is sent, and nothing is staged on the server. The session serves no other request
    while a download runs.
    """
    body = _body(payload)
    items = flr_downloads.selection(body.get("items"))
    _audit(request, target=_session_target(session_id), **flr_downloads.audit_details(items))
    link = flr_downloads.create_link(
        session_id,
        _user(session),
        items,
        archive_format=_text(body, "format"),
        compression=_text(body, "compression"),
    )
    _audit(request, step="link", format=link["format"], restore_point_id=flr_downloads.session_point_id(session_id))
    return link


def _ends_response(message: Message) -> bool:
    return message.get("type") == "http.response.body" and not message.get("more_body", False)


class CutTransferMiddleware:
    """Leaves a response that broke off unfinished, so that the server closes its connection.

    An "http" middleware of the application makes the response anew and finishes it whatever the one inside did. This
    one therefore has to be the outermost: it withholds the last message of a response that marked itself as cut.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        state = scope.setdefault("state", {})

        async def unless_cut(message: Message) -> None:
            if not (state.get("transfer_cut") and _ends_response(message)):
                await send(message)

        await self.app(scope, receive, unless_cut)


class ArchiveResponse(StreamingResponse):
    """The archive as it is made; the archive stops when the client goes away."""

    def __init__(self, stream: flr_downloads.ArchiveStream, first: bytes) -> None:
        link = stream.link
        super().__init__(
            stream.iterate(first),
            media_type=flr_downloads.MEDIA_TYPES[link.archive_format],
            headers={"Content-Disposition": f'attachment; filename="{link.filename}"', "Cache-Control": "no-store"},
        )
        self.stream = stream

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        async def unfinished_when_broken(message: Message) -> None:
            # An archive that broke off ends without the response's last message: the server closes the
            # connection, and the client sees a cut transfer rather than a whole archive.
            if self.stream.broken and _ends_response(message):
                scope.setdefault("state", {})["transfer_cut"] = True
                return
            await send(message)

        try:
            await super().__call__(scope, receive, unfinished_when_broken)
        finally:
            self.stream.cancel()


def download(request: Request, token: str) -> StreamingResponse:
    """Downloads what a link selected, once: a tar.gz or zip streamed as the session's worker makes it.

    Needs no session token, so that a browser can open the link; a request that sends one must be the user's who
    asked for the link. A selection that cannot be read answers with an error; a download that breaks off after it
    started ends the connection without completing the response.
    """
    link = flr_downloads.take_link(token, str(getattr(request.state, "user_id", "") or ""))
    _audit(
        request,
        target=link.target,
        **flr_downloads.audit_details(
            link.items, step="download", format=link.archive_format, restore_point_id=link.point_id
        ),
    )
    user = {
        "user_id": link.user_id,
        "user_name": getattr(request.state, "user_name", None) or link.user_name,
        "role": getattr(request.state, "role", None),
    }
    stream = flr_downloads.ArchiveStream(link, user)
    return ArchiveResponse(stream, stream.start())


def close_file_session(request: Request, session_id: str, session: dict = Depends(require_session)) -> FileSessionDTO:
    """Closes a session: its worker stops and the restore point's chain is free again."""
    _audit(request, target=_session_target(session_id))
    return flr_sessions.close_session(session_id, _user(session))


register(router, [
    ("/sessions", open_file_session, ["POST"], "restore.files_browse"),
    ("/sessions", list_file_sessions, ["GET"], "restore.files_browse"),
    ("/sessions/{session_id}", get_file_session, ["GET"], "restore.files_browse"),
    ("/sessions/{session_id}/entries", list_entries, ["GET"], "restore.files_browse"),
    ("/sessions/{session_id}/entry", get_entry, ["GET"], "restore.files_browse"),
    ("/sessions/{session_id}/find", find_files, ["POST"], "restore.files_browse"),
    ("/sessions/{session_id}/size", selection_size, ["POST"], "restore.files_browse"),
    ("/sessions/{session_id}/downloads", create_download, ["POST"], "restore.files_download"),
    ("/sessions/{session_id}", close_file_session, ["DELETE"], "restore.files_browse"),
])

register(
    download_router,
    [(
        "/downloads/{token}",
        download,
        ["GET"],
        "restore.files_download",
        {200: {"description": "The archive", "content": {"application/gzip": {}, "application/zip": {}}}},
    )],
    authorizer=partial(authorize_link, holder=flr_downloads.link_holder),
)
