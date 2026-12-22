"""A request that carries a credential is never sent to the Wayback Machine."""
import pytest
import requests

from unblock_requests import CloudflareSession, wayback_html

KEY = "DUMMYSECRET123"
URL = "https://api.example.org/x"
NAMES = ["api_key", "apikey", "key", "token", "access_token", "password", "secret", "sig", "AUTH"]


@pytest.fixture
def sent(monkeypatch):
    urls = []

    def send(self, request, **kwargs):
        urls.append(request.url)
        raise requests.ConnectionError("down", request=request)

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send)
    return urls


def archive(urls):
    return [u for u in urls if "archive.org" in u]


def session(**kwargs):
    return CloudflareSession(mode="requests", wayback_fallback=True, **kwargs)


@pytest.mark.parametrize("name", NAMES)
def test_secret_parameter_keeps_the_original_error(sent, name):
    with pytest.raises(requests.ConnectionError, match="down"):
        session().get(URL, params={name: KEY})
    assert not archive(sent)


@pytest.mark.parametrize("kwargs", [
    {"headers": {"Authorization": f"Bearer {KEY}"}},
    {"headers": {"X-Api-Key": KEY}},
    {"cookies": {"sid": KEY}},
    {"auth": ("user", KEY)},
])
def test_credential_of_the_request(sent, kwargs):
    with pytest.raises(requests.ConnectionError):
        session().get(URL, **kwargs)
    assert not archive(sent)


@pytest.mark.parametrize("prepare", [
    lambda s: s.headers.update({"Cookie": f"id={KEY}"}),
    lambda s: s.cookies.set("id", KEY),
    lambda s: setattr(s, "auth", ("user", KEY)),
])
def test_credential_of_the_session(sent, prepare):
    s = session()
    prepare(s)
    with pytest.raises(requests.ConnectionError):
        s.get(URL)
    assert not archive(sent)


def test_userinfo_and_names_of_the_caller(sent):
    for url, extra in ((f"https://user:{KEY}@api.example.org/x", {}),
                       (f"{URL}?Ticket={KEY}", {"secret_names": ["ticket"]})):
        with pytest.raises(requests.ConnectionError):
            session(**extra).get(url)
    assert not archive(sent)


def test_wayback_mode_sends_nothing_and_names_no_url(sent):
    with pytest.raises(RuntimeError) as info:
        CloudflareSession(mode="wayback").get(URL, params={"api_key": KEY})
    assert not sent and KEY not in str(info.value)


def test_wayback_html_sends_nothing(sent):
    assert wayback_html(f"{URL}?token={KEY}") is None
    assert wayback_html(URL, headers={"Authorization": KEY}) is None
    assert not sent


def test_a_request_without_credential_still_reaches_the_archive(sent):
    s = session()
    s.cookies.set("__cf_bm", "x", domain="api.example.org")
    with pytest.raises(requests.ConnectionError):
        s.get(URL, params={"page": 2})
    assert archive(sent)
