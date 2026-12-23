"""``curl_cffi`` mode follows redirects without a proxy. The server is local."""
import io
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest
import requests

from unblock_requests import CloudflareSession

pytest.importorskip("curl_cffi")


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for name in list(os.environ):
        if name.lower().endswith("_proxy") or name.startswith("UNBLOCK_REQUESTS"):
            monkeypatch.delenv(name)


@pytest.fixture
def server():
    """``routes`` maps a path to ``(status, location[, set-cookie])``; other paths answer 200."""
    routes, hits = {}, []

    class Handler(BaseHTTPRequestHandler):
        def reply(self):
            body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            hits.append(SimpleNamespace(method=self.command, path=self.path, body=body,
                                        type=self.headers.get("Content-Type"),
                                        cookie="; ".join(self.headers.get_all("Cookie") or []) or None))
            if self.path.startswith("/slow"):
                time.sleep(0.7)
            status, location, *cookie = routes.get(self.path, (200, None))
            self.send_response(status)
            if location:
                self.send_header("Location", location)
            for value in cookie:
                self.send_header("Set-Cookie", value)
            self.send_header("Content-Length", "4")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(b"done")

        do_GET = do_HEAD = do_POST = do_PUT = reply

        def log_message(self, *args):
            pass

    http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    http.daemon_threads = True
    threading.Thread(target=http.serve_forever, args=(0.02,), daemon=True).start()
    port = http.server_address[1]
    yield SimpleNamespace(url=f"http://127.0.0.1:{port}", port=port, routes=routes, hits=hits)
    http.shutdown()
    http.server_close()


@pytest.fixture
def session():
    return CloudflareSession(mode="curl_cffi")


def test_the_limit_of_redirects(server, session):
    server.routes["/a"] = (302, "/a")
    with pytest.raises(OSError):
        session.get(f"{server.url}/a", timeout=5)
    assert len(server.hits) == 31


@pytest.mark.parametrize("status", [301, 302, 303])
def test_a_post_becomes_a_get(server, session, status):
    server.routes["/a"] = (status, "/b")
    session.post(f"{server.url}/a", data={"k": "v"}, timeout=5)
    assert [(h.method, h.body, h.type) for h in server.hits][1] == ("GET", b"", None)


@pytest.mark.parametrize("status", [307, 308])
@pytest.mark.parametrize("given", [{"data": {"k": "v"}}, {"data": b"k=v"}, {"data": "k=v"},
                                   {"data": "bytesio"}, {"json": {"k": "v"}}],
                         ids=["dict", "bytes", "str", "bytesio", "json"])
def test_a_307_or_308_keeps_the_method_and_the_body(server, session, status, given):
    if given == {"data": "bytesio"}:
        given = {"data": io.BytesIO(b"k=v")}
    server.routes["/a"] = (status, "/b")
    session.post(f"{server.url}/a", timeout=5, **given)
    first, second = server.hits
    assert first.body and (second.method, second.body, second.type) == \
        ("POST", first.body, first.type)


def test_head_stays_head(server, session):
    server.routes["/a"] = (302, "/b")
    session.head(f"{server.url}/a", allow_redirects=True, timeout=5)
    assert [h.method for h in server.hits] == ["HEAD", "HEAD"]


def test_allow_redirects_false(server, session):
    server.routes["/a"] = (302, "/b")
    reply = session.get(f"{server.url}/a", allow_redirects=False, timeout=5)
    assert (reply.status_code, reply.headers["Location"], len(server.hits)) == (302, "/b", 1)


def test_stream_after_a_redirect(server, session):
    server.routes["/a"] = (302, "/b")
    with session.get(f"{server.url}/a", stream=True, timeout=5) as reply:
        assert b"".join(reply.iter_content(2)) == b"done"
    assert reply.url == f"{server.url}/b"


@pytest.mark.parametrize("location, path", [("b", "/d/b"), ("../b", "/b"), ("/b?q=1", "/b?q=1"),
                                            ("//127.0.0.1:{port}/b", "/b")])
def test_a_relative_location(server, session, location, path):
    server.routes["/d/a"] = (302, location.format(port=server.port))
    reply = session.get(f"{server.url}/d/a", timeout=5)
    assert (reply.url, server.hits[1].path) == (server.url + path, path)
    assert reply.history == []


def test_one_time_limit_covers_the_redirects(server, session):
    server.routes["/slow1"] = (302, "/slow2")
    server.routes["/slow2"] = (302, "/slow3")
    start = time.monotonic()
    with pytest.raises(OSError):
        session.get(f"{server.url}/slow1", timeout=1)
    assert time.monotonic() - start < 1.6


def test_a_cookie_header_stays_on_the_same_host(server, session):
    """``libcurl`` sends a header of the caller again to the same host."""
    server.routes["/a"] = (302, "/b")
    server.routes["/b"] = (302, f"http://localhost:{server.port}/c")
    session.get(f"{server.url}/a", headers={"Cookie": "own=1"}, timeout=5)
    assert [h.cookie for h in server.hits] == ["own=1", "own=1", None]


def test_safe_redirects_of_curl_cffi_stay_with_libcurl():
    """``allow_redirects="safe"`` is a check of libcurl, so libcurl follows."""
    calls = []

    class Curl:
        cookies = SimpleNamespace()

        def request(self, method, url, **kwargs):
            calls.append(kwargs.get("allow_redirects"))
            reply = requests.Response()
            reply.url, reply.status_code, reply._content = url, 200, b""
            return reply

    session = CloudflareSession(mode="curl_cffi")
    session._curl = Curl()
    session.get("http://site.invalid/", allow_redirects="safe")
    assert calls == ["safe"]


def test_a_cookie_header_goes_with_the_cookies_of_a_redirect(server, session):
    server.routes["/a"] = (302, "/b", "r=1; Path=/")
    session.get(f"{server.url}/a", headers={"Cookie": "own=1"}, timeout=5)
    assert [sorted(h.cookie.split("; ")) for h in server.hits] == [["own=1"], ["own=1", "r=1"]]


def test_a_pinned_session_refuses_a_mapped_literal_in_a_redirect_target():
    calls = []

    class Curl:
        cookies, headers, timeout = SimpleNamespace(), {}, 30

        def request(self, method, url, **kwargs):
            calls.append(url)
            reply = requests.Response()
            reply.url, reply.status_code, reply._content = url, 302, b""
            reply.headers["location"] = "http://[::ffff:127.0.0.2]:1/"
            return reply

    session = CloudflareSession(mode="curl_cffi", ip_family="ipv6")
    session.proxies = {"http": "http://127.0.0.1:9"}  # the session follows the redirect
    session._curl = Curl()
    with pytest.raises(requests.ConnectionError):
        session.get("http://site.invalid/")
    assert calls == ["http://site.invalid/"]
