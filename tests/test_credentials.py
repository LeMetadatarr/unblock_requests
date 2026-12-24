"""A request that carries a credential is never sent to the Wayback Machine."""
import io
import traceback
from pathlib import Path

import pytest
from http.server import BaseHTTPRequestHandler, HTTPServer
import types
import threading
import sys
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
    {"auth": ("user", KEY)},
])
def test_credential_of_the_request(sent, kwargs):
    with pytest.raises(requests.ConnectionError):
        session().get(URL, **kwargs)
    assert not archive(sent)


@pytest.mark.parametrize("prepare", [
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
    {"headers": {"Authorization": KEY}}, {"cookies": {"sid": KEY}},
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


class Archive:
    """A site that refuses, and a Wayback Machine that records what it gets."""

    def __init__(self, monkeypatch):
        self.got = []

        def send(adapter, request, **kwargs):
            if "archive.org" not in request.url:
                raise requests.ConnectionError("down")
            self.got.append(request)
            response = requests.Response()
            response.status_code, response.url = 200, request.url
            body = (b'{"archived_snapshots": {"closest": {"available": true, '
                    b'"url": "http://web.archive.org/web/2020/https://example.org/"}}}'
                    if "available" in request.url else b"<html>kept page</html>")
            response.raw = io.BytesIO(body)
            return response

        monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send)

    def saw(self):
        return "".join(f"{r.url} {dict(r.headers)} {r.body}" for r in self.got)


@pytest.fixture
def fake_archive(monkeypatch):
    return Archive(monkeypatch)


@pytest.mark.parametrize("prepare, kwargs", [
    (lambda s: s.cookies.set("sid", KEY), {}),
    (lambda s: s.cookies.set("sid", KEY, domain="api.example.org"), {}),
    (lambda s: s.headers.update({"Cookie": f"sid={KEY}"}), {}),
    (lambda s: None, {"cookies": {"sid": KEY}}),
    (lambda s: None, {"headers": {"Cookie": f"sid={KEY}"}, "data": {"password": KEY}}),
    (lambda s: s.headers.update({"Referer": f"https://api.example.org/?q={KEY}"}), {}),
])
def test_the_archive_gets_the_url_and_nothing_of_the_caller(fake_archive, prepare, kwargs):
    s = session()
    prepare(s)
    assert s.get(URL, **kwargs).text == "<html>kept page</html>"
    assert fake_archive.got and KEY not in fake_archive.saw()
    assert all("Cookie" not in r.headers and r.body is None for r in fake_archive.got)


YT_COOKIES = {"CONSENT": "YES+cb", "SOCS": "CAESEwgDEgk0ODE3Nzk3MjQaAmVuIAEaBgiA_LyaBg"}
PH_COOKIES = {"accessAgeDisclaimerPH": "1", "cookiesBannerSeen": "1", "age_verified": "1"}
CHANNEL = "https://www.youtube.com/channel/UCq6OAftTQOuUBRdtUDq5SUA"


@pytest.mark.parametrize("url", [
    CHANNEL, CHANNEL + "/videos", "https://www.youtube.com/playlist?list=PLzGHKb8i9vTzc",
])
def test_tutubo_consent_cookies_per_request(fake_archive, url):
    session().get(url, headers={"Accept-Language": "en-US,en;q=0.9"}, cookies=YT_COOKIES,
                  timeout=30)
    assert fake_archive.got and "CAESEw" not in fake_archive.saw()


@pytest.mark.parametrize("headers", [{}, {"X-Requested-With": "XMLHttpRequest"}])
def test_pypornhub_age_cookies_on_the_session(fake_archive, headers):
    s = session()
    s.headers.update({"Accept-Language": "en-US,en;q=0.9", **headers})
    s.cookies.update(PH_COOKIES)
    s.cookies.set("KEY", "1*2:3:4:1", domain="www.example.org", path="/")
    s.get("https://www.example.org/video/search?search=x&page=2")
    assert fake_archive.got
    assert not any("Cookie" in r.headers for r in fake_archive.got)
    assert "age_verified" not in fake_archive.saw()


@pytest.mark.parametrize("cookies", [YT_COOKIES, PH_COOKIES])
def test_consent_and_age_cookies_use_the_free_proxies(proxied, cookies):
    CloudflareSession(mode="requests").get(URL, cookies=cookies)
    assert proxied


@pytest.mark.parametrize("name", [
    "session", "sid", "SID", "PHPSESSID", "JSESSIONID", "SAPISID", "__Secure-3PSID", "SIDCC",
    "LOGIN_INFO", "auth_token", "jwt", "VISITOR_INFO1_LIVE",
])
@pytest.mark.parametrize("how", ["request", "header"])
def test_a_login_cookie_stays_off_the_free_proxies(proxied, name, how):
    s = CloudflareSession(mode="requests")
    kwargs = {}
    if how == "request":
        kwargs["cookies"] = {name: KEY}
    else:
        kwargs["headers"] = {"Cookie": f"a=1; {name}={KEY}"}
    s.get(URL, **kwargs)
    assert not proxied


def _with_cookie(how, name):
    s = CloudflareSession(mode="requests")
    header = f"a_consent=1; {name}={KEY}"
    kwargs = {}
    if how == "request dict":
        kwargs["cookies"] = {name: KEY}
    elif how == "request jar":
        kwargs["cookies"] = requests.cookies.cookiejar_from_dict({name: KEY})
    elif how == "str header":
        kwargs["headers"] = {"Cookie": f"CONSENT=1; {name}={KEY}"}
    elif how == "bytes header":
        kwargs["headers"] = {"Cookie": f"CONSENT=1; {name}={KEY}".encode()}
    elif how == "bytes header name":
        kwargs["headers"] = {b"Cookie": header.encode()}
    else:
        s.headers["cookie"] = f"{name}={KEY}".encode()
    return s, kwargs


HOW = ["request dict", "request jar", "str header",
       "bytes header", "bytes header name", "session header"]


@pytest.mark.parametrize("name", [
    "wordpress_logged_in_abc", "remember_me", "li_at", "xs", "sid", "c_user", "__cf_bm", "KEY",
])
@pytest.mark.parametrize("how", HOW)
def test_an_unknown_cookie_stays_off_the_free_proxies(proxied, caplog, name, how):
    s, kwargs = _with_cookie(how, name)
    s.get(URL, **kwargs)
    assert not proxied
    assert "cookie" in caplog.text and KEY not in caplog.text
    s, kwargs = _with_cookie(how, name)
    s.proxy_secrets = True
    s.get(URL, **kwargs)
    assert proxied


@pytest.mark.parametrize("name", [
    "CONSENT", "SOCS", "accessAgeDisclaimerPH", "cookiesBannerSeen", "age_verified",
    "CookieConsent", "cookieconsent_status", "OptanonConsent", "euconsent-v2", "over18",
])
def test_a_consent_or_age_cookie_uses_the_free_proxies(proxied, name):
    CloudflareSession(mode="requests").get(URL, headers={"Cookie": f"{name}=1".encode()})
    CloudflareSession(mode="requests").get(URL, cookies={name: "1"})
    assert len(proxied) == 2


def test_the_log_names_the_cookie(proxied, caplog):
    CloudflareSession(mode="requests").get(URL, cookies={"li_at": KEY})
    assert "li_at" in caplog.text and KEY not in caplog.text


def test_a_cookie_without_a_name_is_not_logged(proxied, caplog):
    CloudflareSession(mode="requests").get(URL, headers={"Cookie": KEY})
    assert not proxied and KEY not in caplog.text


MALFORMED = [
    f"={KEY}", KEY, f"SOCS=1, xs={KEY}", f"SOCS=1,xs={KEY}", f"SOCS=1 xs={KEY}",
    f"SOCS=1\txs={KEY}", f"SOCS=1\x0bxs={KEY}", f"SOCS=1; ={KEY}", f"SOCS=1; {KEY}",
    f"CONSENT=1;;xs={KEY}", f' SOCS="1, xs={KEY}"',
]


@pytest.mark.parametrize("header", MALFORMED)
@pytest.mark.parametrize("encode", [str, str.encode])
def test_a_header_that_is_not_clean_pairs_is_secret(proxied, caplog, header, encode):
    s = CloudflareSession(mode="requests")
    s.headers["Cookie"] = encode(header)  # requests refuses some of these later
    assert s._private_cookie({}) is not None
    assert KEY not in s._private_cookie({})


@pytest.mark.parametrize("cookies", [
    {"SOCS": f"1, xs={KEY}"}, {"SOCS": f"1 {KEY}"}, {"SOCS": f"1\n{KEY}"},
    {"SOCS": f"1; xs={KEY}"}, {f"SOCS=1; xs": KEY}, {"": KEY},
])
def test_a_cookie_argument_that_is_not_clean_is_secret(proxied, caplog, cookies):
    CloudflareSession(mode="requests").get(URL, cookies=cookies)
    assert not proxied and KEY not in caplog.text


@pytest.mark.parametrize("header", ["SOCS=1", "CONSENT=YES+cb; SOCS=CAE=; over18=1;"])
def test_a_clean_header_of_consent_cookies_uses_the_free_proxies(proxied, header):
    CloudflareSession(mode="requests").get(URL, headers={"Cookie": header})
    assert proxied


@pytest.fixture
def free_proxy(monkeypatch):
    """The real retry code, with a fake anon_requests: what the proxy receives."""
    received = []

    class Proxy(requests.adapters.BaseAdapter):
        def send(self, request, **kwargs):
            received.append(request)
            response = requests.Response()
            response.status_code, response.url, response.request = 200, request.url, request
            return response

        def close(self):
            pass

    class Rotating(requests.Session):
        def __init__(self, **kwargs):
            super().__init__()
            self.trust_env = False
            self.mount("http://", Proxy())
            self.mount("https://", Proxy())

    fake = types.SimpleNamespace(ProxyType=types.SimpleNamespace(SOCKS5=5),
                                 RotatingProxySession=Rotating)
    monkeypatch.setitem(sys.modules, "anon_requests", fake)
    monkeypatch.setenv("UNBLOCK_REQUESTS_PROXY_ON_429", "1")
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy",
                 "all_proxy"):
        monkeypatch.delenv(name, raising=False)
    return received


@pytest.fixture
def limited(monkeypatch):
    def send(self, request, **kwargs):
        response = requests.Response()
        response.status_code, response.url, response.request = 429, request.url, request
        return response

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send)


def test_the_session_jar_never_reaches_a_free_proxy(free_proxy, limited):
    s = CloudflareSession(mode="requests")
    s.cookies.set("sid", KEY)
    s.cookies.set("li_at", KEY, domain="api.example.org")
    assert s.get(URL).status_code == 200
    assert free_proxy and not any("Cookie" in r.headers for r in free_proxy)
    assert not any(KEY in f"{r.url} {r.headers} {r.body}" for r in free_proxy)


def test_tutubo_still_falls_back(free_proxy, limited):
    s = CloudflareSession(mode="requests")
    s.cookies.set("YSC", KEY, domain=".youtube.com")  # set by the site
    r = s.get(CHANNEL, headers={"Accept-Language": "en-US,en;q=0.9"}, cookies=YT_COOKIES,
              timeout=30)
    assert r.status_code == 200
    assert "SOCS=" in free_proxy[0].headers["Cookie"]
    assert KEY not in str(free_proxy[0].headers)


def test_pypornhub_still_falls_back(free_proxy, limited):
    s = CloudflareSession(mode="requests")
    s.headers.update({"Accept-Language": "en-US,en;q=0.9"})
    s.cookies.update(PH_COOKIES)
    s.cookies.set("KEY", "1*2:3:4:1", domain="www.example.org", path="/")
    s.cookies.set("ss", KEY, domain=".example.org")
    assert s.get("https://www.example.org/video/search?search=x&page=2").status_code == 200
    assert free_proxy and "Cookie" not in free_proxy[0].headers


@pytest.mark.parametrize("header, retried", [
    (None, True), ("SOCS=1", True), (f"SOCS=1, xs={KEY}", False), (f"={KEY}", False),
])
def test_real_curl_cffi_against_a_local_server(free_proxy, header, retried):
    pytest.importorskip("curl_cffi")

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(429)
            self.send_header("Set-Cookie", f"YSC={KEY}")
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        s = CloudflareSession(mode="curl_cffi")
        url = f"http://127.0.0.1:{server.server_port}/x"
        headers = {"Cookie": header} if header else {}
        for _ in range(2):  # the second request holds the cookie of the site
            status = s.get(url, headers=headers, timeout=10).status_code
            assert status == (200 if retried else 429)
    finally:
        server.shutdown()
    assert len(free_proxy) == (2 if retried else 0)
    assert not any(KEY in str(r.headers) for r in free_proxy)


def test_a_masked_name_does_not_stop_the_archive(monkeypatch):
    asked = []

    def send(self, request, **kwargs):
        asked.append(request.url)
        raise requests.ConnectionError(f"down: {request.url}", request=request)

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send)
    with pytest.raises(requests.ConnectionError) as error:
        session(masked_names=["Client_ID"]).get(URL, params={"client_id": KEY})
    assert archive(asked)
    assert "client_id=***" in str(error.value) and KEY not in str(error.value)


def test_a_masked_name_is_masked_in_the_log(sent, monkeypatch, caplog):
    page = requests.Response()
    page.status_code, page._content = 200, b"old"
    monkeypatch.setattr(CloudflareSession, "_via_wayback", lambda self, url, proxies=None: page)
    assert session(masked_names=["client_id"]).get(URL, params={"client_id": KEY}).text == "old"
    assert "client_id=***" in caplog.text and KEY not in caplog.text
