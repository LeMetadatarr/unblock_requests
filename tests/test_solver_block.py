"""``flaresolverr`` mode: a solved page that is still a challenge or block page."""
import json
from pathlib import Path

import pytest
import requests

from unblock_requests import CloudflareSession

URL = "https://site.test/x"
FASTLY = (Path(__file__).parent / "fixtures" / "fastly_client_challenge.html").read_text("utf-8")
BLOCKED = "<html><head><title>Access Denied</title></head><body>Access Denied</body></html>"


@pytest.fixture
def solver(monkeypatch):
    """The solver at the network edge: it answers with ``solver.page``."""
    class Solver:
        page, status, asked = BLOCKED, 200, 0

        def post(self, url, json, timeout):
            self.asked += 1
            reply = requests.Response()
            reply.status_code = 200
            reply._content = dumps({"status": "ok", "solution": {
                "response": self.page, "status": self.status}}).encode()
            return reply

    dumps = json.dumps
    solver = Solver()
    monkeypatch.setattr(requests, "post", solver.post)
    return solver


@pytest.fixture
def archive(monkeypatch):
    asked = []

    def lookup(self, url, proxies=None):
        asked.append(url)
        page = requests.Response()
        page.status_code, page._content = 200, b"archived"
        return page

    monkeypatch.setattr(CloudflareSession, "_via_wayback", lookup)
    return asked


def session(**kwargs):
    return CloudflareSession(mode="flaresolverr", flaresolverr_url="http://solver.test", **kwargs)


@pytest.mark.parametrize("page, status", [
    (FASTLY, 200),
    ("<html><head><title>Just a moment...</title></head><body></body></html>", 403),
    (BLOCKED, 200),
], ids=["fastly", "cloudflare", "block"])
def test_a_challenge_that_stays_is_an_error(solver, archive, page, status):
    solver.page, solver.status = page, status
    with pytest.raises(RuntimeError) as error:
        session(wayback_fallback=False).get(URL)
    assert str(error.value) == "bot challenge served"
    assert (error.value.response.text, error.value.response.status_code) == (page, status)
    assert not archive


def test_the_archive_runs_before_the_error(solver, archive):
    assert session(wayback_fallback=True).get(URL).text == "archived"
    assert archive == [URL]


def test_a_request_with_a_credential_does_not_go_to_the_archive(solver, archive):
    with pytest.raises(RuntimeError, match="bot challenge served"):
        session(wayback_fallback=True).get(URL, params={"token": "dummy"})
    assert not archive


def test_the_free_proxies_are_tried_before_the_error(solver, monkeypatch):
    proxied = requests.Response()
    proxied.status_code, proxied._content = 200, b"proxied"
    monkeypatch.setattr(CloudflareSession, "_proxy_on_429", lambda self: True)
    monkeypatch.setattr(CloudflareSession, "_via_proxies", lambda self, method, url, **kw: proxied)
    solver.status = 429
    assert session().get(URL).text == "proxied"
    monkeypatch.setattr(CloudflareSession, "_via_proxies", lambda self, method, url, **kw: None)
    with pytest.raises(RuntimeError, match="bot challenge served"):
        session().get(URL)


@pytest.mark.parametrize("page, status", [
    ("<html><head><title>Rows</title></head><body>rows</body></html>", 200),
    ("<html><body>not found</body></html>", 404),
    # the browser shows a JSON reply as a page: a title in it is not a block
    ('<html><head></head><body><pre>{"title": "Access Denied"}</pre></body></html>', 200),
    ('<html><head><meta name="color-scheme" content="light dark"></head><body>'
     '<pre style="word-wrap: break-word;">[{"t": "403 Forbidden &amp; more"}]</pre>'
     '<div class="json-formatter-container"></div></body></html>', 200),
], ids=["page", "404", "json", "json-view"])
def test_a_page_is_returned(solver, page, status):
    solver.page, solver.status = page, status
    response = session().get(URL)
    assert (response.text, response.status_code) == (page, status)


def as_text(body):
    """How the browser of the solver shows a reply that is not HTML."""
    return ('<html><head></head><body><pre style="word-wrap: break-word; white-space: pre-wrap;">'
            f"{body}</pre></body></html>")


@pytest.mark.parametrize("body", [
    "User-agent: *\n# 403 forbidden pages\nDisallow: /private\n",
    "id,title\n1,Access Denied\n",
    '{"t": "Access Denied"}\n{"t": "b"}\n',
    'callback({"title": "Access Denied"});',
    "Access Denied",
], ids=["robots", "csv", "json-lines", "jsonp", "text"])
def test_a_reply_that_is_not_html_is_returned(solver, body):
    solver.page = as_text(body)
    assert session().get(URL).text == as_text(body)


def test_text_in_a_pre_that_is_not_json_is_judged(solver):
    solver.page = "<html><body><pre>403 Forbidden</pre></body></html>"
    with pytest.raises(RuntimeError, match="bot challenge served"):
        session().get(URL)


def test_another_method_keeps_the_block_page(monkeypatch):
    reply = requests.Response()
    reply.status_code, reply._content = 200, BLOCKED.encode()
    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", lambda self, request, **kw: reply)
    assert session().post(URL).text == BLOCKED
