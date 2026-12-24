"""``wayback`` mode answers GET and HEAD from the archive and sends no other method."""
import pytest
from requests.adapters import HTTPAdapter

from unblock_requests import CloudflareSession

URL = "https://site.test/form"


@pytest.fixture
def sent(monkeypatch):
    """Each request that would leave: to the archive, or to the live site."""
    sent = []

    def archive(url, **kwargs):
        sent.append("archive")
        return "<p>archived</p>"

    def live(*args, **kwargs):
        sent.append("live")
        raise AssertionError("a request went to the live site")

    monkeypatch.setattr("unblock_requests.session.wayback_html", archive)
    monkeypatch.setattr(HTTPAdapter, "send", live)
    return sent


@pytest.mark.parametrize("credential", [{}, {"auth": ("user", "secret-word")}], ids=["plain", "credential"])
@pytest.mark.parametrize("method", ["POST", "put", "PATCH", "DELETE", "OPTIONS"])
def test_another_method_raises_and_nothing_is_sent(sent, method, credential):
    with pytest.raises(RuntimeError, match=f"wayback mode sends only GET and HEAD, not {method.upper()}"):
        CloudflareSession(mode="wayback").request(method, URL, data={"a": "1"}, **credential)
    assert sent == []


def test_the_transport_variable_gives_the_same_error(sent, monkeypatch):
    monkeypatch.setenv("UNBLOCK_REQUESTS_TRANSPORT", "wayback")
    with pytest.raises(RuntimeError, match="not POST"):
        CloudflareSession().post(URL, json={"a": 1})
    assert sent == []


@pytest.mark.parametrize("method", ["get", "head"])
def test_get_and_head_get_the_archived_page(sent, method):
    reply = getattr(CloudflareSession(mode="wayback"), method)(URL)
    assert (reply.status_code, reply.text, sent) == (200, "<p>archived</p>", ["archive"])
