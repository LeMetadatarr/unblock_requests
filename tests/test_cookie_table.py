"""Cookies in ``curl_cffi`` mode: one table of cases, each with the value of the
release without ``session.cookies`` in this mode (``before``) and the value of
this one. ``COOKIE_TABLE=before`` runs the table against the older code.
``CurlOpt.RESOLVE`` gives the local server the names ``bank.test`` and
``evil.test``; with a proxy the session follows the redirects, else libcurl."""
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest
import requests

from unblock_requests import CloudflareSession

pytest.importorskip("curl_cffi")

WAYS = ["direct", "proxy"]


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
            host = self.headers["Host"].split(":")[0] if self.headers["Host"] else None
            path = urlsplit(self.path).path
            cookie = "; ".join(self.headers.get_all("Cookie") or [])
            hits.append((host, path, sorted(cookie.split("; ")) if cookie else []))
            status, headers = routes.get(f"{host}{path}", (200, []))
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


def _session(server, way):
    from curl_cffi.const import CurlOpt
    session = CloudflareSession(mode="curl_cffi", curl_options={
        CurlOpt.RESOLVE: [f"{n}:{server.port}:127.0.0.1" for n in ("bank.test", "evil.test")]})
    if way == "proxy":
        session.proxies = {"http": f"http://127.0.0.1:{server.port}"}
    return session


def _jar(session):
    """The value of ``session.cookies.get("sid")``."""
    try:
        return session.cookies.get("sid")
    except requests.cookies.CookieConflictError:
        return "conflict"


def _to(server, host, path="/", *headers):
    return 302, [("Location", server.url(host, path)), *headers]


def session_cookie(server, session):
    session.cookies.set("sid", "1")
    session.get(server.url("bank.test"), timeout=5)
    return server.hits[0][2]


def _replaced(cookie):
    def case(server, session):
        session.cookies.set("sid", "OLD")
        server.routes["bank.test/login"] = (200, [("Set-Cookie", cookie)])
        session.get(server.url("bank.test", "/login"), timeout=5)
        session.get(server.url("bank.test"), timeout=5)
        return _jar(session), server.hits[1][2]
    return case


def reply_cookie_is_kept(server, session):
    server.routes["bank.test/a"] = _to(server, "bank.test", "/", ("Set-Cookie", "sid=r; Path=/"))
    session.get(server.url("bank.test", "/a"), timeout=5)
    return _jar(session), server.hits[1][2]


def other_host_keeps_the_cookie(server, session):
    session.cookies.set("sid", "OLD")
    server.routes["bank.test/a"] = _to(server, "evil.test")
    server.routes["evil.test/"] = (200, [("Set-Cookie", "sid=EVIL; Path=/")])
    session.get(server.url("bank.test", "/a"), timeout=5)
    return ([c.value for c in session.cookies if not c.domain],
            [cookies for _, _, cookies in server.hits])


def dict_as_the_jar(server, session):
    session.cookies = {"sid": "x"}
    status = session.get(server.url("bank.test"), timeout=5).status_code
    return status, server.hits[0][2]


def a_reply_repeats_a_request_cookie(server, session):
    server.routes["bank.test/a"] = (200, [("Set-Cookie", "lang=en; Path=/")])
    session.get(server.url("bank.test", "/a"), cookies={"lang": "en"}, timeout=5)
    session.get(server.url("bank.test"), timeout=5)
    return server.hits[1][2], sorted((c.name, c.value) for c in session.cookies)


def a_request_cookie_is_not_kept(server, session):
    session.get(server.url("bank.test"), cookies={"once": "1"}, timeout=5)
    session.get(server.url("bank.test"), timeout=5)
    return server.hits[1][2], sorted((c.name, c.value) for c in session.cookies)


def a_cookie_of_another_path(server, session):
    server.routes["bank.test/a"] = _to(server, "bank.test", "/",
                                       ("Set-Cookie", "sid=admin; Path=/admin"))
    session.get(server.url("bank.test", "/a"), cookies={"sid": "mine"}, timeout=5)
    return server.hits[1][2]


def a_host_header_of_the_session(server, session):
    session.headers["Host"] = f"bank.test:{server.port}"
    session.cookies.set("sid", "1", domain="bank.test", path="/")
    server.routes["bank.test/a"] = _to(server, "evil.test")
    session.get(server.url("bank.test", "/a"), timeout=5)
    return server.hits[1]


def no_domain_no_other_host(server, session):
    session.cookies.set("sid", "secret")
    server.routes["bank.test/a"] = _to(server, "evil.test")
    session.get(server.url("bank.test", "/a"), timeout=5)
    return [cookies for _, _, cookies in server.hits]


# case, before (direct, proxy), now
TABLE = [
    (session_cookie, ([], []), ["sid=1"]),
    (_replaced("sid=NEW; Path=/"), (("OLD", ["sid=NEW"]),) * 2, ("NEW", ["sid=NEW"])),
    (_replaced("sid=NEW; Domain=bank.test; Path=/"), (("OLD", ["sid=NEW"]),) * 2,
     ("NEW", ["sid=NEW"])),
    (_replaced("sid=x; Max-Age=0; Path=/"), (("OLD", []),) * 2, (None, [])),
    (reply_cookie_is_kept, ((None, ["sid=r"]),) * 2, ("r", ["sid=r"])),
    (other_host_keeps_the_cookie, ((["OLD"], [[], []]),) * 2, (["OLD"], [["sid=OLD"], []])),
    (dict_as_the_jar, ((200, []),) * 2, (200, ["sid=x"])),
    (a_reply_repeats_a_request_cookie, ((["lang=en"], []),) * 2,
     (["lang=en"], [("lang", "en")])),
    (a_request_cookie_is_not_kept, (([], []),) * 2, ([], [])),
    (a_cookie_of_another_path, (["sid=mine"],) * 2, ["sid=mine"]),
    (a_host_header_of_the_session, (("evil.test", "/", []), ("bank.test", "/", [])),
     ("evil.test", "/", [])),
    (no_domain_no_other_host, (([[], []]),) * 2, [["sid=secret"], []]),
]
IDS = ["session-cookie", "replaced", "replaced-domain", "logout", "reply-kept", "other-host",
       "dict", "reply-repeats", "once", "other-path", "host-header", "no-domain"]


@pytest.mark.parametrize("way", WAYS)
@pytest.mark.parametrize("case, before, now", TABLE, ids=IDS)
def test_cookie_table(server, way, case, before, now):
    expected = before[WAYS.index(way)] if os.environ.get("COOKIE_TABLE") == "before" else now
    assert case(server, _session(server, way)) == expected


@pytest.mark.parametrize("way", WAYS)
def test_cookie_table_with_threads(server, way):
    """6 threads, 720 requests on one session: the cookie reaches its host each
    time, and another host never."""
    server.routes["bank.test/a"] = _to(server, "evil.test")
    session = _session(server, way)
    session.cookies.set("sid", "secret")
    with ThreadPoolExecutor(6) as pool:
        list(pool.map(lambda _: session.get(server.url("bank.test", "/a"), timeout=30),
                      range(720)))
    missing = sum(1 for host, _, cookies in server.hits if host == "bank.test" and not cookies)
    leaked = sum(1 for host, _, cookies in server.hits if host == "evil.test" and cookies)
    expected = (720, 0) if os.environ.get("COOKIE_TABLE") == "before" else (0, 0)
    assert (missing, leaked) == expected


def test_a_cookie_set_during_a_request_stays(server):
    session = _session(server, "proxy")
    session.cookies.set("sid", "OLD")
    server.routes["bank.test/a"] = _to(server, "evil.test")
    real = session._curl_request

    def set_meanwhile(method, url, proxy, **kwargs):
        if "evil.test" in url:
            session.cookies.set("sid", "MINE")
        return real(method, url, proxy, **kwargs)

    session._curl_request = set_meanwhile
    session.get(server.url("bank.test", "/a"), timeout=5)
    assert session.cookies.get("sid") == "MINE"


def test_no_thread_gets_a_curl_session_without_the_jar(monkeypatch):
    """Threads share the curl session: there is one, and it is complete before a
    thread can see it. The first build waits here while a second thread asks."""
    from unblock_requests.curl_cookies import SessionCookies
    session = CloudflareSession(mode="curl_cffi")
    real, seen, built = SessionCookies.__init__, [], []
    building, go_on = threading.Event(), threading.Event()

    def build(jar, owner):
        seen.append(owner._curl)  # what another thread finds at this moment
        building.set()
        go_on.wait(5)
        real(jar, owner)

    monkeypatch.setattr(SessionCookies, "__init__", build)
    first = threading.Thread(target=lambda: built.append(session._curl_session()))
    first.start()
    assert building.wait(5)
    second = threading.Thread(target=lambda: built.append(session._curl_session()))
    second.start()
    second.join(0.5)  # it waits for the first one
    early = list(built)
    go_on.set()
    first.join(5)
    second.join(5)
    assert (seen, early) == ([None], [])
    assert built[0] is built[1] is session._curl
