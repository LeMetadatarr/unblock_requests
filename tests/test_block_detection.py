"""A block phrase in a normal page is not a block. No network."""
import json

import pytest
import requests

from unblock_requests import CloudflareSession, is_blocked, is_challenge
from unblock_requests.session import _make_response

TITLES = [
    "Access Denied | The Band", "Just a Moment | The Band", "Attention Required | The Band",
    "Permission Denied | The Band", "Request Blocked - 403 | The Band",
    "You Have Been Blocked | The Band", "Verify You Are Human | The Band",
    "Pardon Our Interruption | The Band", "Robot or Human? | The Band", "Client Challenge",
]
BODY = "<p>" + "Lyrics and credits of the track. " * 40 + "</p>"
# a real Cloudflare site adds this script to its normal pages
JSD = '<script src="/cdn-cgi/challenge-platform/scripts/jsd/main.js"></script>'


def _page(title, body=BODY):
    return f"<html><head><title>{title}</title></head><body>{body}{JSD}</body></html>"


def _detected(text):
    return is_blocked(text) or is_challenge(text)


@pytest.mark.parametrize("title", TITLES)
def test_a_normal_page_with_a_block_title_is_a_page(title):
    assert not _detected(_page(title))


@pytest.mark.parametrize("text", [
    "<p>access denied</p>", "<p>Just a moment, the story starts here.</p>",
])
def test_a_short_article_with_a_block_phrase_is_a_page(text):
    assert not _detected(_page("Story", text + BODY))


@pytest.mark.parametrize("page", [
    "<title>Access Denied</title><h1>Access Denied</h1>You don't have permission.",
    "<title>Just a moment...</title><noscript>Enable JavaScript.</noscript>",
    _page("Attention Required! | Cloudflare", '<div id="cf-error-details">' + BODY + "</div>"),
    _page("Access Denied", BODY + "Reference https://errors.edgesuite.net/18.1"),
    _page("Just a moment...", BODY + "<script>window._cf_chl_opt={}</script>"),
    # much script and no text
    "<title>Access Denied</title><script>" + "var a = '<p>';" * 200 + "</script>",
])
def test_a_block_page_with_status_200_is_found(page):
    assert _detected(page)


def _session(monkeypatch, reply, **kwargs):
    session = CloudflareSession(mode="curl_cffi", wayback_fallback=False, **kwargs)
    monkeypatch.setattr(session, "_via_curl", lambda *a, **k: reply)
    return session


def _reply(page, status=200):
    return _make_response("http://site.invalid/", content=page.encode(), status=status)


@pytest.mark.parametrize("title", TITLES)
def test_a_get_returns_the_page(monkeypatch, title):
    session = _session(monkeypatch, _reply(_page(title)))
    assert BODY in session.get("http://site.invalid/").text


@pytest.mark.parametrize("status", [403, 429, 503])
def test_a_refusing_status_is_a_second_sign(monkeypatch, status):
    session = _session(monkeypatch, _reply(_page("Access Denied | The Band"), status))
    with pytest.raises(RuntimeError, match="challenge"):
        session.get("http://site.invalid/")


@pytest.mark.parametrize("title", ["Access Denied | The Band", "Just a Moment | The Band"])
def test_the_solver_answer_is_judged_by_its_content(monkeypatch, title):
    """FlareSolverr reports 200 for every page."""
    answer = json.dumps({"status": "ok", "solution": {"response": _page(title), "status": 200}})
    monkeypatch.setattr(requests, "post", lambda *a, **k: _make_response(
        "http://solver.invalid/v1", content=answer.encode()))
    session = _session(monkeypatch, _reply("refused", 403),
                       flaresolverr_url="http://solver.invalid", flaresolverr_fallback=True)
    assert BODY in session.get("http://site.invalid/").text
