"""The 429 retry with the installed ``anon_requests``. Every socket stays on loopback.

The origin limits 127.0.0.1. The local SOCKS5 proxy connects from 127.0.0.2.
"""
import os
import select
import socket
import socketserver
import struct
import sys
import threading
import types
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
import requests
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
    proxied = []  # the requests for the origin that reached the proxy
    refuse = []  # non-empty: the proxy passes its validation and then drops the origin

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
            if struct.unpack("!H", read(2))[0] == origin.server_address[1]:
                proxied.append(1)
                if refuse:
                    return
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
    yield types.SimpleNamespace(url=f"http://127.0.0.1:{origin.server_address[1]}/x",
                                seen=seen, proxied=proxied, refuse=refuse)
    for server in (origin, socks):
        server.shutdown()
        server.server_close()


@pytest.mark.parametrize("mode", ["requests", "curl_cffi"])
def test_a_429_is_retried_through_a_proxy_when_asked(net, monkeypatch, mode):
    assert CloudflareSession(mode=mode).get(net.url, timeout=10).status_code == 429
    assert net.seen == ["127.0.0.1"]
    monkeypatch.setenv("UNBLOCK_REQUESTS_PROXY_ON_429", "1")
    reply = CloudflareSession(mode=mode).get(net.url, timeout=10)
    assert (reply.status_code, reply.text) == (200, "through the proxy")
    assert net.seen[-1] == "127.0.0.2"


def test_each_retry_tries_ten_proxies(net, monkeypatch):
    net.refuse.append(True)
    monkeypatch.setenv("UNBLOCK_REQUESTS_PROXY_ON_429", "1")
    monkeypatch.setenv("UNBLOCK_REQUESTS_PROXY_RETRIES", "2")
    assert CloudflareSession(mode="requests").get(net.url, timeout=10).status_code == 429
    assert len(net.proxied) == 2 * 10


@pytest.fixture
def limited(monkeypatch):
    """Every live request gets a 429, and the retry is on."""
    def send(self, request, **kwargs):
        response = requests.Response()
        response.status_code, response.url, response.request = 429, request.url, request
        return response

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send)
    monkeypatch.setenv("UNBLOCK_REQUESTS_PROXY_ON_429", "1")


def _warning(caplog):
    reply = CloudflareSession(mode="requests").get("http://site.invalid/x")
    assert reply.status_code == 429
    (record,) = [r for r in caplog.records if r.name == "unblock_requests"]
    assert record.levelname == "WARNING"
    return record.getMessage()


def test_a_missing_package_is_logged(limited, monkeypatch, caplog):
    monkeypatch.setitem(sys.modules, "anon_requests", None)
    assert "cannot be imported" in _warning(caplog)


def test_the_constructor_of_an_old_release_is_logged(limited, monkeypatch, caplog):
    class RotatingProxySession:  # the arguments of anon_requests 0.0.1
        def __init__(self, proxy_provider=None, proxy_type=None, proxy_anonymity=None,
                     country_codes=None, validate=False, ignore_bad=True):
            pass

    monkeypatch.setitem(sys.modules, "anon_requests", types.SimpleNamespace(
        ProxyType=anon.ProxyType, RotatingProxySession=RotatingProxySession))
    assert "too old" in _warning(caplog)


def test_a_release_without_headers_is_logged(limited, monkeypatch, caplog):
    class RotatingProxySession:  # anon_requests 1.0.0a1 to 1.0.1a1
        def __init__(self, proxy_type=None, validate=False, session_factory=None):
            pass

    monkeypatch.setitem(sys.modules, "anon_requests", types.SimpleNamespace(
        ProxyType=anon.ProxyType, RotatingProxySession=RotatingProxySession))
    assert "too old" in _warning(caplog)


def test_an_empty_proxy_list_is_logged(limited, monkeypatch, caplog):
    monkeypatch.setattr(anon.ProxyLeech, "SOURCE_CLASSES", [])
    assert "no proxy found (NoMoreProxies)" in _warning(caplog)


def test_the_warning_shows_no_proxy_password(limited, monkeypatch, caplog):
    def broken(**kwargs):
        raise ValueError("bad proxy socks5://user:s3cret@10.0.0.1:1080")

    monkeypatch.setitem(sys.modules, "anon_requests", types.SimpleNamespace(
        ProxyType=anon.ProxyType, RotatingProxySession=broken))
    assert "s3cret" not in _warning(caplog)
    assert "s3cret" not in caplog.text
