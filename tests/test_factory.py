"""Tests for the shared scraper session factory."""
import requests

from unblock_requests import CloudflareSession, make_session


def test_make_session_builds_a_session_for_the_client_env_prefix():
    session = make_session(env_prefix="RADIOSOMA")

    assert isinstance(session, CloudflareSession)
    assert session.env_prefix == "RADIOSOMA"


def test_make_session_default_timeout_is_overridable(monkeypatch):
    timeouts = []

    def fake_request(self, method, url, **kwargs):
        timeouts.append(kwargs.get("timeout"))
        response = requests.Response()
        response.status_code = 200
        response.url = url
        response._content = b"ok"
        response._content_consumed = True
        return response

    monkeypatch.setattr(requests.Session, "request", fake_request)
    session = make_session(mode="requests", timeout=12)

    session.get("https://example.com")
    session.get("https://example.com", timeout=3)

    assert timeouts == [12, 3]
