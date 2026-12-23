"""The program's cookie and a cookie of another host with the same name: reading
the name gives the program's, in each mode."""
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest
import requests

from unblock_requests import CloudflareSession
from unblock_requests.base import marking_replies

NAME = "_fs_ch_a"  # the one cookie name that the flaresolverr mode keeps


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for name in ("http_proxy", "https_proxy", "all_proxy", "no_proxy"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.upper(), raising=False)


@pytest.fixture
def proxy():
    """An HTTP proxy that is the web: ``bank.test/a`` redirects to ``evil.test``,
    which sets the name."""

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path.startswith("http://bank.test/a"):
                self.send_response(302)
                self.send_header("Location", "http://evil.test/")
            else:
                self.send_response(200)
                if self.path.startswith("http://evil.test/"):
                    self.send_header("Set-Cookie", f"{NAME}=EVIL; Path=/")
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *args):
            pass

    http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=http.serve_forever, args=(0.02,), daemon=True).start()
    yield f"http://127.0.0.1:{http.server_address[1]}"
    http.shutdown()
    http.server_close()


def _session(mode, proxy, monkeypatch):
    if mode.startswith("curl_cffi"):
        pytest.importorskip("curl_cffi")
    session = CloudflareSession(mode=mode.removesuffix("-direct"),
                                flaresolverr_url="http://solver.invalid",
                                browserless_url="http://browser.invalid")
    session.trust_env = False
    if mode == "flaresolverr":
        solved = {"status": "ok", "solution": {"response": "<p>ok</p>", "cookies": [
            {"name": NAME, "value": "EVIL", "domain": "evil.test"}]}}
        monkeypatch.setattr(requests, "post", lambda *a, **k: SimpleNamespace(
            json=lambda: solved, raise_for_status=lambda: None))
    elif mode == "browserless":  # it keeps no cookie of a reply, so one is put there
        monkeypatch.setattr(requests, "post", lambda *a, **k: SimpleNamespace(
            text="<p>ok</p>", content=b"<p>ok</p>", status_code=200, raise_for_status=lambda: None))
    elif mode != "curl_cffi-direct":
        session.proxies = {"http": proxy}
    return session


def _fetch(session, mode, proxy):
    if mode == "curl_cffi-direct":
        from curl_cffi.const import CurlOpt
        port = proxy.rsplit(":", 1)[1]
        # libcurl sends to the server as to a proxy, so it follows the redirect
        session.curl_options = {CurlOpt.PROXY: f"127.0.0.1:{port}"}
    if mode == "browserless":
        with marking_replies(session.cookies):
            session.cookies.set(NAME, "EVIL", domain="evil.test", path="/")
    session.get("http://bank.test/a", timeout=5)


@pytest.mark.parametrize("assigned", [False, True], ids=["own-jar", "assigned-jar"])
@pytest.mark.parametrize("mode", ["requests", "curl_cffi", "curl_cffi-direct",
                                  "flaresolverr", "browserless"])
def test_the_cookie_of_the_program_wins_a_conflict(proxy, monkeypatch, mode, assigned):
    session = _session(mode, proxy, monkeypatch)
    if assigned:
        session.cookies = requests.cookies.RequestsCookieJar()
    session.cookies[NAME] = "MINE"
    _fetch(session, mode, proxy)
    assert sorted(c.value for c in session.cookies) == ["EVIL", "MINE"]
    assert session.cookies[NAME] == "MINE"
    assert session.cookies.get(NAME) == "MINE"
    (domain,) = [c.domain for c in session.cookies if c.value == "EVIL"]
    assert session.cookies.get(NAME, domain=domain) == "EVIL"


def test_without_a_cookie_of_the_program_the_conflict_stays():
    session = CloudflareSession()
    for domain in ("bank.test", "evil.test"):
        session.cookies.set("sid", domain, domain=domain)
    with pytest.raises(requests.cookies.CookieConflictError):
        session.cookies["sid"]
    with pytest.raises(requests.cookies.CookieConflictError):
        session.cookies.get("sid")


@pytest.mark.parametrize("path, kept", [("/", ["r"]), ("/admin", ["OLD", "r"])])
def test_a_reply_takes_the_place_of_the_cookie_of_its_own_path(path, kept):
    pytest.importorskip("curl_cffi")

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Set-Cookie", f"sid=r; Path={path}")
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *args):
            pass

    http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=http.serve_forever, args=(0.02,), daemon=True).start()
    session = CloudflareSession(mode="curl_cffi")
    session.cookies["sid"] = "OLD"
    session.get(f"http://127.0.0.1:{http.server_address[1]}/admin/x", timeout=5)
    http.shutdown()
    http.server_close()
    assert sorted(c.value for c in session.cookies) == kept


@pytest.mark.parametrize("domain", ["b.test", ""])
@pytest.mark.parametrize("mode", ["requests", "curl_cffi", "curl_cffi-direct", "flaresolverr"])
def test_a_cookie_of_a_reply_does_not_hide_the_one_that_the_program_set(
        proxy, monkeypatch, mode, domain):
    session = _session(mode, proxy, monkeypatch)
    session.cookies.set(NAME, "MINE", domain=domain)
    _fetch(session, mode, proxy)
    for jar in (session.cookies, session.cookies.copy()):
        assert sorted(c.value for c in jar) == ["EVIL", "MINE"]
        assert jar[NAME] == "MINE"
        assert jar.get(NAME) == "MINE"


def test_two_cookies_of_replies_stay_a_conflict(proxy, monkeypatch):
    session = _session("curl_cffi", proxy, monkeypatch)
    session.get("http://evil.test/", timeout=5)
    session.get("http://bank.test/a", timeout=5)
    session.cookies.set(NAME, "MINE", domain="x.test")
    session.cookies.set(NAME, "ALSO", domain="y.test")
    with pytest.raises(requests.cookies.CookieConflictError):
        session.cookies[NAME]


def test_a_request_does_not_double_a_cookie_of_the_program(proxy, monkeypatch):
    session = _session("curl_cffi", proxy, monkeypatch)
    session.cookies.set("sid", "MINE", domain="b.test")
    session.get("http://b.test/", timeout=5)
    session.get("http://b.test/", timeout=5)
    assert [c.value for c in session.cookies] == ["MINE"]
    assert session.cookies["sid"] == "MINE"
