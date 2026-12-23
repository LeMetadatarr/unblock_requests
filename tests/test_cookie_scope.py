"""Which host gets a cookie, with and without a proxy. ``CurlOpt.RESOLVE`` gives
the local server the names ``bank.test``, ``sub.bank.test`` and ``evil.test``."""
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest

from unblock_requests import CloudflareSession

pytest.importorskip("curl_cffi")

NAMES = ("bank.test", "sub.bank.test", "evil.test")


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for name in list(os.environ):
        if name.lower().endswith("_proxy") or name.startswith("UNBLOCK_REQUESTS"):
            monkeypatch.delenv(name)


@pytest.fixture
def server():
    """A web server that is also an HTTP proxy. ``routes`` maps ``host/path`` to
    ``(status, [(header, value)])``."""
    routes, hits = {}, []

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self):
            host = self.headers["Host"].split(":")[0]
            path = urlsplit(self.path).path
            hits.append(SimpleNamespace(
                host=host, path=path, port=self.client_address[1],
                auth=self.headers.get("Authorization"),
                cookies=sorted("; ".join(self.headers.get_all("Cookie") or []).split("; "))
                if self.headers.get("Cookie") else []))
            status, headers = routes.get(host + path, (200, []))
            self.send_response(status)
            for name, value in headers:
                self.send_header(name, value)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, *args):
            pass

    http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    http.daemon_threads = True
    threading.Thread(target=http.serve_forever, args=(0.02,), daemon=True).start()
    port = http.server_address[1]
    yield SimpleNamespace(port=port, routes=routes, hits=hits,
                          url=lambda host, path="/": f"http://{host}:{port}{path}")
    http.shutdown()
    http.server_close()


@pytest.fixture(params=["direct", "proxy"])
def session(request, server):
    """Without a proxy libcurl follows the redirects; with one, the session does."""
    from curl_cffi.const import CurlOpt
    session = CloudflareSession(mode="curl_cffi", curl_options={
        CurlOpt.RESOLVE: [f"{name}:{server.port}:127.0.0.1" for name in NAMES]})
    if request.param == "proxy":
        session.proxies = {"http": f"http://127.0.0.1:{server.port}"}
    return session


def _to(server, host, path="/", *headers):
    return 302, [("Location", server.url(host, path)), *headers]


def test_a_host_only_cookie_stays_on_its_host(server, session):
    server.routes["bank.test/a"] = _to(server, "sub.bank.test", "/",
                                       ("Set-Cookie", "only=1; Path=/"),
                                       ("Set-Cookie", "all=1; Domain=bank.test; Path=/"))
    session.get(server.url("bank.test", "/a"), timeout=5)
    session.get(server.url("sub.bank.test"), timeout=5)
    assert [h.cookies for h in server.hits] == [[], ["all=1"], ["all=1"]]


def test_a_cookie_for_a_whole_top_level_domain_is_refused(server, session):
    server.routes["bank.test/a"] = _to(server, "evil.test", "/",
                                       ("Set-Cookie", "super=1; Domain=.test; Path=/"))
    session.get(server.url("bank.test", "/a"), timeout=5)
    session.get(server.url("evil.test"), timeout=5)
    assert [h.cookies for h in server.hits] == [[], [], []]


@pytest.mark.parametrize("given", ["session", "cookies="])
def test_a_cookie_without_a_domain_stays_on_the_first_host(server, session, given):
    server.routes["bank.test/a"] = _to(server, "evil.test")
    kwargs = {}
    if given == "session":
        session.cookies.set("sid", "secret")
    else:
        kwargs["cookies"] = {"sid": "secret"}
    session.get(server.url("bank.test", "/a"), timeout=5, **kwargs)
    assert [h.cookies for h in server.hits] == [["sid=secret"], []]


@pytest.mark.parametrize("given", ["session", "cookies="])
def test_the_cookie_of_a_reply_replaces_the_old_one(server, session, given):
    server.routes["bank.test/a"] = (302, [("Location", "/b"),
                                          ("Set-Cookie", "sid=NEW; Path=/")])
    kwargs = {}
    if given == "session":
        session.cookies.set("sid", "OLD")
    else:
        kwargs["cookies"] = {"sid": "OLD"}
    session.get(server.url("bank.test", "/a"), timeout=5, **kwargs)
    assert [h.cookies for h in server.hits] == [["sid=OLD"], ["sid=NEW"]]


def test_a_host_header_stays_on_its_host(server, session):
    server.routes["bank.test/a"] = _to(server, "evil.test")
    session.cookies.set("sid", "secret", domain="bank.test", path="/")
    session.get(server.url("bank.test", "/a"), timeout=5,
                headers={"Host": f"bank.test:{server.port}"})
    assert [(h.host, h.cookies) for h in server.hits] == [("bank.test", ["sid=secret"]),
                                                          ("evil.test", [])]


def test_safe_redirects_keep_the_cookies_of_replies(server, session):
    server.routes["bank.test/a"] = (302, [("Location", "/b"), ("Set-Cookie", "r=1; Path=/")])
    session.get(server.url("bank.test", "/a"), allow_redirects="safe", timeout=5)
    assert session.cookies.get_dict() == {"r": "1"}
    assert server.hits[-1].cookies == ["r=1"]


def test_the_jar_holds_each_cookie_once(server, session):
    session.cookies.set("sid", "1")
    session.get(server.url("bank.test"), timeout=5, cookies={"once": "1"})
    session.get(server.url("bank.test"), timeout=5)
    assert [(c.name, c.value) for c in session.cookies] == [("sid", "1")]
    assert [h.cookies for h in server.hits] == [["once=1", "sid=1"], ["sid=1"]]


def test_secure_expired_and_other_cookies_are_not_sent(server, session):
    """A name of ``RESOLVE``: libcurl sends a secure cookie over ``http`` to loopback."""
    for name, kwargs in [("tls", {"secure": True}), ("old", {"expires": 1}),
                         ("deep", {"path": "/a"}), ("other", {"domain": "evil.test"}),
                         ("here", {})]:
        session.cookies.set(name, "1", **{"domain": "bank.test", "path": "/", **kwargs})
    session.get(server.url("bank.test"), timeout=5)
    assert [h.cookies for h in server.hits] == [["here=1"]]


@pytest.mark.parametrize("session", ["direct"], indirect=True)
def test_authorization_returns_with_the_first_host(server, session):
    server.routes["bank.test/a"] = _to(server, "evil.test", "/b")
    server.routes["evil.test/b"] = _to(server, "bank.test", "/c")
    session.get(server.url("bank.test", "/a"), headers={"Authorization": "B x"}, timeout=5)
    assert [h.auth for h in server.hits] == ["B x", None, "B x"]


@pytest.mark.parametrize("session", ["direct"], indirect=True)
def test_a_streamed_redirect_uses_one_connection(server, session):
    server.routes["bank.test/a"] = (302, [("Location", "/b")])
    server.routes["bank.test/b"] = (302, [("Location", "/c")])
    with session.get(server.url("bank.test", "/a"), stream=True, timeout=5) as reply:
        assert reply.content == b"ok"
    assert len({h.port for h in server.hits}) == 1
