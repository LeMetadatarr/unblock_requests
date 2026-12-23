"""An error of curl_cffi is also the error that requests raises for the same failure."""
import copy
import pickle
import socket
import struct
import threading
import time
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
import requests

from unblock_requests import CloudflareSession
from unblock_requests.curl_errors import as_requests

curl = pytest.importorskip("curl_cffi.requests.exceptions")


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, status, body=b"", **headers):
        self.send_response(status)
        for name, value in headers.items():
            self.send_header(name.replace("_", "-"), value)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = self.path.split("?")[0].rsplit("/", 1)[-1]
        if path == "reset":
            self.connection.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER,
                                       struct.pack("ii", 1, 0))
            self.connection.close()
        elif path == "slow":
            time.sleep(1)
        elif path == "loop":
            self.reply(302, Location="/loop", Content_Length="0")
        elif path == "encoding":
            self.reply(200, b"not gzip at all", Content_Encoding="gzip")
        elif path == "late-encoding":  # the error comes after the first data
            packer = zlib.compressobj(wbits=31)
            start = packer.compress(b"x" * 1000) + packer.flush(zlib.Z_SYNC_FLUSH)
            self.reply(200, start, Content_Encoding="gzip", Content_Type="text/csv")
            self.wfile.flush()
            time.sleep(0.3)
            self.wfile.write(b"\xff" * 100)
        elif path == "cut":
            self.reply(200, b"short", Content_Length="1000")
        elif path == "stall":
            self.reply(200, b"short", Content_Length="1000")
            self.wfile.flush()
            time.sleep(4)


@pytest.fixture(scope="module")
def base():
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()


@pytest.fixture
def closed():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return f"127.0.0.1:{s.getsockname()[1]}"


@pytest.fixture(autouse=True)
def no_environment_proxy(monkeypatch):
    for name in ("http_proxy", "https_proxy", "all_proxy", "no_proxy"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.upper(), raising=False)


E = requests.exceptions
# failure: (URL, arguments, class of curl_cffi (all that dev raises), class of requests)
CASES = {
    "refused": ("http://{closed}/", {}, curl.ConnectionError, E.ConnectionError),
    "reset": ("{base}/reset", {}, curl.ConnectionError, E.ConnectionError),
    "no-reply": ("{base}/none", {}, curl.ConnectionError, E.ConnectionError),
    "dns": ("http://name.invalid/", {}, curl.DNSError, E.ConnectionError),
    "ssl": ("https://{host}/", {}, curl.SSLError, E.SSLError),
    "proxy-refused": ("{base}/x", {"proxies": {"http": "http://{closed}"}},
                      curl.ConnectionError, E.ProxyError),
    "proxy-dns": ("{base}/x", {"proxies": {"http": "http://proxy.invalid:1"}},
                  curl.ProxyError, E.ProxyError),
    "read-timeout": ("{base}/slow", {"timeout": 0.3}, curl.Timeout, E.ReadTimeout),
    "redirect-loop": ("{base}/loop", {}, curl.TooManyRedirects, E.TooManyRedirects),
    "bad-encoding": ("{base}/encoding", {}, curl.HTTPError, E.ContentDecodingError),
    "cut-body": ("{base}/cut", {}, curl.IncompleteRead, E.ChunkedEncodingError),
    "bad-scheme": ("foo://site.invalid/", {}, curl.InvalidSchema, E.InvalidSchema),
}


def check(error, original, expected):
    assert isinstance(error, expected), type(error).__mro__
    assert isinstance(error, original), type(error).__mro__
    assert isinstance(error.__cause__, original)
    assert not isinstance(error.__cause__, requests.RequestException)
    for twin in (copy.copy(error), pickle.loads(pickle.dumps(error))):
        assert type(twin) is type(error)
        assert str(twin) == str(error)
        assert twin.code == error.code


@pytest.mark.parametrize("name", CASES)
def test_the_error_is_both(base, closed, name):
    url, kwargs, original, expected = CASES[name]
    where = {"base": base, "host": base.split("//")[1], "closed": closed}
    url = url.format(**where)
    if "proxies" in kwargs:
        kwargs = {"proxies": {k: v.format(**where) for k, v in kwargs["proxies"].items()}}
    with pytest.raises(Exception) as caught:
        CloudflareSession(mode="curl_cffi").get(url, **{"timeout": 5, **kwargs})
    check(caught.value, original, expected)
    assert type(caught.value.__cause__) is original
    assert caught.value.request.url == url
    if name == "redirect-loop":
        assert caught.value.response.status_code == 302


# failure: (path, class of requests); dev raises a plain requests.ConnectionError
BODIES = {
    "cut": ("cut", {}, E.ChunkedEncodingError),
    "bad-encoding": ("late-encoding", {}, E.ContentDecodingError),
    # libcurl counts a stall of a stream in whole seconds
    "stall": ("stall", {"timeout": 1}, E.ReadTimeout),
}


@pytest.mark.parametrize("name", BODIES)
def test_the_error_of_a_streamed_body(base, name):
    path, kwargs, expected = BODIES[name]
    with pytest.raises(Exception) as caught:
        response = CloudflareSession(mode="curl_cffi").get(
            f"{base}/{path}", stream=True, **{"timeout": 5, **kwargs})
        list(response.iter_content(100))
    error = caught.value
    assert isinstance(error, E.ConnectionError)  # as before: nothing narrows
    check(error, curl.RequestException.__base__, expected)  # CurlError


def test_a_secret_stays_out_of_the_error(closed):
    with pytest.raises(E.ConnectionError) as caught:
        CloudflareSession(mode="curl_cffi").get(
            f"http://name:hunter2@{closed}/?token=s3cr3t", timeout=5)
    error = caught.value
    assert isinstance(error, curl.RequestException)
    seen = f"{error} {error!r} {error.__cause__} {error.__context__}"
    assert "hunter2" not in seen and "s3cr3t" not in seen


def test_a_proxy_password_stays_out_of_the_error(closed):
    with pytest.raises(E.ProxyError) as caught:
        CloudflareSession(mode="curl_cffi").get(
            "http://site.invalid/", proxies={"http": f"http://name:hunter2@{closed}"}, timeout=5)
    error = caught.value
    seen = f"{error} {error.__cause__} {error.__cause__.__context__}"
    assert "hunter2" not in seen


# clients build errors from the class that they catch, as they do with each family
CLASSES = {name: (original, expected) for name, (_, _, original, expected) in CASES.items()}


@pytest.fixture(params=[*CASES, "streamed-cut"])
def caught(request, base, closed):
    """The error of each row of the tables."""
    if request.param == "streamed-cut":
        with pytest.raises(E.RequestException) as error:
            response = CloudflareSession(mode="curl_cffi").get(f"{base}/cut", stream=True,
                                                               timeout=5)
            list(response.iter_content(100))
        return error.value
    url, kwargs, _, _ = CASES[request.param]
    where = {"base": base, "host": base.split("//")[1], "closed": closed}
    if "proxies" in kwargs:
        kwargs = {"proxies": {k: v.format(**where) for k, v in kwargs["proxies"].items()}}
    with pytest.raises(E.RequestException) as error:
        CloudflareSession(mode="curl_cffi").get(url.format(**where), **{"timeout": 5, **kwargs})
    return error.value


class Wrapper:
    """A client's subclass of the class that it catches."""

    def __init__(self, family):
        class Own(family):
            def __init__(self, sent):
                super().__init__("x", request=sent)

        Own.__qualname__ = f"Own{family.__name__}"
        globals()[Own.__qualname__] = Own  # so that pickle finds it
        self.cls = Own


def _same_after_copies(error):
    for twin in (copy.copy(error), pickle.loads(pickle.dumps(error))):
        assert type(twin) is type(error)
        assert (str(twin), twin.code) == (str(error), error.code)
        assert (twin.request is None) == (error.request is None)


def test_the_class_of_a_caught_error_can_be_built(caught):
    cls = type(caught)
    sent = requests.Request("GET", "http://a.test/").prepare()
    reply = requests.Response()
    reply.status_code = 500
    bare, short, full = cls(), cls("x"), cls("x", request=sent, response=reply)
    assert (str(bare), str(short), str(full)) == ("", "x", "x")
    assert (short.request, short.response) == (None, None)
    assert (full.request, full.response) == (sent, reply)
    wrapped = Wrapper(cls).cls(sent)
    assert (str(wrapped), wrapped.request, isinstance(wrapped, cls)) == ("x", sent, True)
    for error in (bare, short, full, wrapped):
        _same_after_copies(error)


def test_the_request_of_an_error_holds_no_credential(closed):
    session = CloudflareSession(mode="curl_cffi", secret_names=("x-shop",))
    with pytest.raises(E.ConnectionError) as error:
        session.get(f"http://{closed}/", timeout=5, headers={
            "Authorization": "t", "Cookie": "c=1", "Proxy-Authorization": "p",
            "X-Shop": "s", "X-Api-Key": "k", "X-Own": "1"})
    names = {name.lower() for name in error.value.request.headers}
    assert "x-own" in names
    assert not names & {"authorization", "cookie", "proxy-authorization", "x-shop", "x-api-key"}


def test_the_request_of_an_error_holds_only_what_was_sent(closed):
    """The redirect to another host drops Authorization; the error must not show it."""

    class Away(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(302)
            self.send_header("Location", f"http://localhost:{closed.split(':')[1]}/")
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Away)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    session = CloudflareSession(mode="curl_cffi")
    session.headers["Authorization"] = "t"
    session.headers["X-Own"] = "1"
    session.secret_names = frozenset()
    with pytest.raises(E.ConnectionError) as error:
        session.get(f"http://127.0.0.1:{server.server_address[1]}/", timeout=5)
    server.shutdown()
    server.server_close()
    assert "Authorization" not in error.value.request.headers
    assert error.value.request.headers["X-Own"] == "1"


@pytest.mark.parametrize("url", ["http://a b/", "http://h:99999/"])
def test_a_url_that_cannot_be_used(url):
    with pytest.raises(E.InvalidURL):
        CloudflareSession(mode="curl_cffi").get(url, timeout=5)


def test_libcurl_rejects_a_url():
    error = curl.RequestException("Failed to perform, curl: (27) URL rejected: bad port", 27)
    assert isinstance(as_requests(error, message=str(error)), E.InvalidURL)


def test_a_line_break_in_a_header(base):
    with pytest.raises(E.InvalidHeader):
        CloudflareSession(mode="curl_cffi").get(base, headers={"X-Own": "a\r\nb"}, timeout=5)


def test_a_credential_in_the_value_of_a_header_is_masked(closed):
    with pytest.raises(E.ConnectionError) as error:
        CloudflareSession(mode="curl_cffi").get(f"http://{closed}/", timeout=5, headers={
            "Referer": "http://user:pw@a.test/p?token=abc123&q=1", "X-Own": "1"})
    headers = error.value.request.headers
    assert headers["Referer"] == "http://***@a.test/p?token=***&q=1"
    assert headers["X-Own"] == "1"


def test_a_header_with_a_masked_name_is_left_out(closed):
    with pytest.raises(E.ConnectionError) as error:
        CloudflareSession(mode="curl_cffi", masked_names=("x-mine",)).get(
            f"http://{closed}/", timeout=5, headers={"X-Mine": "m", "X-Own": "1"})
    headers = error.value.request.headers
    assert "X-Mine" not in headers and headers["X-Own"] == "1"


@pytest.mark.parametrize("names", ["masked_names", "secret_names"])
def test_the_error_of_a_streamed_body_masks_the_names(base, monkeypatch, names):
    def cut(self, *args, **kwargs):
        raise curl.RequestException("curl: (56) reset by http://a.test/?client_id=abc123", 56)
        yield b""

    monkeypatch.setattr("curl_cffi.requests.Response.iter_content", cut)
    session = CloudflareSession(mode="curl_cffi", **{names: ("client_id",)})
    with pytest.raises(E.ConnectionError) as error:
        session.get(f"{base}/late-encoding", stream=True, timeout=5).content  # CSV: request() reads none
    assert "client_id=***" in str(error.value) and "abc123" not in str(error.value)
    assert error.value.__cause__ is None
