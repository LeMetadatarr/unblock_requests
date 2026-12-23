"""A caller's time limit on a solve, a wrong transport variable, a program that
replaces ``requests.Session``, and a deeply nested JSON reply."""
import functools
import json
import logging
import subprocess
import sys

import pytest
import requests

from unblock_requests import CloudflareSession

URL = "https://site.test/x"
ORIGINAL = requests.sessions.Session
CHALLENGE = "<html><head><title>Just a moment...</title></head><body></body></html>"


def reply(body: str, status: int = 200) -> requests.Response:
    r = requests.Response()
    r.status_code, r._content = status, body.encode()
    r.headers["Content-Type"] = "text/html"
    return r


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for name in ("TRANSPORT", "FLARESOLVERR_URL", "FLARESOLVERR_FALLBACK", "FLARESOLVERR_TIMEOUT",
                 "WAYBACK_FALLBACK", "PROXY_ON_429"):
        monkeypatch.delenv(f"UNBLOCK_REQUESTS_{name}", raising=False)


@pytest.fixture
def solver(monkeypatch):
    """Records ``(maxTimeout, HTTP timeout)`` of each solve."""
    class Solver(list):
        page = "<html><body>page</body></html>"

    asked = Solver()

    def post(url, json, timeout):
        asked.append((json["maxTimeout"], timeout))
        return reply(dumps({"status": "ok", "solution": {"response": asked.page, "status": 200}}))

    dumps = json.dumps
    monkeypatch.setattr(requests, "post", post)
    return asked


def in_solver_mode(**kwargs):
    return CloudflareSession(mode="flaresolverr", flaresolverr_url="http://solver.test", **kwargs)


@pytest.mark.parametrize("session_kwargs, request_kwargs, wait, http", [
    ({}, {}, 60000, 90),
    ({}, {"timeout": None}, 60000, 90),
    ({}, {"timeout": 5}, 5000, 5),
    ({"timeout": 5}, {}, 60000, 90),  # the session default is for direct requests
    ({"timeout": 5}, {"timeout": 8}, 8000, 8),
    ({}, {"timeout": (2, 7)}, 7000, (2, 7)),
    ({}, {"timeout": 75}, 60000, 75),
    ({}, {"timeout": 500}, 60000, 90),
    ({"flaresolverr_timeout_ms": 3000}, {"timeout": 8}, 3000, 8),
])
def test_the_limit_of_the_caller_caps_a_solve(solver, session_kwargs, request_kwargs, wait, http):
    in_solver_mode(**session_kwargs).get(URL, **request_kwargs)
    (got_wait, got_http), = solver
    assert wait - 100 <= got_wait <= wait
    if isinstance(http, tuple):
        assert got_http[0] == http[0] and http[1] - 0.1 <= got_http[1] <= http[1]
    else:
        flat = got_http[1] if isinstance(got_http, tuple) else got_http
        assert http - 0.1 <= flat <= http


def test_the_second_solve_of_a_fastly_page_has_the_time_that_is_left(solver, monkeypatch):
    solver.page = "<html><head><title>Client Challenge</title></head><body></body></html>"
    clock = iter([100.0, 100.0, 104.0])
    monkeypatch.setattr("unblock_requests.flaresolverr.time.monotonic", lambda: next(clock))
    with pytest.raises(RuntimeError):
        in_solver_mode().get(URL, timeout=10)
    assert [wait for wait, _ in solver] == [10000, 6000]


def test_the_limit_caps_the_solve_of_a_blocked_page(solver, monkeypatch):
    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send",
                        lambda self, request, **kw: reply(CHALLENGE, 403))
    CloudflareSession(mode="requests", flaresolverr_url="http://solver.test",
                      flaresolverr_fallback=True).get(URL, timeout=4)
    assert 3900 <= solver[0][0] <= 4000


def test_a_wrong_transport_variable_warns_once_and_the_request_goes_out(monkeypatch, caplog):
    monkeypatch.setenv("UNBLOCK_REQUESTS_TRANSPORT", "Waybakc")
    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send",
                        lambda self, request, **kw: reply("direct"))
    session = CloudflareSession()
    with caplog.at_level(logging.WARNING, "unblock_requests"):
        assert [session.get(URL).text, session.get(URL).text] == ["direct", "direct"]
    message, = [r.getMessage() for r in caplog.records]
    assert "UNBLOCK_REQUESTS_TRANSPORT" in message and "'Waybakc'" in message
    assert "browserless, curl_cffi, flaresolverr, requests, wayback" in message


@pytest.mark.parametrize("value, kwargs", [("REQUESTS", {}), ("", {"mode": "requests"}),
                                           ("nonsense", {"mode": "requests"})])
def test_a_valid_or_unused_variable_does_not_warn(monkeypatch, caplog, value, kwargs):
    monkeypatch.setenv("UNBLOCK_REQUESTS_TRANSPORT", value)
    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send",
                        lambda self, request, **kw: reply("direct"))
    CloudflareSession(**kwargs).get(URL)
    assert not caplog.records


ARCHIVE = {"archived_snapshots": {"closest": {
    "available": True, "url": "http://web.archive.org/web/20250101000000/https://site.test/x"}}}


@pytest.fixture
def archive(monkeypatch):
    """The network: the site is down, the archive answers. Records each sender."""
    senders = []

    def send(self, request, **kwargs):
        if "archive.org" not in request.url:
            raise requests.ConnectionError("down")
        senders.append(request.url)
        return reply(json.dumps(ARCHIVE) if "/wayback/available" in request.url else "kept")

    class Loop(BaseException):
        pass

    real, depth = CloudflareSession._via_wayback, []

    def guarded(self, *args):
        depth.append(1)
        if len(depth) > 3:
            raise Loop("the archive request came back into the library")
        return real(self, *args)

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send)
    monkeypatch.setattr(CloudflareSession, "_via_wayback", guarded)
    return senders


class Sub(CloudflareSession):
    pass


@pytest.mark.parametrize("patch", [CloudflareSession, Sub, functools.partial(CloudflareSession),
                                   lambda: CloudflareSession()],
                         ids=["class", "subclass", "partial", "factory"])
def test_the_patched_name_and_wayback_mode(monkeypatch, archive, patch):
    monkeypatch.setenv("UNBLOCK_REQUESTS_TRANSPORT", "wayback")
    session = CloudflareSession()
    monkeypatch.setattr(requests, "Session", patch)
    assert session.get(URL).text == "kept"


def test_the_patched_name_and_a_solver_url(monkeypatch, archive, solver):
    monkeypatch.setenv("UNBLOCK_REQUESTS_FLARESOLVERR_URL", "http://solver.test")
    monkeypatch.setenv("UNBLOCK_REQUESTS_WAYBACK_FALLBACK", "1")
    solver.page = CHALLENGE
    session = CloudflareSession()
    monkeypatch.setattr(requests, "Session", CloudflareSession)
    assert session.get(URL).text == "kept"
    assert len(solver) == 1


def test_a_class_of_the_caller_still_sends_the_archive_requests(monkeypatch, archive):
    seen = []

    class Mine(ORIGINAL):
        def request(self, method, url, **kwargs):
            seen.append(url)
            return super().request(method, url, **kwargs)

    session = CloudflareSession(mode="wayback")
    monkeypatch.setattr(requests, "Session", Mine)
    assert session.get(URL).text == "kept"
    assert len(seen) == len(archive) == 2


class Mine(ORIGINAL):
    pass


@pytest.mark.parametrize("patch, made", [(CloudflareSession, ORIGINAL), (Mine, Mine)],
                         ids=["own-class", "class-of-the-caller"])
def test_the_session_of_a_429_retry(monkeypatch, patch, made):
    anon = pytest.importorskip("anon_requests")
    sessions = []

    class Rotating:
        def __init__(self, session_factory, **kwargs):
            sessions.append(session_factory())
            self.headers = sessions[0].headers

        def request(self, method, url, **kwargs):
            return reply("proxied")

        def close(self):
            pass

    monkeypatch.setattr(anon, "RotatingProxySession", Rotating)
    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send",
                        lambda self, request, **kw: reply("slow down", 429))
    monkeypatch.setenv("UNBLOCK_REQUESTS_PROXY_ON_429", "1")
    session = CloudflareSession(mode="requests")
    monkeypatch.setattr(requests, "Session", patch)
    assert session.get(URL).text == "proxied"
    assert [type(s) for s in sessions] == [made]


def test_a_name_replaced_before_the_import():
    code = """
import requests
class Mine(requests.Session):
    pass
requests.Session = Mine
from unblock_requests import CloudflareSession
from unblock_requests.session import _own_session
assert issubclass(CloudflareSession, Mine) and type(_own_session()) is Mine
requests.Session = CloudflareSession
assert type(_own_session()) is requests.sessions.Session
"""
    subprocess.run([sys.executable, "-c", code], check=True, timeout=60)


def test_a_deeply_nested_json_reply_is_returned(solver):
    solver.page = f"<html><body><pre>{'[' * 200000}{']' * 200000}</pre></body></html>"
    assert in_solver_mode().get(URL).text == solver.page
