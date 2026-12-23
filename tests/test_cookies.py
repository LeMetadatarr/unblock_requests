"""``curl_cffi`` mode sends and keeps cookies as ``requests`` does. All servers are local."""
import json
import os
import sys
import threading
import types
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
import requests

import unblock_requests.session as us
from unblock_requests import CloudflareSession

pytest.importorskip("curl_cffi")

MODES = ["requests", "curl_cffi"]


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for name in list(os.environ):
        if name.lower().endswith("_proxy") or name.startswith("UNBLOCK_REQUESTS"):
            monkeypatch.delenv(name)


@pytest.fixture
def server():
    """``routes`` maps a path to ``(status, [(header, value)])``; ``seen`` records
    the host, path and ``Cookie`` header of each request."""
    routes, seen = {}, []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            path = self.path.split("?")[0]
            seen.append((self.headers["Host"].split(":")[0], path, self.headers.get("Cookie")))
            status, headers = routes.get(path, (200, []))
            body = b"ok"
            if path == "/available":
                body = json.dumps({"archived_snapshots": {"closest": {
                    "available": True,
                    "url": f"http://127.0.0.1:{port}/web/2020/http://site.invalid/"}}}).encode()
            self.send_response(status)
            for name, value in headers:
                self.send_header(name, value)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = http.server_address[1]
    threading.Thread(target=http.serve_forever, args=(0.02,), daemon=True).start()
    yield types.SimpleNamespace(url=f"http://127.0.0.1:{port}",
                                other=f"http://localhost:{port}", routes=routes, seen=seen)
    http.shutdown()
    http.server_close()


def _cookies(server):
    """The ``Cookie`` of each request, as sorted pairs."""
    return [sorted((c or "").split("; ")) if c else [] for _, _, c in server.seen]


@pytest.mark.parametrize("mode", MODES)
def test_the_cookies_of_the_session_are_sent(server, mode):
    session = CloudflareSession(mode=mode)
    session.cookies.set("a", "1")
    session.get(f"{server.url}/x", timeout=5)
    assert _cookies(server) == [["a=1"]]


@pytest.mark.parametrize("mode", MODES)
def test_domain_and_path_pick_the_cookies(server, mode):
    session = CloudflareSession(mode=mode)
    session.cookies.set("here", "1", domain="127.0.0.1", path="/")
    session.cookies.set("there", "1", domain="other.invalid", path="/")
    session.cookies.set("deep", "1", domain="127.0.0.1", path="/a")
    session.cookies.set("tls", "1", domain="127.0.0.1", path="/", secure=True)
    session.get(f"{server.url}/x", timeout=5)
    session.get(f"{server.url}/a/x", timeout=5, cookies={"once": "1"})
    assert _cookies(server) == [["here=1"], ["deep=1", "here=1", "once=1"]]
    assert "once" not in session.cookies


@pytest.mark.parametrize("mode", MODES)
def test_a_cookie_of_a_reply_is_kept(server, mode):
    server.routes["/login"] = (200, [("Set-Cookie", "sid=abc; Path=/"),
                                     ("Set-Cookie", "pref=1; Path=/")])
    session = CloudflareSession(mode=mode)
    session.get(f"{server.url}/login", timeout=5)
    session.get(f"{server.url}/x", timeout=5)
    session.get(f"{server.other}/x", timeout=5)
    assert session.cookies.get_dict() == {"sid": "abc", "pref": "1"}
    assert _cookies(server) == [[], ["pref=1", "sid=abc"], []]


@pytest.mark.parametrize("mode", MODES)
def test_a_cookie_of_a_redirect_goes_to_the_next_hop(server, mode):
    server.routes["/login"] = (302, [("Location", "/home"), ("Set-Cookie", "sid=abc; Path=/")])
    CloudflareSession(mode=mode).get(f"{server.url}/login", timeout=5)
    assert _cookies(server) == [[], ["sid=abc"]]


@pytest.mark.parametrize("given", ["session", "session-domain", "request", "header", "reply"])
def test_no_cookie_follows_a_redirect_to_another_host(server, given):
    headers = [("Location", f"{server.other}/b")]
    session, kwargs = CloudflareSession(mode="curl_cffi"), {}
    if given == "session":
        session.cookies.set("a", "secret")
    elif given == "session-domain":
        session.cookies.set("a", "secret", domain="127.0.0.1", path="/")
    elif given == "request":
        kwargs["cookies"] = {"a": "secret"}
    elif given == "header":
        kwargs["headers"] = {"Cookie": "a=secret"}
    else:
        headers.append(("Set-Cookie", "a=secret; Path=/"))
    server.routes["/a"] = (302, headers)
    session.get(f"{server.url}/a", timeout=5, **kwargs)
    assert [(host, path) for host, path, _ in server.seen] == [("127.0.0.1", "/a"),
                                                             ("localhost", "/b")]
    assert _cookies(server)[1] == []


@pytest.mark.parametrize("how", ["mode", "fallback"])
def test_the_web_archive_gets_no_cookie(server, monkeypatch, how):
    monkeypatch.setattr(us, "_WAYBACK_AVAILABLE_API", f"{server.url}/available")
    server.routes["/x"] = (503, [("cf-mitigated", "challenge")])
    session = (CloudflareSession(mode="wayback") if how == "mode"
               else CloudflareSession(mode="curl_cffi", wayback_fallback=True))
    session.cookies.set("sid", "secret")
    session.get(f"{server.url}/x", timeout=5)
    archived = [cookie for _, path, cookie in server.seen if path != "/x"]
    assert archived == [None, None]


@pytest.mark.parametrize("secrets", [False, True])
def test_the_cookies_of_the_session_stay_off_the_free_proxies(server, monkeypatch, secrets):
    sent = []

    class Rotating(requests.Session):
        def __init__(self, **kwargs):
            super().__init__()

        def request(self, method, url, **kwargs):
            sent.append((dict(self.headers), kwargs.get("cookies"), self.cookies.get_dict()))
            reply = requests.Response()
            reply.status_code = 200
            return reply

    monkeypatch.setitem(sys.modules, "anon_requests", types.SimpleNamespace(
        ProxyType=types.SimpleNamespace(SOCKS5=5), RotatingProxySession=Rotating))
    monkeypatch.setenv("UNBLOCK_REQUESTS_PROXY_ON_429", "1")
    server.routes["/x"] = (429, [("Set-Cookie", "sid=secret; Path=/")])
    session = CloudflareSession(mode="curl_cffi", proxy_secrets=secrets)
    session.cookies.set("li_at", "secret")
    session.get(f"{server.url}/x", timeout=5)
    assert session.get(f"{server.url}/x", timeout=5).status_code == 200
    assert len(sent) == 2 and "secret" not in str(sent)
