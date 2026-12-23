"""A session of ``anon_requests`` never sends a hop of a redirect without a proxy.

A local SOCKS5 server answers the first request with a redirect to ``https`` on a
local target. A connection that reaches the target went direct.
"""
import os
import socket
import socketserver
import struct
import threading

import pytest
import requests
from anon_requests import ProxySession
from anon_requests.proxy_sources import ProxyGetter

from unblock_requests import CloudflareSession

pytest.importorskip("curl_cffi")


def _serve(handler):
    server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True).start()
    return server


@pytest.fixture
def net(monkeypatch):
    for name in list(os.environ):
        if name.lower().endswith("_proxy") or name.startswith("UNBLOCK_REQUESTS"):
            monkeypatch.delenv(name)
    direct, proxied = [], []

    class Target(socketserver.BaseRequestHandler):
        def handle(self):
            direct.append(self.client_address)

    target = _serve(Target)

    class Socks5(socketserver.BaseRequestHandler):
        def handle(self):
            def read(size):
                return self.request.recv(size, socket.MSG_WAITALL)

            read(read(2)[1])
            self.request.sendall(b"\x05\x00")
            kind = read(4)[3]
            read(read(1)[0] if kind == 3 else 4)
            port = struct.unpack("!H", read(2))[0]
            proxied.append(port)
            if port != 80:
                return
            self.request.sendall(b"\x05\x00\x00\x01" + bytes(6))
            self.request.recv(65536)
            location = f"https://127.0.0.1:{target.server_address[1]}/secure"
            self.request.sendall(f"HTTP/1.1 302 Found\r\nLocation: {location}\r\n"
                                 "Content-Length: 0\r\nConnection: close\r\n\r\n".encode())

    socks = _serve(Socks5)
    yield f"socks5h://127.0.0.1:{socks.server_address[1]}", target.server_address[1], direct, proxied
    for server in (target, socks):
        server.shutdown()
        server.server_close()


def test_an_anonymous_session_never_goes_direct(net):
    """The entry has a SOCKS URL for ``http`` only, and the redirect goes to ``https``."""
    proxy, port, direct, proxied = net

    class OneEntry(ProxyGetter):
        def scrap_proxy_list(self):
            return [{"ip": "127.0.0.1", "urls": {"http": proxy}}]

    session = ProxySession(proxy_provider=OneEntry(),
                           session_factory=lambda: CloudflareSession(mode="curl_cffi"))
    with pytest.raises(OSError):
        session.get("http://site.invalid/", timeout=5)
    assert direct == []
    assert proxied[0] == 80


def test_a_proxy_for_one_scheme_of_the_caller_works_as_in_requests(net):
    """Without ``anon_requests``, the ``https`` hop has no proxy and goes direct."""
    proxy, port, direct, proxied = net
    session = CloudflareSession(mode="curl_cffi")
    with pytest.raises(OSError):  # the target speaks no TLS
        session.get("http://site.invalid/", proxies={"http": proxy}, timeout=5)
    assert direct and proxied == [80]


def test_a_guarded_session_without_a_proxy_sends_nothing(net):
    """The mark of ``anon_requests`` alone stops the hop, also with no proxy set."""
    proxy, port, direct, proxied = net
    session = CloudflareSession(mode="curl_cffi")
    session._anon_guarded = True
    with pytest.raises(requests.exceptions.ProxyError):
        session.get(f"http://127.0.0.1:{port}/", timeout=5)
    assert direct == proxied == []
