"""The 429 retry with the installed ``anon_requests``. Every socket stays on loopback.

The origin limits 127.0.0.1. The local SOCKS5 proxy connects from 127.0.0.2.
"""
import os
import select
import socket
import socketserver
import struct
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from anon_requests import proxy as anon

from unblock_requests import CloudflareSession


@pytest.fixture(autouse=True)
def loopback_only(monkeypatch):
    for name in list(os.environ):
        if name.lower().endswith("_proxy") or name.startswith("UNBLOCK_REQUESTS"):
            monkeypatch.delenv(name)
    connect = socket.socket.connect
    outside = []

    def guarded(sock, address):
        if sock.family in (socket.AF_INET, socket.AF_INET6) and not address[0].startswith("127."):
            outside.append(address)
            raise OSError(f"blocked: {address}")
        return connect(sock, address)

    monkeypatch.setattr(socket.socket, "connect", guarded)
    yield
    assert not outside


@pytest.fixture
def net(monkeypatch):
    seen = []  # the client address of each request to the origin

    class Origin(BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append(self.client_address[0])
            status, body = ((429, b"slow down") if seen[-1] == "127.0.0.1"
                            else (200, b"through the proxy"))
            self.send_response(status)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    class Socks5(socketserver.BaseRequestHandler):
        """Sends every target to the local origin."""

        def handle(self):
            client = self.request

            def read(size):
                return client.recv(size, socket.MSG_WAITALL)

            read(read(2)[1])
            client.sendall(b"\x05\x00")
            kind = read(4)[3]
            read(read(1)[0] if kind == 3 else 4)
            struct.unpack("!H", read(2))
            with socket.create_connection(("127.0.0.1", origin.server_address[1]),
                                          source_address=("127.0.0.2", 0)) as up:
                client.sendall(b"\x05\x00\x00\x01" + bytes(6))
                while True:
                    ready = select.select([client, up], [], [], 5)[0]
                    if not ready:
                        return
                    for source in ready:
                        data = source.recv(65536)
                        if not data:
                            return
                        (up if source is client else client).sendall(data)

    origin = ThreadingHTTPServer(("127.0.0.1", 0), Origin)
    socks = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Socks5)
    for server in (origin, socks):
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True).start()
    port = socks.server_address[1]

    class LocalSource(anon.ProxyGetter):
        """Takes the place of the public proxy lists."""

        def scrap_proxy_list(self):
            url = f"socks5://127.0.0.1:{port}"
            return [{"ip": "127.0.0.1", "port": str(port), "proxy_type": anon.ProxyType.SOCKS5,
                     "urls": {"http": url, "https": url}}]

    monkeypatch.setattr(anon.ProxyLeech, "SOURCE_CLASSES", [LocalSource])
    yield f"http://127.0.0.1:{origin.server_address[1]}/x", seen
    for server in (origin, socks):
        server.shutdown()
        server.server_close()


@pytest.mark.parametrize("mode", ["requests", "curl_cffi"])
def test_a_429_is_retried_through_a_proxy_when_asked(net, monkeypatch, mode):
    url, seen = net
    assert CloudflareSession(mode=mode).get(url, timeout=10).status_code == 429
    assert seen == ["127.0.0.1"]
    monkeypatch.setenv("UNBLOCK_REQUESTS_PROXY_ON_429", "1")
    reply = CloudflareSession(mode=mode).get(url, timeout=10)
    assert (reply.status_code, reply.text) == (200, "through the proxy")
    assert seen[-1] == "127.0.0.2"
