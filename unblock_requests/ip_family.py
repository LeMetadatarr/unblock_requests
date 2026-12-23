"""Keep the ``requests`` connections of a session on one IP family."""
from __future__ import annotations

import socket
from typing import Any

from requests.adapters import HTTPAdapter
from urllib3.connection import HTTPConnection


# A socket bound to one family's wildcard address cannot connect over the other,
# so urllib3 skips every address of the wrong family while resolving.
_SOURCE_ADDRESSES = {"ipv4": ("0.0.0.0", 0), "ipv6": ("::", 0)}


class _FamilyAdapter(HTTPAdapter):
    """``HTTPAdapter`` whose connections use one IP family only."""

    __attrs__ = HTTPAdapter.__attrs__ + ["_source_address"]

    def __init__(self, family: str, *args: Any, **kwargs: Any) -> None:
        self._source_address = _SOURCE_ADDRESSES[family]
        super().__init__(*args, **kwargs)

    def init_poolmanager(self, *args: Any, **pool_kwargs: Any) -> None:
        pool_kwargs["source_address"] = self._source_address
        if self._source_address[0] == "::":
            # keep a v4-mapped literal (::ffff:a.b.c.d) from reaching IPv4
            pool_kwargs["socket_options"] = HTTPConnection.default_socket_options + [
                (socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)]
        super().init_poolmanager(*args, **pool_kwargs)

    def proxy_manager_for(self, proxy: str, **proxy_kwargs: Any) -> Any:
        proxy_kwargs["source_address"] = self._source_address
        if self._source_address[0] == "::":
            proxy_kwargs["socket_options"] = HTTPConnection.default_socket_options + [
                (socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)]
        return super().proxy_manager_for(proxy, **proxy_kwargs)
