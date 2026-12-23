"""``masked_patterns`` and the masks of what the library shows."""
import logging
import pickle
import re
import socket
import traceback

import pytest
import requests

from unblock_requests import CloudflareSession

PATTERN = (r"/s-[A-Za-z0-9]+",)
TRACK = "https://site.test/artist/track/s-Dummy1"
ENCODED = "https%3A%2F%2Fsite.test%2Fartist%2Ftrack%2Fs-Dummy1"
API = "https://api.test/resolve"
# not written in a call: a traceback quotes the source line of the caller
TOKEN_PATH = "artist/track/s-Dummy1"


@pytest.fixture
def down(monkeypatch):
    """The requests that were sent; each fails with a text that quotes its URL."""
    sent = []

    def send(self, request, **kwargs):
        sent.append(request)
        raise requests.ConnectionError(f"down: {request.url}", request=request)

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send)
    return sent


@pytest.fixture
def closed():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return f"127.0.0.1:{s.getsockname()[1]}"


@pytest.mark.parametrize("url, shown", [
    (TRACK, "down: https://site.test/artist/track***"),
    (f"{API}?url={ENCODED}",
     "down: https://api.test/resolve?url=https%3A%2F%2Fsite.test%2Fartist%2Ftrack***"),
    (f"{API}?url={ENCODED}&n=1",
     "down: https://api.test/resolve?url=https%3A%2F%2Fsite.test%2Fartist%2Ftrack***&n=1"),
    (f"{API}?url={ENCODED.replace('%', '%25')}",
     "down: https://api.test/resolve?url=https%253A%252F%252Fsite.test%252Fartist%252Ftrack***"),
    (f"{API}?t=%C3%A9%FF&url={ENCODED}%3Fa%3D1",
     "down: https://api.test/resolve?t=%C3%A9%FF&url="
     "https%3A%2F%2Fsite.test%2Fartist%2Ftrack***%3Fa%3D1"),
    (f"{API}?url={TRACK.replace('s-Dummy1', '%73%2D%44ummy1')}",
     "down: https://api.test/resolve?url=https://site.test/artist/track***"),
])
def test_a_pattern_masks_the_path_in_the_error_only(down, url, shown):
    with pytest.raises(requests.ConnectionError) as error:
        CloudflareSession(mode="requests", masked_patterns=PATTERN).get(url)
    assert str(error.value) == shown
    assert "Dummy1" not in "".join(traceback.format_exception(error.value))
    assert error.value.request.url == down[0].url and "ummy1" in down[0].url


def test_a_pattern_changes_neither_the_archive_address_nor_the_answer(monkeypatch, caplog):
    asked = []
    page = requests.Response()
    page.status_code, page._content = 200, b"old"

    def send(self, request, **kwargs):
        raise requests.ConnectionError("down")

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send)
    monkeypatch.setattr(CloudflareSession, "_via_wayback",
                        lambda self, url, proxies=None: asked.append(url) or page)
    session = CloudflareSession(mode="requests", wayback_fallback=True,
                                masked_patterns=[re.compile(PATTERN[0])])
    with caplog.at_level(logging.WARNING, "unblock_requests"):
        assert session.get(TRACK).text == "old"
    assert asked == [TRACK]
    assert "https://site.test/artist/track***" in caplog.text and "Dummy1" not in caplog.text


@pytest.mark.parametrize("mode", ["requests", "curl_cffi"])
def test_a_refused_connection(closed, mode):
    session = CloudflareSession(mode=mode, masked_patterns=PATTERN)
    with pytest.raises(requests.ConnectionError) as error:
        session.get(f"http://{closed}/{TOKEN_PATH}", timeout=5,
                    headers={"Referer": TRACK, "X-Own": "/s-kept"})
    assert "Dummy1" not in "".join(traceback.format_exception(error.value))
    assert error.value.request.headers["Referer"] == "https://site.test/artist/track***"
    assert error.value.request.headers["X-Own"] == "/s-kept"
    assert error.value.request.url == f"http://{closed}/{TOKEN_PATH}"


@pytest.mark.parametrize("value", [
    "https://user:dummy@a.test/p?token=dummy123&q=1",
    b"https://user:dummy@a.test/p?token=dummy123&q=1",
])
def test_the_credentials_of_a_referer_in_requests_mode(down, value):
    session = CloudflareSession(mode="requests")
    session.headers["Referer"] = value
    with pytest.raises(requests.ConnectionError) as error:
        session.get(API, headers={"X-Own": "a?token=b"})
    headers = error.value.request.headers
    assert headers["referer"] == "https://***@a.test/p?token=***&q=1"
    assert headers["X-Own"] == "a?token=b"
    assert down[0].headers["Referer"] == value and session.headers["Referer"] == value


def test_an_error_without_a_request_stays():
    with pytest.raises(requests.exceptions.MissingSchema):
        CloudflareSession(mode="requests", masked_patterns=PATTERN).get("s-Dummy1")


def test_private_and_a_pattern_for_the_host(down):
    session = CloudflareSession(mode="requests", private=True, masked_patterns=(r"dummy-\w+",))
    with pytest.raises(requests.ConnectionError) as error:
        session.get("https://dummy-user.site.test/p")
    assert str(error.value) == "down: https://***.site.test/***"


def test_matches_that_overlap_and_a_pattern_that_matches_nothing(down):
    session = CloudflareSession(mode="requests", masked_patterns=("x*", "abc", "bcd"))
    with pytest.raises(requests.ConnectionError) as error:
        session.get("https://a.test/abcde")
    assert str(error.value) == "down: https://a.test/***e"


def test_the_error_of_a_streamed_body_masks_a_pattern():
    curl = pytest.importorskip("curl_cffi.requests")
    from unblock_requests.curl import _CurlBody

    class Reply:
        def iter_content(self):
            raise curl.RequestsError(f"curl: (56) reset at ?url={ENCODED.lower()}", 56)
            yield b""

        def close(self):
            pass

    body = _CurlBody(Reply(), frozenset(), (re.compile(PATTERN[0]),))
    with pytest.raises(requests.ConnectionError) as error:
        body.read(1)
    assert "url=https%3a%2f%2fsite.test%2fartist%2ftrack***" in str(error.value)
    assert "dummy1" not in "".join(traceback.format_exception(error.value))


def test_a_pickled_session_keeps_the_patterns():
    session = pickle.loads(pickle.dumps(CloudflareSession(masked_patterns=PATTERN)))
    assert [p.pattern for p in session.masked_patterns] == list(PATTERN)


@pytest.mark.parametrize("patterns, error", [
    (("(",), re.error), ((b"/s-",), TypeError), ((1,), TypeError),
])
def test_a_bad_pattern_fails_when_the_session_is_made(patterns, error):
    with pytest.raises(error):
        CloudflareSession(masked_patterns=patterns)


@pytest.mark.parametrize("option, value", [
    ("secret_names", "client_id"), ("masked_names", "client_id"),
    ("masked_patterns", r"/s-\w+"), ("masked_names", b"client_id"),
    ("masked_patterns", re.compile("a")),
])
def test_one_value_in_place_of_a_list_is_refused(option, value):
    with pytest.raises(TypeError, match=f"{option} takes a list or tuple"):
        CloudflareSession(**{option: value})
