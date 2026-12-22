"""Every request takes the proxy the caller set. All servers are local.

A proxy here answers by itself, so a hit on the origin means the request went
direct. The expected route is checked against a plain ``requests.Session``.
"""
import json
import os
import threading
import time
import traceback
from contextlib import suppress
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
import requests

import unblock_requests.session as us
from unblock_requests import CloudflareSession

MODES = ["requests", "curl_cffi"]


class _Server:
    """Records each request. ``routes`` maps a path to ``(status, headers, body)``."""

    def __init__(self):
        self.hits = []
        self.routes = {}
        self.delay = 0
        server = self

        class Handler(BaseHTTPRequestHandler):
            def _serve(self):
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                server.hits.append((self.command, self.path, dict(self.headers), body))
                path = "/" + self.path.split("//", 1)[-1].partition("/")[2] \
                    if "//" in self.path else self.path
                status, headers, reply = server.routes.get(
                    path.partition("?")[0], (200, {}, "ok"))
                reply = reply.encode()
                time.sleep(server.delay)
                self.send_response(status)
                for name, value in headers.items():
                    self.send_header(name, value)
                self.send_header("Content-Length", str(len(reply)))
                # the client of a timeout test has gone before the reply
                with suppress(BrokenPipeError, ConnectionResetError):
                    self.end_headers()
                    self.wfile.write(reply)

            do_GET = do_POST = _serve

            def do_CONNECT(self):
                server.hits.append((self.command, self.path, dict(self.headers), b""))
                self.send_error(502)

            def log_message(self, *args):
                pass

        self.http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.http.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}"
        threading.Thread(target=self.http.serve_forever, args=(0.02,), daemon=True).start()

    def close(self):
        self.http.shutdown()
        self.http.server_close()


@pytest.fixture
def servers():
    made = []

    def make():
        made.append(_Server())
        return made[-1]

    yield make
    for server in made:
        server.close()


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for name in list(os.environ):
        if name.lower().endswith("_proxy") or name.startswith("UNBLOCK_REQUESTS"):
            monkeypatch.delenv(name)


@pytest.fixture
def net(servers):
    origin, p, q = servers(), servers(), servers()
    return {"origin": origin, "p": p, "q": q}


def _route(net):
    """Who got the request: ``p``, ``q`` or ``origin``. Clears the records."""
    seen = [name for name, server in net.items() if server.hits]
    for server in net.values():
        server.hits.clear()
    return "+".join(seen)


# name: (environment, session.proxies, session attributes, request kwargs, route)
CASES = {
    "session": ({}, {"http": "p"}, {}, {}, "p"),
    "session-all": ({}, {"all": "p"}, {}, {}, "p"),
    "session-host": ({}, {"http://127.0.0.1": "p"}, {}, {}, "p"),
    "request": ({}, {}, {}, {"proxies": {"http": "p"}}, "p"),
    "request-over-session": ({}, {"http": "p"}, {}, {"proxies": {"http": "q"}}, "q"),
    "request-none": ({}, {"http": "p"}, {}, {"proxies": {"http": None}}, "origin"),
    "HTTP_PROXY": ({"HTTP_PROXY": "p"}, {}, {}, {}, "p"),
    "http_proxy": ({"http_proxy": "p"}, {}, {}, {}, "p"),
    "ALL_PROXY": ({"ALL_PROXY": "p"}, {}, {}, {}, "p"),
    "env-over-session": ({"HTTP_PROXY": "q"}, {"http": "p"}, {}, {}, "q"),
    "request-over-env": ({"HTTP_PROXY": "q"}, {}, {}, {"proxies": {"http": "p"}}, "p"),
    "NO_PROXY-env": ({"HTTP_PROXY": "p", "NO_PROXY": "127.0.0.1"}, {}, {}, {}, "origin"),
    "NO_PROXY-session": ({"NO_PROXY": "127.0.0.1"}, {"http": "p"}, {}, {}, "p"),
    "no-trust-env": ({"HTTP_PROXY": "p"}, {}, {"trust_env": False}, {}, "origin"),
    "no-trust-env-session": ({"HTTP_PROXY": "q"}, {"http": "p"}, {"trust_env": False}, {}, "p"),
    "none": ({}, {}, {}, {}, "origin"),
}


def _apply(net, monkeypatch, session, env, proxies, attributes, kwargs):
    for name, proxy in env.items():
        monkeypatch.setenv(name, proxy if name == "NO_PROXY" else net[proxy].url)
    session.proxies = {k: net[v].url for k, v in proxies.items()}
    for name, value in attributes.items():
        setattr(session, name, value)
    if "proxies" in kwargs:
        kwargs = {"proxies": {k: v and net[v].url for k, v in kwargs["proxies"].items()}}
    return kwargs


@pytest.mark.parametrize("name", CASES)
@pytest.mark.parametrize("mode", [None] + MODES)
def test_route_matches_requests(net, monkeypatch, mode, name):
    """``mode=None`` is plain requests: the oracle for the expected route."""
    env, proxies, attributes, kwargs, expected = CASES[name]
    session = requests.Session() if mode is None else CloudflareSession(mode=mode)
    kwargs = _apply(net, monkeypatch, session, env, proxies, attributes, kwargs)
    session.get(f"{net['origin'].url}/x", timeout=5, **kwargs)
    assert _route(net) == expected


@pytest.mark.parametrize("mode", [None] + MODES)
def test_https_goes_through_the_proxy_tunnel(net, mode):
    session = requests.Session() if mode is None else CloudflareSession(mode=mode)
    session.proxies = {"https": net["p"].url}
    with pytest.raises(Exception):
        session.get(f"https://127.0.0.1:{net['origin'].port}/x", timeout=5)
    assert net["p"].hits[0][0] == "CONNECT"
    assert not net["origin"].hits


# the first hop is direct and the redirect target must be proxied
HOPS = {
    "session-host": ({}, {"http://localhost": "p"}),
    "env-no-proxy": ({"HTTP_PROXY": "p", "NO_PROXY": "127.0.0.1"}, {}),
}


@pytest.mark.parametrize("name", HOPS)
@pytest.mark.parametrize("mode", [None] + MODES)
def test_redirect_picks_the_proxy_of_each_hop(net, monkeypatch, mode, name):
    env, proxies = HOPS[name]
    origin = net["origin"]
    origin.routes["/a"] = (302, {"Location": f"http://localhost:{origin.port}/b"}, "")
    session = requests.Session() if mode is None else CloudflareSession(mode=mode)
    _apply(net, monkeypatch, session, env, proxies, {}, {})
    reply = session.get(f"{origin.url}/a", timeout=5)
    assert reply.url == f"http://localhost:{origin.port}/b"
    assert [hit[1] for hit in origin.hits] == ["/a"]
    assert [hit[1] for hit in net["p"].hits] == [f"http://localhost:{origin.port}/b"]


@pytest.mark.parametrize("status, method, body", [
    (301, "GET", b""), (302, "GET", b""), (303, "GET", b""),
    (307, "POST", b"k=v"), (308, "POST", b"k=v"),
])
@pytest.mark.parametrize("mode", [None] + MODES)
def test_proxied_redirect_method_and_body(net, mode, status, method, body):
    proxy = net["p"]
    proxy.routes["/a"] = (status, {"Location": "/b"}, "")
    session = requests.Session() if mode is None else CloudflareSession(mode=mode)
    session.proxies = {"http": proxy.url}
    session.post(f"{net['origin'].url}/a", data={"k": "v"}, timeout=5)
    assert (proxy.hits[1][0], proxy.hits[1][3]) == (method, body)
    assert not net["origin"].hits


@pytest.mark.parametrize("mode", [None] + MODES)
def test_proxied_redirect_to_another_host_drops_credentials(net, mode):
    proxy, origin = net["p"], net["origin"]
    proxy.routes["/a"] = (302, {"Location": f"http://localhost:{origin.port}/b",
                               "Set-Cookie": "seen=1; Path=/"}, "")
    proxy.routes["/b"] = (302, {"Location": "/c"}, "")
    session = requests.Session() if mode is None else CloudflareSession(mode=mode)
    session.proxies = {"http": proxy.url}
    session.headers["Authorization"] = "Bearer secret"
    session.get(f"{origin.url}/a", headers={"Cookie": "private=1"}, timeout=5)
    first, second, third = [
        {k.lower(): v for k, v in hit[2].items()} for hit in proxy.hits]
    assert first["authorization"] == "Bearer secret"
    for hop in (second, third):
        assert "authorization" not in hop
        assert "private=1" not in hop.get("cookie", "")


@pytest.mark.parametrize("mode", MODES)
def test_proxied_redirect_keeps_the_cookies_of_the_site(net, mode):
    proxy = net["p"]
    proxy.routes["/a"] = (302, {"Location": "/b", "Set-Cookie": "seen=1; Path=/"}, "")
    session = CloudflareSession(mode=mode)
    session.proxies = {"http": proxy.url}
    session.get("http://site.invalid/a", timeout=5)
    assert "seen=1" in proxy.hits[1][2].get("Cookie", "")


@pytest.mark.parametrize("mode", MODES)
def test_proxied_redirect_limits(net, mode):
    proxy = net["p"]
    proxy.routes["/a"] = (302, {"Location": "/a"}, "")
    proxy.routes["/f"] = (302, {"Location": "file:///etc/hostname"}, "")
    session = CloudflareSession(mode=mode)
    session.proxies = {"http": proxy.url}
    session.max_redirects = 3
    with pytest.raises(requests.TooManyRedirects):
        session.get("http://site.invalid/a", timeout=5)
    assert len(proxy.hits) == 4
    with pytest.raises(requests.exceptions.InvalidSchema):
        session.get("http://site.invalid/f", timeout=5)
    proxy.hits.clear()
    assert session.get("http://site.invalid/a", allow_redirects=False,
                       timeout=5).status_code == 302
    assert len(proxy.hits) == 1


@pytest.mark.parametrize("mode", MODES)
def test_proxy_in_curl_options_beats_the_others(net, mode):
    curl = pytest.importorskip("curl_cffi.const")
    session = CloudflareSession(mode=mode, curl_options={curl.CurlOpt.PROXY: net["p"].url})
    session.proxies = {"http": net["q"].url}
    session.get(f"{net['origin'].url}/x", timeout=5)
    assert _route(net) == "p"


# -- Wayback -----------------------------------------------------------------

def _archive(monkeypatch, server):
    """Make *server* the archive: the lookup API and one snapshot."""
    monkeypatch.setattr(us, "_WAYBACK_AVAILABLE_API", f"{server.url}/available")


def _snapshot(*proxies, origin):
    reply = json.dumps({"archived_snapshots": {"closest": {
        "available": True, "url": f"{origin.url}/web/2020/http://site.invalid/"}}})
    for server in (origin, *proxies):
        server.routes["/available"] = (200, {}, reply)


WAYBACK_CASES = ["session", "request", "HTTP_PROXY", "target-host-only"]


@pytest.mark.parametrize("name", WAYBACK_CASES)
def test_wayback_uses_the_proxy(net, monkeypatch, name):
    origin, proxy = net["origin"], net["p"]
    _archive(monkeypatch, origin)
    _snapshot(proxy, origin=origin)
    session = CloudflareSession(mode="wayback")
    kwargs = {}
    if name == "session":
        session.proxies = {"http": proxy.url}
    elif name == "request":
        kwargs["proxies"] = {"http": proxy.url}
    elif name == "HTTP_PROXY":
        monkeypatch.setenv("HTTP_PROXY", proxy.url)
    else:
        session.proxies = {"http://site.invalid": proxy.url}
    session.get("http://site.invalid/", timeout=5, **kwargs)
    assert len(proxy.hits) == 2
    assert not origin.hits


def test_wayback_fallback_stays_on_the_proxy(net, monkeypatch):
    origin, proxy = net["origin"], net["p"]
    _archive(monkeypatch, origin)
    _snapshot(proxy, origin=origin)
    proxy.routes["/"] = (503, {"cf-mitigated": "challenge"}, "")
    session = CloudflareSession(mode="curl_cffi", wayback_fallback=True)
    session.proxies = {"http": proxy.url}
    assert session.get("http://site.invalid/", timeout=5).status_code == 200
    # the blocked page, the archive lookup and the snapshot
    assert len(proxy.hits) == 3
    assert not origin.hits


def test_wayback_without_a_proxy_is_direct(net, monkeypatch):
    origin = net["origin"]
    _archive(monkeypatch, origin)
    _snapshot(origin=origin)
    CloudflareSession(mode="wayback").get("http://site.invalid/", timeout=5)
    assert len(origin.hits) == 2


# -- FlareSolverr and Browserless ---------------------------------------------

def _solver(server):
    server.routes["/v1"] = (200, {}, json.dumps(
        {"status": "ok", "solution": {"response": "<html>solved</html>", "cookies": []}}))
    return server


@pytest.mark.parametrize("env, proxies, expected", [
    ({}, {"http": "http://10.0.0.1:3128"}, {"url": "http://10.0.0.1:3128"}),
    ({"HTTP_PROXY": "http://10.0.0.2:3128"}, {}, {"url": "http://10.0.0.2:3128"}),
    # the scheme of the target picks the proxy
    ({}, {"http": "http://10.0.0.1:1", "https": "http://10.0.0.2:2"},
     {"url": "http://10.0.0.1:1"}),
    # a browser follows the page to the other scheme, so one proxy is enough
    ({}, {"https": "http://10.0.0.2:2"}, {"url": "http://10.0.0.2:2"}),
    ({"HTTPS_PROXY": "http://10.0.0.3:3"}, {}, {"url": "http://10.0.0.3:3"}),
    ({}, {"http": "socks5h://us%40er:p%3Aw@10.0.0.1:1080"},
     {"url": "socks5://10.0.0.1:1080", "username": "us@er", "password": "p:w"}),
    ({}, {"http": "10.0.0.1:3128"}, {"url": "http://10.0.0.1:3128"}),
    ({"HTTP_PROXY": "http://10.0.0.2:3128", "NO_PROXY": "site.invalid,127.0.0.1"}, {}, None),
])
def test_flaresolverr_gets_the_proxy(net, monkeypatch, env, proxies, expected):
    solver = _solver(net["origin"])
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")  # the call to the solver itself
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    session = CloudflareSession(flaresolverr_url=solver.url)
    session.proxies = proxies
    session.get("http://site.invalid/", timeout=5)
    assert json.loads(solver.hits[0][3]).get("proxy") == expected


def test_flaresolverr_fallback_gets_the_environment_proxy(net, monkeypatch):
    solver, proxy = _solver(net["origin"]), net["p"]
    proxy.routes["/"] = (503, {"cf-mitigated": "challenge"}, "")
    monkeypatch.setenv("HTTP_PROXY", proxy.url)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    session = CloudflareSession(flaresolverr_url=solver.url, flaresolverr_fallback=True)
    assert "solved" in session.get("http://site.invalid/", timeout=5).text
    assert json.loads(solver.hits[0][3])["proxy"] == {"url": proxy.url}


@pytest.mark.parametrize("name", ["session", "request", "HTTP_PROXY"])
def test_browserless_refuses_a_proxy(net, monkeypatch, name):
    service, proxy = net["origin"], net["p"]
    _archive(monkeypatch, service)
    session = CloudflareSession(browserless_url=service.url, wayback_fallback=True)
    kwargs = {}
    if name == "session":
        session.proxies = {"http": proxy.url}
    elif name == "request":
        kwargs["proxies"] = {"http": proxy.url}
    else:
        monkeypatch.setenv("HTTP_PROXY", proxy.url)
    with pytest.raises(requests.exceptions.ProxyError, match="browserless"):
        session.get("http://site.invalid/", timeout=5, **kwargs)
    assert not service.hits and not proxy.hits


def test_browserless_without_a_proxy_works(net):
    service = net["origin"]
    session = CloudflareSession(browserless_url=service.url)
    assert session.get("http://site.invalid/", timeout=5).text == "ok"


# -- rotation on 429 ----------------------------------------------------------

@pytest.mark.parametrize("proxied", [True, False])
def test_rotation_never_replaces_the_callers_proxy(net, monkeypatch, proxied):
    rotated = []
    session = CloudflareSession(mode="requests")
    monkeypatch.setattr(session, "_via_proxies", lambda *a, **k: rotated.append(a))
    monkeypatch.setenv("UNBLOCK_REQUESTS_PROXY_ON_429", "1")
    for name in ("origin", "p"):
        net[name].routes["/x"] = (429, {}, "")
    if proxied:
        session.proxies = {"http": net["p"].url}
    assert session.get(f"{net['origin'].url}/x", timeout=5).status_code == 429
    assert bool(rotated) is not proxied


# -- session timeout ----------------------------------------------------------

def _slow_chain(proxy, delay):
    proxy.delay = delay
    proxy.routes["/a"] = (302, {"Location": "/b"}, "")
    proxy.routes["/b"] = (302, {"Location": "/c"}, "")


@pytest.mark.parametrize("timeout", [1, (0.5, 0.5)])
@pytest.mark.parametrize("per_request", [False, True])
def test_timeout_caps_a_proxied_redirect_chain(net, timeout, per_request):
    proxy = net["p"]
    _slow_chain(proxy, 0.45)
    session = CloudflareSession(mode="curl_cffi", timeout=None if per_request else timeout)
    session.proxies = {"http": proxy.url}
    kwargs = {"timeout": timeout} if per_request else {}
    with pytest.raises(Exception, match="(?i)timed out|timeout"):
        session.get("http://site.invalid/a", **kwargs)
    # each hop is within the limit and their sum is not
    assert 2 <= len(proxy.hits) <= 3
    assert not net["origin"].hits


@pytest.mark.parametrize("session_timeout, kwargs", [
    (5, {}), (0.1, {"timeout": 5}), (0.1, {"timeout": None}),
])
def test_proxied_redirects_within_the_timeout(net, session_timeout, kwargs):
    proxy = net["p"]
    _slow_chain(proxy, 0.1)
    session = CloudflareSession(mode="curl_cffi", timeout=session_timeout)
    session.proxies = {"http": proxy.url}
    assert session.get("http://site.invalid/a", **kwargs).text == "ok"
    assert len(proxy.hits) == 3


@pytest.mark.parametrize("mode", MODES)
def test_session_timeout_applies_through_the_proxy(net, mode):
    net["p"].delay = 0.5
    session = CloudflareSession(mode=mode, timeout=0.1)
    session.proxies = {"http": net["p"].url}
    with pytest.raises(Exception, match="(?i)timed out|timeout"):
        session.get("http://site.invalid/x")
    assert not net["origin"].hits


def test_wayback_keeps_its_own_timeout(net, monkeypatch):
    origin, proxy = net["origin"], net["p"]
    _archive(monkeypatch, origin)
    _snapshot(proxy, origin=origin)
    proxy.delay = 0.3
    session = CloudflareSession(mode="wayback", timeout=0.1)
    session.proxies = {"http": proxy.url}
    assert session.get("http://site.invalid/").status_code == 200


def test_flaresolverr_keeps_its_own_timeout(net, monkeypatch):
    solver = _solver(net["origin"])
    solver.delay = 0.3
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    session = CloudflareSession(flaresolverr_url=solver.url, timeout=0.1)
    session.proxies = {"http": net["p"].url}
    assert "solved" in session.get("http://site.invalid/").text


# -- every path against every proxy source ------------------------------------

def _source(name, session, proxy, monkeypatch):
    """Set *proxy* in one place; return the request keyword arguments."""
    if name == "session":
        session.proxies = {"http": proxy}
    elif name == "session-other-scheme":
        session.proxies = {"https": proxy}
    elif name == "session-all":
        session.proxies = {"all": proxy}
    elif name == "session-host":
        session.proxies = {"http://localhost": proxy}
    elif name == "request":
        return {"proxies": {"http": proxy}}
    elif name == "environment":
        monkeypatch.setenv("HTTP_PROXY", proxy)
    else:
        session.curl_options = {pytest.importorskip("curl_cffi.const").CurlOpt.PROXY: proxy}
    return {}


SOURCES = ["session", "session-other-scheme", "session-all", "session-host", "request",
           "environment", "curl_options"]
PATHS = ["requests", "curl_cffi", "requests-redirect", "curl_cffi-redirect", "send", "wayback",
         "wayback-fallback", "flaresolverr", "flaresolverr-fallback", "browserless", "rotation"]


def _cell(path, source):
    # requests gives an http URL no proxy that is set for https only
    other_only = source == "session-other-scheme" and path.split("-")[0] in (
        "requests", "curl_cffi", "send", "rotation")
    # a prepared request has no per-request proxies of request()
    return not other_only and not (path == "send" and source == "request")


@pytest.mark.parametrize("path, source", [
    (path, source) for path in PATHS for source in SOURCES if _cell(path, source)])
def test_no_path_connects_directly(net, servers, monkeypatch, path, source):
    origin, proxy, service = net["origin"], net["p"], _solver(servers())
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")  # the calls to the solver and browser
    url = f"http://localhost:{origin.port}/x"
    kwargs = {}
    if path.startswith("wayback"):
        _archive(monkeypatch, origin)
        _snapshot(proxy, origin=origin)
    if path.endswith("redirect"):
        proxy.routes["/x"] = (302, {"Location": "/y"}, "")
    if path in ("wayback-fallback", "flaresolverr-fallback"):
        proxy.routes["/x"] = (503, {"cf-mitigated": "challenge"}, "")

    if path.startswith("flaresolverr"):
        session = CloudflareSession(flaresolverr_url=service.url,
                                    flaresolverr_fallback=path.endswith("fallback") or None,
                                    mode="curl_cffi" if path.endswith("fallback") else None)
    elif path == "browserless":
        session = CloudflareSession(browserless_url=service.url)
    elif path.startswith("wayback"):
        session = CloudflareSession(mode="curl_cffi" if path.endswith("fallback") else "wayback",
                                    wayback_fallback=True)
    elif path == "rotation":
        session = CloudflareSession(mode="requests")
        monkeypatch.setenv("UNBLOCK_REQUESTS_PROXY_ON_429", "1")
        monkeypatch.setattr(session, "_via_proxies",
                            lambda *a, **k: pytest.fail("the proxy was replaced"))
        proxy.routes["/x"] = (429, {}, "")
    else:
        session = CloudflareSession(mode=path.split("-")[0] if path != "send" else "curl_cffi")
    kwargs = _source(source, session, proxy.url, monkeypatch)
    # requests sends the live GET of an http page past an https proxy; the fallback
    # that follows the block must not
    live_is_direct = source == "session-other-scheme" and path.endswith("-fallback")
    if live_is_direct:
        origin.routes["/x"] = proxy.routes.pop("/x")

    if path == "browserless":
        with pytest.raises(requests.exceptions.ProxyError):
            session.get(url, timeout=5, **kwargs)
        assert not service.hits and not proxy.hits
    elif path == "send":
        prepared = session.prepare_request(requests.Request("GET", url))
        session.send(prepared, timeout=5)
        assert len(proxy.hits) == 1
    else:
        session.get(url, timeout=5, **kwargs)
        if path.startswith("flaresolverr"):
            sent = [json.loads(hit[3]).get("proxy") for hit in service.hits]
            assert sent == [{"url": proxy.url}]
        elif path.startswith("wayback"):
            assert len(proxy.hits) >= 2
        else:
            assert len(proxy.hits) == (2 if path.endswith("redirect") else 1)
    assert len(origin.hits) == live_is_direct


@pytest.mark.parametrize("mode", [None, "requests", "curl_cffi"])
@pytest.mark.parametrize("status", [302, 307])
def test_redirect_headers_match_requests(net, mode, status):
    """``mode=None`` is plain requests: the oracle for what each hop carries."""
    proxy, origin = net["p"], net["origin"]
    proxy.routes["/a"] = (status, {"Location": "/b", "Set-Cookie": "seen=1; Path=/"}, "")
    proxy.routes["/b"] = (status, {"Location": f"http://localhost:{origin.port}/c"}, "")
    session = requests.Session() if mode is None else CloudflareSession(mode=mode)
    session.proxies = {"http": proxy.url}
    session.headers.update({"Cookie": "private=1", "Authorization": "Bearer secret",
                            "Proxy-Authorization": "Basic c2VjcmV0",
                            "Content-Type": "application/x-test"})
    session.post(f"{origin.url}/a", data=b"k=v", timeout=5)
    hops = [{k.lower(): v for k, v in hit[2].items()} for hit in proxy.hits]
    first, same_host, other_host = hops
    assert first["cookie"] == "private=1"
    for hop in (same_host, other_host):
        assert "private=1" not in hop.get("cookie", "")
        assert "proxy-authorization" not in hop
        assert hop.get("content-type") == ("application/x-test" if status == 307 else None)
    assert "seen=1" in same_host.get("cookie", "")
    assert same_host["authorization"] == "Bearer secret"
    assert "authorization" not in other_host
    assert not origin.hits


@pytest.mark.parametrize("value", [bytes, str])
@pytest.mark.parametrize("mode", MODES)
def test_send_and_request_honour_curl_options(net, mode, value):
    curl = pytest.importorskip("curl_cffi.const")
    proxy = net["p"].url if value is str else net["p"].url.encode()
    session = CloudflareSession(mode=mode, curl_options={curl.CurlOpt.PROXY: proxy})
    session.get(f"{net['origin'].url}/x", timeout=5)
    assert _route(net) == "p"
    session.send(session.prepare_request(
        requests.Request("GET", f"{net['origin'].url}/x")), timeout=5)
    assert _route(net) == "p"


@pytest.mark.parametrize("bad", ["http://user:s3cret@host:notaport",
                                 "user:s3cret@[bad:1", "http://user:s3cret@:1"])
@pytest.mark.parametrize("mode", MODES)
def test_a_bad_proxy_error_hides_the_password(mode, bad):
    session = CloudflareSession(mode=mode)
    session.proxies = {"http": bad}
    try:
        session.get("http://127.0.0.1:9/", timeout=2)
    except Exception:
        assert "s3cret" not in traceback.format_exc()
    else:
        pytest.fail("a malformed proxy was accepted")
