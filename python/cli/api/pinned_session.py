# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

from http.cookiejar import DefaultCookiePolicy
from typing import Any

import requests
from requests.adapters import HTTPAdapter
from urllib3.connection import HTTPSConnection
from urllib3.connectionpool import HTTPConnectionPool, HTTPSConnectionPool

from ..tls_trust import check_server_key


class _PinnedConnection(HTTPSConnection):
    """Checks the server's key against the trusted one on the connection that carries the requests, after its
    handshake and before anything is sent over it."""

    def connect(self) -> None:
        super().connect()
        # Through a proxy the host is the proxy's, and the server's is the one the tunnel leads to
        tunnel_host = getattr(self, "_tunnel_host", None)
        host = str(tunnel_host or self.host).strip("[]")
        port = (getattr(self, "_tunnel_port", None) if tunnel_host else self.port) or 443
        try:
            check_server_key(host, int(port), self.sock.getpeercert(binary_form=True))
        except BaseException:
            self.close()
            raise


class _PinnedConnectionPool(HTTPSConnectionPool):
    ConnectionCls = _PinnedConnection


_POOL_CLASSES = {"http": HTTPConnectionPool, "https": _PinnedConnectionPool}


class _PinnedAdapter(HTTPAdapter):
    def init_poolmanager(self, *args: Any, **kwargs: Any) -> None:
        super().init_poolmanager(*args, **kwargs)
        self.poolmanager.pool_classes_by_scheme = _POOL_CLASSES

    def proxy_manager_for(self, *args: Any, **kwargs: Any) -> Any:
        manager = super().proxy_manager_for(*args, **kwargs)
        manager.pool_classes_by_scheme = _POOL_CLASSES
        return manager


def pinned_session() -> requests.Session:
    """A session whose HTTPS connections check the server's key. It keeps no cookies, so that the token stays the only
    thing that signs a request in."""
    session = requests.Session()
    session.mount("https://", _PinnedAdapter())
    session.cookies.set_policy(DefaultCookiePolicy(allowed_domains=[]))
    return session
