"""A request that carries a credential is never sent to the Wayback Machine."""
import traceback
from pathlib import Path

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


SECRET_NAMES = [
    "api_key", "apikey", "apiKey", "APIKey", "key", "access_key", "app_key", "auth_key",
    "consumer_key", "token", "access_token", "access_token[]", "data[api.key]", "secret",
    "client_secret", "password", "passwd", "pwd", "auth", "oauth", "credential",
    "credentials", "jwt", "sig", "signature", "X-Amz-Signature", "session", "sid",
    "session_id", "sessionid", "jsessionid", "X-Api-Key", "pass", "passphrase",
    "bearer", "APIkey", "XAPIkey", "user_pass",
]
PLAIN_NAMES = ["page", "monkey", "keyboard", "donkey_id", "author", "design", "q", "offset",
               "passenger", "compass", "bypass"]


@pytest.mark.parametrize("name", SECRET_NAMES)
@pytest.mark.parametrize("template", ["?{}=", "?a=1;{}=", "#{}=", "/x;{}="])
def test_a_secret_name_keeps_the_url_from_the_archive(sent, name, template):
    with pytest.raises(requests.ConnectionError) as info:
        session().get(URL + template.format(name) + KEY)
    assert not archive(sent)
    assert KEY not in "".join(traceback.format_exception(info.value))


@pytest.mark.parametrize("name", PLAIN_NAMES)
def test_a_plain_name_still_reaches_the_archive(sent, name):
    with pytest.raises(requests.ConnectionError):
        session().get(URL, params={name: "value"})
    assert archive(sent)


@pytest.mark.parametrize("path, token", [
    ("/v1/9f8B7c6D5e4F3a2B1c0D9e8Fq/feed", "9f8B7c6D5e4F3a2B1c0D9e8Fq"),
    ("/u/AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsaw/getMe", "AAHdqTcvCH1vG"),
    ("/s/Zm9vYmFyYmF6cXV4MTIzNDU2Nzg5MA==", "Zm9vYmFyYmF6"),
])
def test_a_token_in_the_path(sent, path, token):
    with pytest.raises(requests.ConnectionError) as info:
        session().get("https://api.example.org" + path)
    assert not archive(sent)
    assert token not in "".join(traceback.format_exception(info.value))


@pytest.mark.parametrize("on_session", [True, False])
def test_a_private_request(sent, on_session):
    s = session(private=on_session)
    with pytest.raises(requests.ConnectionError) as info:
        s.get("https://api.example.org/u/hunter2", **({} if on_session else {"private": True}))
    assert not archive(sent)
    assert "hunter2" not in str(info.value)
    assert info.value.request.url.endswith("/hunter2")


def test_a_header_name_in_bytes(sent):
    with pytest.raises(requests.ConnectionError):
        session().get(URL, headers={b"X-Api-Key": KEY})
    assert not archive(sent)


def test_the_error_keeps_its_request_for_the_caller(sent):
    with pytest.raises(requests.ConnectionError) as info:
        session().get(URL, params={"api_key": KEY, "page": 2})
    assert KEY in info.value.request.url
    assert KEY not in str(info.value) + repr(info.value.args)


def test_own_errors_name_no_secret():
    s = CloudflareSession(mode="curl_cffi", ip_family="ipv6")
    with pytest.raises(requests.ConnectionError) as info:
        s.get(f"https://user:{KEY}@[::ffff:127.0.0.1]/x?token={KEY}")
    assert KEY not in str(info.value)
    s = CloudflareSession(mode="browserless", browserless_url="http://localhost:1")
    with pytest.raises(requests.exceptions.ProxyError) as info:
        s.get(URL, params={"api_key": KEY}, proxies={"https": "http://proxy.example.org:1"})
    assert KEY not in str(info.value)


def test_an_os_error_with_two_arguments(monkeypatch):
    def send(self, request, **kwargs):
        raise OSError(5, f"cannot read {request.url}")

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send)
    with pytest.raises(OSError) as info:
        CloudflareSession(mode="requests").get(URL, params={"api_key": KEY})
    assert KEY not in str(info.value)


SECRET_REQUESTS = [
    {"data": {"user": "u", "password": KEY}}, {"data": f"user=u&password={KEY}"},
    {"data": [("token", KEY)]}, {"json": {"login": {"apiKey": KEY}}},
    {"data": b"\x00opaque"}, {"files": {"f": b"x"}},
    {"headers": {"Authorization": KEY}}, {"cookies": {"id": KEY}},
    {"params": {"access_key": KEY}}, {"private": True},
]


@pytest.fixture
def proxied(monkeypatch):
    calls = []

    def send(self, request, **kwargs):
        response = requests.Response()
        response.status_code, response.url, response.request = 429, request.url, request
        return response

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send)
    monkeypatch.setenv("UNBLOCK_REQUESTS_PROXY_ON_429", "1")
    monkeypatch.setattr(CloudflareSession, "_via_proxies",
                        lambda self, method, url, **kwargs: calls.append(url))
    return calls


@pytest.mark.parametrize("kwargs", SECRET_REQUESTS)
def test_a_secret_stays_off_the_free_proxies(proxied, kwargs):
    CloudflareSession(mode="requests").post(URL, **kwargs)
    assert not proxied
    CloudflareSession(mode="requests", proxy_secrets=True).post(URL, **kwargs)
    assert proxied


@pytest.mark.parametrize("kwargs", [{}, {"data": {"q": "x"}}, {"json": {"page": 1}},
                                    {"data": "q=x&page=2"}])
def test_a_plain_body_uses_the_free_proxies(proxied, kwargs):
    CloudflareSession(mode="requests").post(URL, **kwargs)
    assert proxied


def test_a_masked_error_keeps_its_message(monkeypatch):
    def send(self, request, **kwargs):
        raise requests.ConnectionError(f"cannot reach {request.url}", request=request)

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send)
    with pytest.raises(requests.ConnectionError) as info:
        session().get(URL, params={"api_key": KEY})
    assert str(info.value) == f"cannot reach {URL}?api_key=***"


PUBLIC_URLS = (Path(__file__).parent / "fixtures" / "public_urls.txt").read_text().split()


def test_public_urls_reach_the_archive(sent):
    """Wiki titles, slugs, release pages, images and hashes are not tokens."""
    skipped = []
    for url in PUBLIC_URLS:
        del sent[:]
        with pytest.raises(requests.ConnectionError):
            session().get(url)
        if not archive(sent):
            skipped.append(url)
    assert skipped == []
