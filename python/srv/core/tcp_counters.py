# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""How much data the TCP connections of a process have carried, as the kernel counts it.

/proc/<pid>/io counts what a process reads and writes, also on sockets, but not what it sends and receives: a program
that uses libcurl, such as a data mover talking to S3, moves gigabytes that do not show there. The kernel's socket
diagnostics, which ss(8) uses, have the bytes of each connection.
"""

from __future__ import annotations

import os
import re
import socket
import struct

_NETLINK_SOCK_DIAG = 4
_SOCK_DIAG_BY_FAMILY = 20
_NLM_F_REQUEST_DUMP = 0x301
_NLMSG_ERROR, _NLMSG_DONE = 2, 3
_INET_DIAG_INFO = 2

_MESSAGE_HEADER = struct.Struct("=IHHII")
_REQUEST = struct.Struct("=BBBxI48x")
_INODE_OFFSET, _MESSAGE_SIZE = 68, 72
_ATTRIBUTE_HEADER = struct.Struct("=HH")
# bytes_acked and bytes_received of struct tcp_info
_BYTES_OFFSET = 120
_BYTES = struct.Struct("=QQ")

_SOCKET_LINK = re.compile(r"^socket:\[(\d+)\]$")


def process_tcp_bytes(pid: int) -> dict[int, int] | None:
    """The bytes each TCP connection of the process has sent, as the peer acknowledged them, and received, by the
    inode of its socket. None when the kernel does not tell."""
    try:
        inodes = _socket_inodes(pid)
        if not inodes:
            return {}
        counted: dict[int, int] = {}
        for family in (socket.AF_INET, socket.AF_INET6):
            counted.update({inode: count for inode, count in _connections(family) if inode in inodes})
        return counted
    except OSError:
        return None


def _socket_inodes(pid: int) -> set[int]:
    inodes = set()
    with os.scandir(f"/proc/{pid}/fd") as descriptors:
        for descriptor in descriptors:
            try:
                match = _SOCKET_LINK.match(os.readlink(descriptor.path))
            except OSError:
                # Closed since the folder was listed
                continue
            if match:
                inodes.add(int(match.group(1)))
    return inodes


def _connections(family: int) -> list[tuple[int, int]]:
    found = []
    with socket.socket(socket.AF_NETLINK, socket.SOCK_RAW, _NETLINK_SOCK_DIAG) as diagnostics:
        diagnostics.settimeout(5)
        request = _REQUEST.pack(family, socket.IPPROTO_TCP, 1 << (_INET_DIAG_INFO - 1), 0xFFFFFFFF)
        diagnostics.send(
            _MESSAGE_HEADER.pack(_MESSAGE_HEADER.size + len(request), _SOCK_DIAG_BY_FAMILY, _NLM_F_REQUEST_DUMP, 1, 0)
            + request
        )
        while True:
            answer = diagnostics.recv(1 << 18)
            position = 0
            while position + _MESSAGE_HEADER.size <= len(answer):
                length, kind, _flags, _sequence, _port = _MESSAGE_HEADER.unpack_from(answer, position)
                if kind == _NLMSG_DONE:
                    return found
                if kind == _NLMSG_ERROR or length < _MESSAGE_HEADER.size:
                    raise OSError("the kernel refused the question about the TCP connections")
                found.append(_connection(answer[position + _MESSAGE_HEADER.size : position + length]))
                position += (length + 3) & ~3


def _connection(message: bytes) -> tuple[int, int]:
    inode = struct.unpack_from("=I", message, _INODE_OFFSET)[0]
    position = _MESSAGE_SIZE
    while position + _ATTRIBUTE_HEADER.size <= len(message):
        length, kind = _ATTRIBUTE_HEADER.unpack_from(message, position)
        value = message[position + _ATTRIBUTE_HEADER.size : position + length]
        if kind == _INET_DIAG_INFO and len(value) >= _BYTES_OFFSET + _BYTES.size:
            return inode, sum(_BYTES.unpack_from(value, _BYTES_OFFSET))
        position += max(_ATTRIBUTE_HEADER.size, (length + 3) & ~3)
    return inode, 0
