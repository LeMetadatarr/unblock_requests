"""Offline tests for CloudflareSession (no network)."""
import os
import sys
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
from json import dumps
from pathlib import Path
from threading import Thread
from types import SimpleNamespace

import pytest
import requests

from unblock_requests import (
    CloudflareSession,
    is_blocked,
    is_challenge,
    wayback_html,
    wayback_raw_url,
)
from unblock_requests.base import _full_url, _make_response
from unblock_requests.flaresolverr import _flaresolverr_extract
from unblock_requests.wayback import _url_variants

FIXTURES = Path(__file__).parent / "fixtures"


def test_both_archive_fetches_use_https():
    asked = []

    def get(url, **kwargs):
        asked.append(url)
        snapshot = {"available": True,
                    "url": "http://web.archive.org/web/2020/http://a.example/"}
        return SimpleNamespace(
            json=lambda: {"archived_snapshots": {"closest": snapshot}},
            text="page", raise_for_status=lambda: None)

    assert wayback_html("http://a.example/", get=get) == "page"
    assert asked == [
        "https://archive.org/wayback/available",
        "https://web.archive.org/web/2020id_/http://a.example/"]


def _failing_https(asked, error, wait=0.0):
    """An archive whose https connection fails with *error* and whose http works."""
    def get(url, **kwargs):
        asked.append(url)
        if url.startswith("https://"):
            time.sleep(wait)
            raise error
        snapshot = {"available": True,
                    "url": "http://web.archive.org/web/2020/http://a.example/"}
        return SimpleNamespace(
            json=lambda: {"archived_snapshots": {"closest": snapshot}},
            text="page", raise_for_status=lambda: None)
    return get


HTTPS_ASK = "https://archive.org/wayback/available"
HTTP_ASK = "http://archive.org/wayback/available"
HTTP_PAGE = "http://web.archive.org/web/2020id_/http://a.example/"


@pytest.mark.parametrize("error", [
    requests.ConnectionError(), requests.exceptions.SSLError(),
    requests.exceptions.ProxyError(), requests.exceptions.ConnectTimeout(),
    requests.exceptions.ReadTimeout(),  # a TLS handshake that gets no answer
    OSError("Could not find a suitable TLS CA certificate bundle"),
])
def test_http_is_the_last_try_when_https_fails(error, caplog):
    asked = []
    assert wayback_html("http://a.example/", get=_failing_https(asked, error)) == "page"
    # https failed, so the snapshot is read over http at once
    assert asked == [HTTPS_ASK, HTTP_ASK, HTTP_PAGE]
    assert [r.getMessage() for r in caplog.records] == [
        f"archive.org is asked over plain http: https failed ({type(error).__name__})"]


@pytest.mark.parametrize("timeout", [(5, 30), (5, None), None])
def test_the_fallback_takes_each_shape_of_a_timeout(timeout):
    asked = []
    get = _failing_https(asked, requests.ConnectionError())
    assert wayback_html("http://a.example/", get=get, timeout=timeout) == "page"
    assert asked == [HTTPS_ASK, HTTP_ASK, HTTP_PAGE]


@pytest.mark.parametrize("error", [requests.exceptions.ConnectTimeout(),
                                   requests.exceptions.ReadTimeout()])
def test_a_dead_archive_is_asked_over_https_only_once(error):
    asked = []

    def get(url, **kwargs):
        asked.append(url)
        raise error

    assert wayback_html("http://a.example/", get=get) is None
    # one wait more than over plain http alone, and each address form is asked
    assert asked == [HTTPS_ASK, HTTP_ASK, HTTP_ASK, HTTP_ASK]


def _error_status():
    raise requests.HTTPError("503 Server Error")


@pytest.mark.parametrize("answer", [
    lambda: SimpleNamespace(json=_error_status, raise_for_status=_error_status),
    _error_status,  # a get that raises for the status itself
])
def test_an_error_status_over_https_is_not_asked_over_http(answer):
    asked = []

    def get(url, **kwargs):
        asked.append(url)
        return answer()

    assert wayback_html("http://a.example/", get=get) is None
    assert asked == [HTTPS_ASK] * 3


def test_is_a_requests_session():
    s = CloudflareSession()
    assert isinstance(s, requests.Session)
    assert "User-Agent" in s.headers          # inherited Session machinery


def test_mode_resolution(monkeypatch):
    for k in ("UNBLOCK_REQUESTS_TRANSPORT", "UNBLOCK_REQUESTS_FLARESOLVERR_URL", "UNBLOCK_REQUESTS_BROWSERLESS_URL", "UNBLOCK_REQUESTS_WAYBACK_FALLBACK"):
        monkeypatch.delenv(k, raising=False)
    assert CloudflareSession()._resolved_mode() == "curl_cffi"
    assert CloudflareSession(mode="wayback")._resolved_mode() == "wayback"
    assert CloudflareSession(flaresolverr_url="http://x:8191")._resolved_mode() == "flaresolverr"
    assert CloudflareSession(browserless_url="http://localhost:3600")._resolved_mode() == "browserless"


def test_kwarg_beats_env(monkeypatch):
    monkeypatch.setenv("UNBLOCK_REQUESTS_TRANSPORT", "requests")
    assert CloudflareSession(mode="wayback")._resolved_mode() == "wayback"
    assert CloudflareSession()._resolved_mode() == "requests"


def test_env_prefix(monkeypatch):
    monkeypatch.setenv("PYPROG_FLARESOLVERR_URL", "http://box:8191")
    s = CloudflareSession(env_prefix="PYPROG")
    assert s._fs_url() == "http://box:8191"
    assert s._resolved_mode() == "flaresolverr"


def test_bad_mode():
    import pytest
    with pytest.raises(ValueError):
        CloudflareSession(mode="nonsense")


def test_make_response_is_real_response():
    r = _make_response("https://x/y", content=b'{"a": 1}',
                       headers={"Content-Type": "application/json"})
    assert isinstance(r, requests.Response)
    assert r.status_code == 200
    assert r.text == '{"a": 1}'
    assert r.json() == {"a": 1}
    assert r.content == b'{"a": 1}'
    r.raise_for_status()      # 200 → no raise


def test_make_response_raise_for_status():
    import pytest
    r = _make_response("https://x", content=b"nope", status=503, reason="boom")
    with pytest.raises(requests.HTTPError):
        r.raise_for_status()


def test_helpers():
    assert is_challenge("<title>Just a moment...</title>")
    assert not is_challenge("<html><body>real page</body></html>")
    assert wayback_raw_url("http://web.archive.org/web/20250101/https://x/y") == \
        "http://web.archive.org/web/20250101id_/https://x/y"
    assert _full_url("https://x/p", {"a": "b"}) == "https://x/p?a=b"
    variants = list(_url_variants("https://www.x.com/p"))
    assert "http://www.x.com/p" in variants and "www.x.com/p" in variants


def test_flaresolverr_extract():
    import pytest
    assert _flaresolverr_extract({"status": "ok", "solution": {"response": "<h1>hi</h1>"}}) == "<h1>hi</h1>"
    with pytest.raises(RuntimeError):
        _flaresolverr_extract({"status": "error", "message": "x"})


def test_flaresolverr_fallback_resolution(monkeypatch):
    for k in list(os.environ):
        if k.startswith("UNBLOCK_REQUESTS"):
            monkeypatch.delenv(k, raising=False)
    # no solver URL -> never escalate, even if the flag is set
    assert CloudflareSession()._do_flaresolverr_fallback() is False
    assert CloudflareSession(flaresolverr_fallback=True)._do_flaresolverr_fallback() is False
    # explicit URL + flag
    s = CloudflareSession(flaresolverr_url="http://x:8191", flaresolverr_fallback=True)
    assert s._do_flaresolverr_fallback() is True
    # env-driven
    monkeypatch.setenv("UNBLOCK_REQUESTS_FLARESOLVERR_URL", "http://x:8191")
    monkeypatch.setenv("UNBLOCK_REQUESTS_FLARESOLVERR_FALLBACK", "1")
    assert CloudflareSession()._do_flaresolverr_fallback() is True


def test_blocked_get_escalates_to_flaresolverr(monkeypatch):
    from unblock_requests import session as S
    s = CloudflareSession(mode="curl_cffi", flaresolverr_url="http://x:8191",
                          flaresolverr_fallback=True)
    blocked = S._make_response("http://t/", content=b"<html>Access denied</html>", status=403)
    good = S._make_response("http://t/", content=b"<html>the real page is here</html>", status=200)
    monkeypatch.setattr(s, "_via_curl", lambda *a, **k: blocked)
    monkeypatch.setattr(s, "_via_flaresolverr", lambda url, proxy=None: good)
    r = s.get("http://t/")
    assert r.status_code == 200 and b"real page" in r.content


def test_blocked_get_without_fallback_returns_block(monkeypatch):
    from unblock_requests import session as S
    s = CloudflareSession(mode="curl_cffi")  # fallback off, no solver
    blocked = S._make_response("http://t/", content=b"<html>403 plain</html>", status=403)
    monkeypatch.setattr(s, "_via_curl", lambda *a, **k: blocked)
    r = s.get("http://t/")
    assert r.status_code == 403


def test_fallback_flag_keeps_curl_cffi_mode(monkeypatch):
    for k in list(os.environ):
        if k.startswith("UNBLOCK_REQUESTS"):
            monkeypatch.delenv(k, raising=False)
    # URL alone -> forced flaresolverr mode (unchanged behavior)
    assert CloudflareSession(flaresolverr_url="http://x:8191")._resolved_mode() == "flaresolverr"
    # URL + fallback flag -> stays on the fast curl_cffi path (URL is escalation-only)
    s = CloudflareSession(flaresolverr_url="http://x:8191", flaresolverr_fallback=True)
    assert s._resolved_mode() == "curl_cffi"
    assert s._do_flaresolverr_fallback() is True
    # env-only equivalent
    monkeypatch.setenv("UNBLOCK_REQUESTS_FLARESOLVERR_URL", "http://x:8191")
    monkeypatch.setenv("UNBLOCK_REQUESTS_FLARESOLVERR_FALLBACK", "1")
    assert CloudflareSession()._resolved_mode() == "curl_cffi"


def test_is_blocked_positive():
    assert is_blocked("<html><head><title>The Vaults of Erowid : 403 - Blocked</title></head></html>")
    assert is_blocked("<title>Access Denied</title><body>nope</body>")


def test_is_blocked_negative():
    assert not is_blocked("<html><head><title>Jennifer Aniston</title></head><body>" + ("real content "*500) + "</body></html>")
    assert not is_blocked("")


def test_softblock_200_escalates_to_flaresolverr(monkeypatch):
    from unblock_requests import session as S
    s = CloudflareSession(mode="curl_cffi", flaresolverr_url="http://localhost:8191", flaresolverr_fallback=True)
    blocked = S._make_response("http://t/", content=b"<title>403 - Blocked</title>", status=200)
    good = S._make_response("http://t/", content=b"<html>the real page</html>", status=200)
    monkeypatch.setattr(s, "_via_curl", lambda *a, **k: blocked)
    monkeypatch.setattr(s, "_via_flaresolverr", lambda url, proxy=None: good)
    r = s.get("http://t/")
    assert r.status_code == 200 and b"real page" in r.content


def test_browserless_mode_resolution(monkeypatch):
    for k in ("UNBLOCK_REQUESTS_TRANSPORT", "UNBLOCK_REQUESTS_BROWSERLESS_URL"):
        monkeypatch.delenv(k, raising=False)
    s = CloudflareSession(browserless_url="http://localhost:3600")
    assert s._resolved_mode() == "browserless"


def test_make_response_derives_encoding_from_headers():
    # Recorded live via a bounded GET to
    # http://info.cern.ch/hypertext/WWW/TheProject.html (first website ever
    # published; served without a charset in its Content-Type). Bug history:
    # this repo used to hardcode ``r.encoding = "utf-8"`` in ``_make_response``
    # (mangling non-utf-8 pages), then a later "fix" derived .encoding
    # unconditionally from get_encoding_from_headers() — which defaults
    # undeclared text/* to ISO-8859-1 per RFC 2616 §3.7.1, mojibake-ing any
    # modern UTF-8 page served without a charset (exactly what
    # Cloudflare-fronted sites do). Correct behavior: no declared charset ->
    # leave .encoding as None and let Response.text fall back to
    # chardet-based apparent_encoding, same as genuine requests/curl_cffi.
    raw = (FIXTURES / "info_cern_ch.html").read_bytes()
    r = _make_response("http://info.cern.ch/hypertext/WWW/TheProject.html",
                       content=raw, headers={"Content-Type": "text/html"})
    assert r.encoding is None
    assert "World Wide Web" in r.text


def test_make_response_keeps_declared_charset():
    r = _make_response("https://x/y", content="café".encode("latin-1"),
                       headers={"Content-Type": "text/html; charset=latin-1"})
    assert r.encoding.lower() == "latin-1"
    assert r.text == "café"


def test_make_response_undeclared_charset_utf8_decodes_correctly():
    # Regression for the encoding-fix regression itself: a text/html response
    # with NO charset in its Content-Type, but a real UTF-8 body containing
    # multibyte characters. get_encoding_from_headers() alone would return
    # "ISO-8859-1" for this (no charset param -> RFC default), which decodes
    # multibyte UTF-8 sequences as mojibake. ``_make_response`` must instead
    # leave .encoding as None so .text falls back to apparent_encoding
    # (chardet), which correctly detects UTF-8 from the bytes themselves.
    body = "Café — 中文".encode("utf-8")
    r = _make_response("https://example.com/", content=body,
                       headers={"Content-Type": "text/html"})
    assert r.encoding is None
    assert r.text == "Café — 中文"


def test_via_curl_response_respects_real_content_type(monkeypatch):
    # Regression for the same encoding bug, exercised through the curl_cffi
    # transport path (the default mode): the Content-Type coming back from
    # curl_cffi must drive decoding, not a hardcoded utf-8, and an undeclared
    # charset must not be forced to ISO-8859-1 either.
    class FakeCurlResponse:
        def __init__(self):
            self.url = "http://info.cern.ch/hypertext/WWW/TheProject.html"
            self.content = (FIXTURES / "info_cern_ch.html").read_bytes()
            self.status_code = 200
            self.headers = {"Content-Type": "text/html"}
            self.reason = "OK"

    class FakeCurlSession:
        def request(self, method, url, **kwargs):
            return FakeCurlResponse()

    s = CloudflareSession(mode="curl_cffi")
    monkeypatch.setattr(s, "_curl_session", lambda: FakeCurlSession())
    r = s.get("http://info.cern.ch/hypertext/WWW/TheProject.html")
    assert r.status_code == 200
    assert r.encoding is None
    assert "World Wide Web" in r.text


def test_close_closes_curl_cffi_session():
    # Bug: CloudflareSession lazily opens a curl_cffi Session (a separate
    # native curl handle) but never closed it — Session.close() only closes
    # the plain-requests adapters, leaking the curl handle on every
    # curl_cffi-mode session that gets discarded.
    s = CloudflareSession(mode="curl_cffi")
    closed = []
    s._curl = type("FakeCurl", (), {"close": lambda self: closed.append(True)})()
    s.close()
    assert closed == [True]
    assert s._curl is None


def test_close_is_a_noop_when_curl_never_used():
    s = CloudflareSession(mode="wayback")
    s.close()  # must not raise even though _curl was never created


def test_real_403_without_block_markers_is_returned_as_is(monkeypatch):
    # Recorded live via a bounded GET to https://httpbin.org/status/403
    # (empty body, plain 403). No title/marker text, so is_blocked() must
    # stay False and the response is returned unmodified — this is the
    # "genuine 403, not a Cloudflare soft-block" case.
    from unblock_requests import session as S
    s = CloudflareSession(mode="curl_cffi")
    real_403 = S._make_response("https://httpbin.org/status/403", content=b"",
                                status=403, headers={"Content-Type": "text/html; charset=utf-8"})
    monkeypatch.setattr(s, "_via_curl", lambda *a, **k: real_403)
    r = s.get("https://httpbin.org/status/403")
    assert r.status_code == 403
    assert not is_blocked(r.text)


def test_browserless_fetch(monkeypatch):
    s = CloudflareSession(mode="browserless")

    # Mock requests.post to return fake rendered HTML
    def mock_post(url, json=None, timeout=None):
        resp = requests.Response()
        resp.status_code = 200
        resp._content = b"<html>rendered</html>"
        resp.url = url
        resp.headers = {"Content-Type": "text/html"}
        return resp

    monkeypatch.setattr("requests.post", mock_post)
    r = s.get("http://t/")
    assert r.status_code == 200
    assert b"rendered" in r.content
    assert "rendered" in r.text


def test_made_response_streams_and_closes_like_a_read_response():
    # a POST through curl_cffi is never inspected, so nothing reads .content before the caller does
    r = _make_response("https://x/y", content=b"a" * 70000)
    with r:
        assert b"".join(r.iter_content(65536)) == b"a" * 70000
    assert list(r.iter_lines()) == [b"a" * 70000]


def test_a_short_json_reply_that_mentions_access_denied_is_a_reply_not_a_block(monkeypatch):
    from unblock_requests import session as S
    s = CloudflareSession(mode="curl_cffi")
    reply = S._make_response("http://t/api", content=b'{"title": "Access denied (film)"}',
                             headers={"Content-Type": "application/json"})
    monkeypatch.setattr(s, "_via_curl", lambda *a, **k: reply)
    assert s.get("http://t/api").json() == {"title": "Access denied (film)"}


def test_a_json_outage_keeps_its_status_and_is_not_sent_to_the_solver(monkeypatch):
    from unblock_requests import session as S
    s = CloudflareSession(mode="curl_cffi", flaresolverr_url="http://x:8191", flaresolverr_fallback=True)
    outage = S._make_response("http://t/api", content=b'{"error": "maintenance"}', status=503,
                              headers={"Content-Type": "application/json"})
    solves = []
    monkeypatch.setattr(s, "_via_curl", lambda *a, **k: outage)
    monkeypatch.setattr(s, "_via_flaresolverr", lambda url, proxy=None: solves.append(url))
    assert s.get("http://t/api").status_code == 503
    assert solves == []


def test_a_streamed_reply_in_requests_mode_is_not_read_before_the_caller_reads_it():
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    class Big(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            body = b"x" * 5_000_000
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Big)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        s = CloudflareSession(mode="requests")
        with s.get(f"http://127.0.0.1:{server.server_address[1]}/", stream=True) as r:
            assert r.raw.tell() == 0
            assert len(next(r.iter_content(1024))) == 1024
    finally:
        server.shutdown()


# -- Fastly ---------------------------------------------------------------

_FASTLY = (FIXTURES / "fastly_client_challenge.html").read_text()


def test_fastly_page_is_a_challenge():
    assert is_challenge(_FASTLY)
    # a long head can come before the title
    assert is_challenge("<meta>" * 500 + "<title>Client Challenge</title>")
    # the words in a title or a text of a real page are not a challenge
    assert not is_challenge("<title>Client Challenge by The Band</title>")
    assert not is_challenge("<title>Search</title><p>client challenge</p>")


@pytest.mark.parametrize("fallback", [True, False])
def test_fastly_challenge_with_http_200(monkeypatch, fallback):
    s = CloudflareSession(mode="curl_cffi", flaresolverr_url="http://x:8191",
                          flaresolverr_fallback=fallback, wayback_fallback=False)
    monkeypatch.setattr(s, "_via_curl", lambda method, url, **kw: _make_response(
        url, content=_FASTLY.encode()))
    monkeypatch.setattr(s, "_via_flaresolverr", lambda url, proxy=None: _make_response(
        url, content=b"<title>Search</title>solved"))
    if fallback:
        assert s.get("https://bandcamp.com/search").text.endswith("solved")
    else:
        with pytest.raises(RuntimeError, match="challenge"):
            s.get("https://bandcamp.com/search")


def test_unclosed_titles_do_not_stall_the_check():
    start = time.perf_counter()
    assert not is_blocked("<title>" * 20_000)
    assert time.perf_counter() - start < 1


class _RedirectAdapter(requests.adapters.BaseAdapter):
    """Answers ``/start`` with a 302 and records the timeout of each hop."""

    def __init__(self):
        super().__init__()
        self.seen = []

    def send(self, request, **kwargs):
        self.seen.append((request.method, request.path_url, kwargs.get("timeout")))
        moved = request.path_url == "/start"
        r = _make_response(request.url, content=b"ok", status=302 if moved else 200,
                           headers={"Location": "/end"} if moved else {})
        r.request = request
        return r

    def close(self):
        pass


def _redirect_session(**kwargs):
    session = CloudflareSession(mode="requests", **kwargs)
    adapter = _RedirectAdapter()
    session.mount("https://", adapter)
    return session, adapter


@pytest.mark.parametrize("method", ["get", "post"])
def test_session_timeout_applies_to_every_hop(method):
    session, adapter = _redirect_session(timeout=12)
    getattr(session, method)("https://x.invalid/start")
    assert [(path, t) for _, path, t in adapter.seen] == [("/start", 12), ("/end", 12)]


@pytest.mark.parametrize("value", [3, None])
def test_request_timeout_beats_session_timeout(value):
    session, adapter = _redirect_session(timeout=12)
    session.get("https://x.invalid/start", timeout=value)
    assert [t for _, _, t in adapter.seen] == [value, value]


def test_no_session_timeout_leaves_requests_unchanged():
    session, adapter = _redirect_session()
    session.get("https://x.invalid/start")
    assert [t for _, _, t in adapter.seen] == [None, None]


class _FakeCurl:
    def __init__(self):
        self.kwargs = []

    def request(self, method, url, **kwargs):
        self.kwargs.append(kwargs)
        return _make_response(url, content=b"ok")


@pytest.mark.parametrize("session_kwargs, request_kwargs, expected", [
    ({"timeout": 12}, {}, {"timeout": 12}),
    ({"timeout": 12}, {"timeout": 3}, {"timeout": 3}),
    ({"timeout": 12}, {"timeout": None}, {"timeout": None}),
    ({}, {}, {}),
])
def test_session_timeout_in_curl_cffi_mode(session_kwargs, request_kwargs, expected):
    session = CloudflareSession(mode="curl_cffi", **session_kwargs)
    session._curl = curl = _FakeCurl()
    session.get("https://x.invalid/", **request_kwargs)
    assert {k: v for k, v in curl.kwargs[0].items() if k == "timeout"} == expected


class _Solver:
    """FlareSolverr at the network edge. It returns the Fastly page unless it is told to wait."""

    cookies = [{"name": "_fs_ch_cp_x", "value": "pass", "domain": "bandcamp.com"},
               {"name": "login", "value": "other", "domain": "bandcamp.com"}]

    def __init__(self, passes=True):
        self.payloads, self.passes = [], passes

    def post(self, url, json, timeout):
        self.payloads.append(json)
        solved = self.passes and "waitInSeconds" in json
        body = {"status": "ok", "solution": {
            "response": "<title>Search</title>solved" if solved else _FASTLY,
            "cookies": self.cookies if solved else []}}
        return _make_response(url, content=dumps(body).encode())


def test_solver_waits_when_it_returns_the_fastly_page(monkeypatch):
    solver = _Solver()
    monkeypatch.setattr(requests, "post", solver.post)
    s = CloudflareSession(mode="flaresolverr", flaresolverr_url="http://x:8191")
    assert s.get("https://bandcamp.com/search").text.endswith("solved")
    assert [p.get("waitInSeconds") for p in solver.payloads] == [None, 3]


def test_a_page_that_needs_no_wait_is_solved_once(monkeypatch):
    solver = _Solver()
    monkeypatch.setattr(requests, "post", lambda url, json, timeout: solver.post(
        url, {**json, "waitInSeconds": 0}, timeout))
    s = CloudflareSession(mode="flaresolverr", flaresolverr_url="http://x:8191")
    s.get("https://example.com/")
    assert len(solver.payloads) == 1


@pytest.mark.parametrize("mode", ["curl_cffi", "requests"])
def test_the_fastly_pass_is_sent_with_the_next_request(monkeypatch, mode):
    with _site() as (url, seen):
        solver = _Solver()
        solver.cookies = [{**c, "domain": "127.0.0.1"} for c in _Solver.cookies]
        monkeypatch.setattr(requests, "post", solver.post)
        s = CloudflareSession(mode=mode, flaresolverr_url="http://x:8191", flaresolverr_fallback=True)
        assert s.get(url).text.endswith("solved")
        assert s.get(url).text == "real page"
        assert seen == ["", "_fs_ch_cp_x=pass"] and len(solver.payloads) == 2
        s.get(url.replace("127.0.0.1", "localhost"))
        assert seen[2] == ""  # another site does not get the pass


def test_a_fastly_page_that_stays_is_an_error(monkeypatch):
    solver = _Solver(passes=False)
    monkeypatch.setattr(requests, "post", solver.post)
    with _site() as (url, _):
        s = CloudflareSession(mode="curl_cffi", flaresolverr_url="http://x:8191",
                              flaresolverr_fallback=True, wayback_fallback=False)
        with pytest.raises(RuntimeError, match="challenge"):
            s.get(url)


def test_a_cloudflare_page_is_not_solved_twice(monkeypatch):
    solver = _Solver()
    monkeypatch.setattr(requests, "post", solver.post)
    monkeypatch.setattr(sys.modules[__name__], "_FASTLY", "<title>Just a moment...</title>")
    with pytest.raises(RuntimeError, match="bot challenge served"):
        CloudflareSession(mode="flaresolverr", flaresolverr_url="http://x:8191").get("https://example.com/")
    assert len(solver.payloads) == 1


@pytest.mark.parametrize("body", [{"status": "ok"}, {"status": "ok", "solution": None}])
def test_a_solver_reply_without_a_solution_is_an_empty_page(monkeypatch, body):
    monkeypatch.setattr(requests, "post", lambda url, json, timeout: _make_response(
        url, content=dumps(body).encode()))
    s = CloudflareSession(mode="flaresolverr", flaresolverr_url="http://x:8191")
    assert s.get("https://example.com/").text == ""


@contextmanager
def _site():
    """A local site that shows the Fastly page until the request holds the pass."""
    seen = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append(self.headers.get("Cookie", ""))
            body = b"real page" if "_fs_ch_cp_x=pass" in seen[-1] else _FASTLY.encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/", seen
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.parametrize("reported,status", [(404, 404), (503, 503), (200, 200), (None, 200)])
def test_flaresolverr_response_has_the_status_the_solver_reports(monkeypatch, reported, status):
    solution = {"response": "<h1>page</h1>"}
    if reported is not None:
        solution["status"] = reported
    reply = SimpleNamespace(raise_for_status=lambda: None,
                            json=lambda: {"status": "ok", "solution": solution})
    monkeypatch.setattr(requests, "post", lambda *args, **kwargs: reply)
    response = CloudflareSession(flaresolverr_url="http://localhost:8191").get("https://example.org/x")

    assert response.status_code == status
    if status >= 400:
        with pytest.raises(requests.HTTPError, match=str(status)):
            response.raise_for_status()


def test_the_session_module_keeps_its_public_names():
    from unblock_requests import credentials, session, wayback
    assert session.is_secret_name is credentials.is_secret_name
    assert session.redact_url_secrets is credentials.redact_url_secrets
    assert session.wayback_raw_url is wayback.wayback_raw_url
