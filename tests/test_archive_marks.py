"""An archived reply says so, and the archive has its own timeout."""
import copy
import json
import logging
import pickle
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest
import requests

import unblock_requests.session as us
from unblock_requests import CloudflareSession, wayback_html
from unblock_requests.base import _make_response

STAMP = "20200102030405"


class _Handler(BaseHTTPRequestHandler):
    answer_stamp = True

    def log_message(self, *args):
        pass

    def do_GET(self):
        if self.path.startswith(("/moved", "/forged")):
            self.send_response(302 if self.path.startswith("/moved") else 200)
            self.send_header("Location", "/forged")
            self.send_header("X-Unblock-Archive-Url", "forged")
            self.send_header("x-unblock-archive-timestamp", "forged")
            self.end_headers()
            return
        root = f"http://127.0.0.1:{self.server.server_port}"
        if self.path.startswith("/available"):
            closest = {"available": True, "url": f"{root}/web/{STAMP}/{root}/page"}
            if self.answer_stamp:
                closest["timestamp"] = STAMP
            body = json.dumps({"archived_snapshots": {"closest": closest}})
        elif self.path.startswith("/blocked"):
            body = "<html><head><title>Just a moment...</title></head></html>"
        else:
            body = "page"
        self.send_response(403 if self.path.startswith("/blocked") else 200)
        self.send_header("Content-Type", "text/html")
        self.send_header("cf-mitigated" if "blocked" in self.path else "x-live", "challenge")
        self.end_headers()
        self.wfile.write(body.encode())


@pytest.fixture
def root(monkeypatch):
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy",
                 "https_proxy", "all_proxy"):
        monkeypatch.delenv(name, raising=False)
    server = HTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    address = f"http://127.0.0.1:{server.server_port}"
    monkeypatch.setattr(us, "_WAYBACK_AVAILABLE_API", f"{address}/available")
    yield address
    server.shutdown()
    server.server_close()


def marks(response):
    return response.archive_url, response.archive_timestamp


def snapshot(root):
    return f"{root}/web/{STAMP}/{root}/page", STAMP


@pytest.mark.parametrize("answer_stamp", [True, False])
def test_the_wayback_mode_marks_the_copy(root, monkeypatch, answer_stamp):
    monkeypatch.setattr(_Handler, "answer_stamp", answer_stamp)
    reply = CloudflareSession(mode="wayback").get(f"{root}/page")
    assert (reply.status_code, reply.url) == (200, f"{root}/page")
    assert marks(reply) == snapshot(root)


def test_the_fallback_marks_the_copy(root):
    s = CloudflareSession(mode="requests", wayback_fallback=True)
    assert marks(s.get(f"{root}/blocked")) == snapshot(root)


def test_a_live_reply_has_no_marks(root, monkeypatch):
    s = CloudflareSession(mode="requests")
    assert marks(s.get(f"{root}/page")) == (None, None)
    prepared = s.prepare_request(requests.Request("GET", f"{root}/page"))
    assert marks(s.send(prepared)) == (None, None)
    curl = CloudflareSession(mode="curl_cffi")
    monkeypatch.setattr(curl, "_via_curl",
                        lambda method, url, **kw: _make_response(url, content=b"live"))
    assert marks(curl.get(f"{root}/page")) == (None, None)


@pytest.mark.parametrize("kwargs, waited", [
    ({}, 30.0),
    ({"wayback_timeout": 5}, 5),
    ({"timeout": 1}, 30.0),  # the timeout of the caller is for the live request
])
def test_the_archive_has_its_own_timeout(monkeypatch, kwargs, waited):
    seen = []
    monkeypatch.setattr(us, "wayback_html",
                        lambda url, **kw: seen.append(kw["timeout"]) or "<p>copy</p>")
    reply = CloudflareSession(mode="wayback", **kwargs).get("http://a.example/", timeout=2)
    assert seen == [waited]
    assert marks(reply) == (None, None)  # a patched lookup names no snapshot


@pytest.mark.parametrize("again", [
    lambda page: pickle.loads(pickle.dumps(page)), copy.copy, copy.deepcopy],
    ids=["pickle", "copy", "deepcopy"])
def test_the_page_of_wayback_html_can_be_copied(root, again):
    page = wayback_html(f"{root}/page")
    copied = again(page)
    assert (copied, copied.archive_url, copied.archive_timestamp) == (
        "page", page.archive_url, STAMP)


def named(response):
    return (response.headers.get("X-Unblock-Archive-Url"),
            response.headers.get("X-Unblock-Archive-Timestamp"))


@pytest.mark.parametrize("again", [
    lambda reply: pickle.loads(pickle.dumps(reply)), copy.copy, copy.deepcopy],
    ids=["pickle", "copy", "deepcopy"])
def test_the_headers_name_the_copy_also_after_a_copy_of_the_reply(root, again):
    reply = CloudflareSession(mode="wayback").get(f"{root}/page")
    assert named(again(reply)) == snapshot(root)


@pytest.mark.parametrize("mode", ["requests", "curl_cffi"])
def test_a_site_cannot_forge_the_headers_of_a_copy(root, mode):
    reply = CloudflareSession(mode=mode).get(f"{root}/forged")
    assert named(reply) == (None, None)


def test_each_reply_of_a_redirect_has_the_marks(root):
    s = CloudflareSession(mode="requests")
    for reply in (s.get(f"{root}/moved"),
                  s.send(s.prepare_request(requests.Request("GET", f"{root}/moved")))):
        assert [r.status_code for r in reply.history] == [302]
        for one in (*reply.history, reply):
            assert (marks(one), named(one)) == ((None, None), (None, None))


def test_the_fallback_warns_once_for_each_archived_reply(root, caplog):
    s = CloudflareSession(mode="requests", wayback_fallback=True)
    with caplog.at_level(logging.WARNING):
        s.get(f"{root}/blocked?page=2")
        s.get(f"{root}/page")
        with pytest.raises(RuntimeError):  # a token never goes to the archive
            s.get(f"{root}/blocked/Zq8xK2mN7pL4vR9tB3wY6cH1")
    said = [r.getMessage() for r in caplog.records if "archived" in r.getMessage()]
    assert said == [f"the live request failed, so an archived page answers for "
                    f"{root}/blocked?page=2"]


@pytest.mark.parametrize("mode", ["wayback", "requests"])
def test_no_fallback_warning_without_a_fallback(root, mode, caplog):
    with caplog.at_level(logging.WARNING):
        CloudflareSession(mode=mode).get(f"{root}/page")
    assert not [r for r in caplog.records if "archived" in r.getMessage()]
